#!/usr/bin/env python3
"""
Faz 3 — Adım 3.3 (Modül 1/2): Mikrofon Donanımı ve WAV Ses Kaynağı Yöneticisi.

Bu modül, ROS 2'den tamamen bağımsız olarak ses giriş donanımını (mikrofon)
veya test ses dosyalarını (.wav) yönetir. Amacı, ses kaynağından gelen veriyi
VAD ve Whisper'ın beklediği standart formata çevirmektir:
  - Örnekleme Hızı : 16.000 Hz (16 kHz)
  - Kanal Sayısı   : 1 (Mono)
  - Veri Tipi      : float32 (-1.0 .. +1.0)
  - Çerçeve Boyutu : 512 örnek (32 milisaniye)

İçerik:
  1. mikrofonlari_listele() : Bilgisayara bağlı tüm ses giriş cihazlarını listeler.
  2. wav_oku_16k()          : Herhangi bir WAV dosyasını 16 kHz mono float32'ye çevirir.
  3. MikrofonAkisi          : Mikrofondan gerçek zamanlı 512 örnek (32 ms) okuyup
                              kuyruğa (Queue) atan sınıf.
"""

from __future__ import annotations

import math
import queue
import sys
from pathlib import Path

import numpy as np

# Sanal ortam (venv) paketlerini (sounddevice, scipy) bulabilmek için yol ekle
_BU_DIZIN = Path(__file__).resolve().parent
_VENV_SITE = _BU_DIZIN.parent / "venv" / "lib" / "python3.14" / "site-packages"
if _VENV_SITE.is_dir() and str(_VENV_SITE) not in sys.path:
    sys.path.insert(0, str(_VENV_SITE))

# ---------------------------------------------------------------------------
# Standart Ses Sabitleri
# ---------------------------------------------------------------------------
ORNEKLEME_HIZI: int = 16000  # 16 kHz (Saniyede 16.000 örnek)
BLOK_ORNEK: int = 512        # 32 ms'lik tek bir VAD çerçevesi (16000 * 0.032 = 512)


# ---------------------------------------------------------------------------
# 1. Mikrofon Cihazlarını Listeleme
# ---------------------------------------------------------------------------
def mikrofonlari_listele() -> str:
    """Sistemdeki tüm ses giriş (mikrofon) cihazlarını numaralarıyla döndürür."""
    import sounddevice as sd

    cihazlar = sd.query_devices()
    varsayilan_giris = sd.default.device[0]

    satirlar = [
        "=== Kullanılabilir Mikrofon (Giriş) Cihazları ===",
        "  (* işareti sistemin şu anki varsayılan mikrofonunu gösterir)",
    ]

    bulundu = False
    for indeks, cihaz in enumerate(cihazlar):
        giris_kanali = int(cihaz.get("max_input_channels", 0))
        if giris_kanali > 0:
            bulundu = True
            isaret = "*" if indeks == varsayilan_giris else " "
            ad = cihaz.get("name", "Bilinmeyen Cihaz")
            varsayilan_hz = int(cihaz.get("default_samplerate", 0))
            satirlar.append(
                f"  {isaret} [{indeks:2d}] {ad} "
                f"(Kanal: {giris_kanali}, Varsayılan Hız: {varsayilan_hz} Hz)"
            )

    if not bulundu:
        satirlar.append("  [UYARI] Sistemde aktif mikrofon girişi bulunamadı!")

    return "\n".join(satirlar)


# ---------------------------------------------------------------------------
# 2. WAV Dosyası Okuma ve 16 kHz'e Dönüştürme
# ---------------------------------------------------------------------------
def wav_oku_16k(dosya_yolu: str | Path) -> np.ndarray:
    """Bir WAV dosyasını okur ve 16 kHz, mono, float32 (-1.0..+1.0) diziye çevirir.

    Adımlar:
      1. Dosyayı oku (örn. 44.1 kHz, 48 kHz veya 16 kHz olabilir).
      2. Stereo (2 kanal) ise kanalların ortalamasını alıp Mono'ya düşür.
      3. Tam sayı (int16/int32) ise -1.0 ile +1.0 arasına normalize et (float32).
      4. Örnekleme hızı 16.000 Hz değilse polinom filtre ile 16 kHz'e yeniden örnekle.
    """
    from scipy.io import wavfile
    from scipy.signal import resample_poly

    kaynak_hz, veri = wavfile.read(str(dosya_yolu))

    # Adım 1: Çok kanallıysa (Stereo) Mono'ya indir
    if veri.ndim > 1:
        veri = veri.mean(axis=1)

    # Adım 2: Veri tipini float32 (-1.0 .. +1.0) aralığına çevir
    if np.issubdtype(veri.dtype, np.integer):
        tavan_deger = float(np.iinfo(veri.dtype).max)
        ornekler = veri.astype(np.float32) / tavan_deger
    else:
        ornekler = veri.astype(np.float32)

    # Adım 3: 16 kHz değilse yeniden örnekle (Resample)
    kaynak_hz = int(kaynak_hz)
    if kaynak_hz != ORNEKLEME_HIZI:
        ebob = math.gcd(ORNEKLEME_HIZI, kaynak_hz)
        yukari = ORNEKLEME_HIZI // ebob
        asagi = kaynak_hz // ebob
        ornekler = resample_poly(ornekler, yukari, asagi).astype(np.float32)

    return ornekler


