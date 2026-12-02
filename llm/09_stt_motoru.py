#!/usr/bin/env python3
"""
Faz 3 — Adım 3.2 (Modül 2/2): Faster-Whisper STT Motoru.
(atobasgan/drone reposundaki voice_input/stt.py ile birebir uyumlu)

Bu modül, VAD'dan (07_vad_modulu.py) gelen 16 kHz float32 ses dizisini alıp
CTranslate2 tabanlı Faster-Whisper modeliyle Türkçe metne çevirir.
Sözlük yönlendirmesi, token sınırı kontrolü (<= 223 token), tekrar döngüsü
ve sözlükten kopya filtrelemesi için 08_stt_sozluk_ve_filtre.py modülünü kullanır.

Veri Akışı (Trace):
  1. Konusma.ornekler (np.ndarray, float32) -> FasterWhisperSTT.cevir()
  2. WhisperModel.transcribe() (initial_prompt=DRONE_SOZLUGU ile)
  3. segmentleri_suz() -> 4 kademeli filtre:
     - Tekrar döngüsü (compression_ratio > 2.4; 'Dur.' hariç atılır)
     - Düşük güven + sessizlik (no_speech_prob > 0.6 ve avg_logprob < -1.0)
     - Sözlükten kopya (no_speech_prob > 0.5 ve tüm kelimeler sözlükten; 'Dur.' hariç)
     - YouTube altyazı halüsinasyonu ('altyazı', 'abone ol' vb.)
  4. Çıktı: STTSonucu(metin, sure_ms, atilan)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import importlib.util
from pathlib import Path
import sys
import time

import numpy as np

# ---------------------------------------------------------------------------
# Sanal Ortam (venv) ve Yerel Modül Yolu Hazırlığı
# ---------------------------------------------------------------------------
_BU_DIZIN = Path(__file__).resolve().parent
_VENV_SITE = _BU_DIZIN.parent / "venv" / "lib" / "python3.14" / "site-packages"
if _VENV_SITE.is_dir() and str(_VENV_SITE) not in sys.path:
    sys.path.insert(0, str(_VENV_SITE))


def _yukle(modul_adi: str, dosya_adi: str):
    """Aynı klasördeki numaralı Python modüllerini dinamik yükler."""
    yol = _BU_DIZIN / dosya_adi
    spec = importlib.util.spec_from_file_location(modul_adi, yol)
    modul = importlib.util.module_from_spec(spec)
    sys.modules[modul_adi] = modul
    spec.loader.exec_module(modul)
    return modul


# Modül 1'i (Sözlük ve Filtreler) içeri aktar
_filtre = _yukle("stt_sozluk_ve_filtre", "08_stt_sozluk_ve_filtre.py")
DRONE_SOZLUGU = _filtre.DRONE_SOZLUGU
PROMPT_SINIRI = _filtre.PROMPT_SINIRI
sozluk_sec = _filtre.sozluk_sec
siniri_kontrol_et = _filtre.siniri_kontrol_et
segmentleri_suz = _filtre.segmentleri_suz
kelime_farklari = _filtre.kelime_farklari

# Varsayılan yerel model dizini (İnternet indirmesi gerektirmez!)
VARSAYILAN_MODEL_YOLU = str(_BU_DIZIN / "models" / "whisper-small")


# ---------------------------------------------------------------------------
# 1. STT ÇIKTI PAKETİ (STTSonucu)
# ---------------------------------------------------------------------------
@dataclass
class STTSonucu:
    """FasterWhisperSTT.cevir() çağrısının döndürdüğü sonuç paketi.

    Alanlar:
      - metin   : Kabul edilen temiz Türkçe metin. (Elendiyse boş string "")
      - sure_ms : Sesi metne çevirme işleminin sürdüğü süre (milisaniye).
      - atilan  : Eğer ses halüsinasyon, tekrar veya sözlükten kopya olduğu için
                  çöpe atıldıysa, neden atıldığını ve ne duyulduğunu tutar.
    """

    metin: str
    sure_ms: float
    atilan: str = ""


# ---------------------------------------------------------------------------
# 2. FASTER-WHISPER STT MOTORU SINIFI
# ---------------------------------------------------------------------------
class FasterWhisperSTT:
    """Yerel CTranslate2 Whisper modeliyle sesi Türkçe metne çeviren motor."""

    def __init__(
        self,
        model_yolu: str = VARSAYILAN_MODEL_YOLU,
        cihaz: str = "cpu",
        hesap_tipi: str = "int8",
        beam_size: int = 1,
        dil: str = "tr",
        ilk_prompt: str = DRONE_SOZLUGU,
        sessizlik_esigi: float = 0.6,
        min_logprob: float = -1.0,
        cpu_threads: int = 4,
        repetition_penalty: float = 1.0,
        no_repeat_ngram_size: int = 0,
    ):
        from faster_whisper import WhisperModel

        self.model_yolu = model_yolu
        self.cihaz = cihaz
        self.hesap_tipi = hesap_tipi
        self.beam_size = beam_size
        self.dil = dil
        self.ilk_prompt = ilk_prompt or None
        self.sessizlik_esigi = sessizlik_esigi
        self.min_logprob = min_logprob
        self.cpu_threads = cpu_threads
        self.repetition_penalty = repetition_penalty
        self.no_repeat_ngram_size = no_repeat_ngram_size

        # Modeli diskten belleğe yükle (local_files_only=True ile internete çıkmaz)
        yerel_klasor_mu = Path(model_yolu).is_dir()
        self._model = WhisperModel(
            model_yolu,
            device=cihaz,
            compute_type=hesap_tipi,
            cpu_threads=cpu_threads,
            local_files_only=yerel_klasor_mu,
        )

        # initial_prompt token sayısını kontrol et (<= 223 token olmalı)
        self.prompt_token: int = siniri_kontrol_et(
            self._model.hf_tokenizer, self.ilk_prompt or ""
        )

    def isit(self) -> float:
        """Modeli ısıtmak (warm-up) için 1 saniyelik sessiz ses çevirir."""
        sessiz_ornek = np.zeros(16000, dtype=np.float32)
        sonuc = self.cevir(sessiz_ornek)
        return sonuc.sure_ms

    def cevir(self, ornekler: np.ndarray) -> STTSonucu:
        """16 kHz float32 ses dizisini Türkçe metne çevirir ve 4 kademeli filtreden geçirir."""
        if ornekler is None or len(ornekler) == 0:
            return STTSonucu(metin="", sure_ms=0.0)

        if ornekler.dtype != np.float32:
            ornekler = ornekler.astype(np.float32)

        t_baslangic = time.perf_counter()

        segmentler, _bilgi = self._model.transcribe(
            ornekler,
            language=self.dil,
            beam_size=self.beam_size,
            initial_prompt=self.ilk_prompt,
            temperature=0.0,
            vad_filter=False,
            condition_on_previous_text=False,
            without_timestamps=True,
            repetition_penalty=self.repetition_penalty,
            no_repeat_ngram_size=self.no_repeat_ngram_size,
        )

        # Segmentleri 4 aşamalı güvenlik süzgecinden geçir (tekrar, düşük güven, sözlükten kopya, halüsinasyon)
        birlesik_metin, atilan_listesi = segmentleri_suz(
            segmentler,
            sozluk=self.ilk_prompt,
            sessizlik_esigi=self.sessizlik_esigi,
        )

        gecen_sure_ms = (time.perf_counter() - t_baslangic) * 1000.0
        return STTSonucu(
            metin=birlesik_metin,
            sure_ms=gecen_sure_ms,
            atilan=" | ".join(atilan_listesi),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Faster-Whisper STT Motoru Testi")
    parser.add_argument("--model", default=VARSAYILAN_MODEL_YOLU, help="Model klasörü yolu")
    parser.add_argument("--sozluk", default="yeni", help="'yeni' | 'eski' | 'yok' veya dosya yolu")
    args = parser.parse_args()

    print("=== 09_stt_motoru.py Çevrimdışı (Offline) Testi ===")
    secilen_prompt = sozluk_sec(args.sozluk)
    t0 = time.perf_counter()
    stt = FasterWhisperSTT(model_yolu=args.model, ilk_prompt=secilen_prompt)
    yukleme_ms = (time.perf_counter() - t0) * 1000.0
    print(f"1. Model yüklendi ({yukleme_ms:.0f} ms) | Sözlük Token Sayısı: {stt.prompt_token}/{PROMPT_SINIRI}")

    isitma_ms = stt.isit()
    print(f"2. Isıtma tamamlandı ({isitma_ms:.0f} ms)")

    rng = np.random.default_rng(42)
    gurultu = (rng.normal(0.0, 0.002, size=24000)).astype(np.float32)
    sonuc_gurultu = stt.cevir(gurultu)
    print(
        f"3. Gürültü Testi -> Metin: {sonuc_gurultu.metin!r} | "
        f"Süre: {sonuc_gurultu.sure_ms:.0f} ms | Atılan: {sonuc_gurultu.atilan!r}"
    )