def wav_yaz(dosya_yolu: str | Path, ornekler: np.ndarray, hz: int = ORNEKLEME_HIZI) -> None:
    """float32 [-1, 1] ya da int16 ses dizisini 16-bit mono WAV olarak diske yazar."""
    import wave

    x = np.asarray(ornekler)
    if x.dtype != np.int16:
        x = (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(dosya_yolu), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(hz)
        w.writeframes(x.tobytes())


# ---------------------------------------------------------------------------
# 3. Canlı Mikrofon Akışı (Thread 1 — Ses Yakalayıcı)
# ---------------------------------------------------------------------------
class MikrofonAkisi:
    """Mikrofondan 32 ms'lik (512 örnek) paketler okuyup ses kuyruğuna atan sınıf.

    Neden ayrı bir sınıf?
      PortAudio (sounddevice) arka planda C seviyesinde bir ses iş parçacığı
      çalıştırır. Her 32 milisaniyede bir `_ses_callback` fonksiyonunu çağırır.
      Bu callback içinde ASLA ağır işlem (VAD veya Whisper) yapılmaz; sadece
      gelen 512 örnek kopyalanıp `ses_kuyrugu`na bırakılır.
    """

    def __init__(
        self,
        ses_kuyrugu: queue.Queue,
        cihaz: int | str | None = None,
        ornekleme_hizi: int = ORNEKLEME_HIZI,
        blok_ornek: int = BLOK_ORNEK,
    ):
        """
        Parametreler:
          - ses_kuyrugu    : 512 örneklik float32 dizilerinin atılacağı FIFO kuyruk.
          - cihaz          : Mikrofon cihaz numarası (int), adı (str) veya
                             sistem varsayılanı için None.
          - ornekleme_hizi : 16000 Hz.
          - blok_ornek     : 512 örnek (32 ms).
        """
        self.ses_kuyrugu = ses_kuyrugu
        self.cihaz = cihaz
        self.ornekleme_hizi = ornekleme_hizi
        self.blok_ornek = blok_ornek

        self._stream = None
        self.atilan_cerceve_sayisi: int = 0
        self.toplam_cerceve_sayisi: int = 0

    def _ses_callback(self, indata: np.ndarray, frames: int, time_info, status) -> None:
        """Ses kartı her 512 örnek topladığında (32 ms'de bir) otomatik çağrılır."""
        # indata boyutu: (512, 1) -> tek boyutlu (512,) float32 kopyasına çevir
        cerceve = indata[:, 0].copy()
        self.toplam_cerceve_sayisi += 1

        try:
            self.ses_kuyrugu.put_nowait(cerceve)
        except queue.Full:
            # Kuyruk tamamen dolduysa ses kartını bloke etmemek için çerçeveyi atla
            self.atilan_cerceve_sayisi += 1

    def baslat(self) -> None:
        """Mikrofon dinleme akışını başlatır."""
        import sounddevice as sd

        if self._stream is not None:
            return

        self._stream = sd.InputStream(
            samplerate=self.ornekleme_hizi,
            blocksize=self.blok_ornek,
            device=self.cihaz,
            channels=1,
            dtype="float32",
            callback=self._ses_callback,
        )
        self._stream.start()

    def durdur(self) -> None:
        """Mikrofon dinleme akışını güvenli şekilde kapatır."""
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None

    @property
    def aktif_cihaz_bilgisi(self) -> str:
        """Şu an kullanılan mikrofonun adını döndürür."""
        import sounddevice as sd

        secili = self.cihaz if self.cihaz is not None else sd.default.device[0]
        try:
            bilgi = sd.query_devices(secili, "input")
            return f"[{secili}] {bilgi.get('name', 'Bilinmeyen')}"
        except Exception as exc:
            return f"[{secili}] (Cihaz bilgisi okunamadı: {exc})"


# ---------------------------------------------------------------------------
# Doğrudan Çalıştırma Testi
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print(mikrofonlari_listele())
