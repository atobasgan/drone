#!/usr/bin/env python3
"""
Faz 3 — Adım 3.2 (Modül 1/2): STT Drone Sözlüğü ve Halüsinasyon / Kopya Filtreleri.
(atobasgan/drone reposundaki voice_input/stt_sozlugu.py ve stt.py ile birebir uyumlu)

Whisper bir LLM değildir; "dikkatli çevir" gibi talimatları anlamaz. `initial_prompt`,
çözücüye (decoder) "bu kaydın ÖNCESİNDE söylenmiş metin" olarak verilir; model hem
kelimelerine hem de ÜSLUBUNA (emir kipi, rakamla sayı, noktalama) yatkınlaşır.

Üç Kural (Ölçümlerden):
  1. Emir kipi, kısa, noktayla biten cümleler: Whisper Türkçede emirleri anlatıya
     çevirir ("yüksel" -> "yükseldi", "git" -> "gittik"); örnek emirler bunu düzeltir.
  2. Sayılar rakamla, ekler kesme işaretsiz ("50 metreye"); "metre" bol geçer
     (yoksa "meter" yazar).
  3. 223 token sınırına sığmalı: faster-whisper fazlasının BAŞINI sessizce keser;
     Türkçede 1 token ~2.4 karakter (ı, ş, ğ, ç pahalı), yani sınır ~540-570 karakterdir
     (850 değil!). En etkili kısım sondadır (çözülen metne en yakın), zor kelimeler
     ve güvenlik komutları sona konur.
"""

from __future__ import annotations

import difflib
import re
import warnings

# ---------------------------------------------------------------------------
# 1. DRONE SÖZLÜĞÜ VE TOKEN SINIRI (stt_sozlugu.py)
# ---------------------------------------------------------------------------
# faster-whisper: previous_tokens[-(max_length // 2 - 1):] -> 448 // 2 - 1 = 223
PROMPT_SINIRI: int = 223

# Sıralama bilerek böyle: en ETKİLİ ve uydurmada en çok kopyalanan kısım SON kısımdır.
# Sona güvenlik komutları kondu: ses yokken Whisper sözlüğün sonunu "duyarsa" drone kalkmaz,
# durur (ölçümde sonu "Kalk." olan sürüm gürültüden 11/12 kez "Kalk." uydurdu).
DRONE_SOZLUGU: str = (
    # 1. Kalkış / irtifa / iniş. Tek heceli "Kalk." ve "İn." ayrı cümle: yoksa "Kal.", "Kon.", "Bin."
    "Kalkış yap. Kalk. Havalan. Yüksel. Tırman. Yukarı çık. İrtifa al. 50 metreye çık. "
    "Alçal. Aşağı in. İrtifa kaybet. İniş yap. Yere in. İn. "
    # 2. Yönlü uçuş (yönelme eki: "sağa", "kuzeye"; Whisper "sağ", "kuzey" yazmasın)
    "İleri git. Geri git. Sağa git. Sola git. Kuzeye git. Güneye git. Doğuya git. Batıya git. "
    # 3. Dönüş, hız, bekleme
    "Sağa dön. Sola dön. Saat yönünde 90 derece dön. "
    "Hızı 5 metre bölü saniye yap. 10 saniye bekle. Havada kal. "
    # 4. Çok adımlı: önce / sonra / ve / ardından (kuyruk bağlaçları kaybolmasın)
    "Önce 20 metre yüksel, sonra kuzeye 50 metre git. "
    "Sağa dön ve 100 metre ileri git. 30 metre alçal, ardından in. "
    "200 metre ilerle. 150 metre sonra ikinci sola gir. "
    # 5. Güvenlik (sonda: en güçlü etki + güvenli uydurma)
    "Fren yap. Motorları durdur. İptal. Vazgeç. Üsse dön. Eve dön. Acil dur. Dur."
)

# İlk sürüm (ölçümlerde karşılaştırma için)
ESKI_SOZLUK: str = (
    "Drone komutları: kalk, kalkış yap, in, iniş yap, yüksel, alçal, metre, "
    "metreye çık, irtifa, ileri, geri, sağa, sola, kuzeye, güneye, doğuya, batıya, "
    "git, dön, derece, bekle, saniye, hız, eve dön, dur, acil, en yakın hastane, "
    "eczane, benzinlik."
)

SOZLUKLER: dict[str, str] = {"yeni": DRONE_SOZLUGU, "eski": ESKI_SOZLUK, "yok": ""}


def sozluk_sec(ad_ya_da_dosya: str) -> str:
    """'yeni' | 'eski' | 'yok' ya da bir .txt dosyası (içindeki metin, satırlar birleştirilir)."""
    if ad_ya_da_dosya in SOZLUKLER:
        return SOZLUKLER[ad_ya_da_dosya]
    with open(ad_ya_da_dosya, encoding="utf-8") as f:
        return " ".join(s.strip() for s in f if s.strip() and not s.startswith("#"))


def token_sayisi(hf_tokenizer, metin: str) -> int:
    """faster-whisper'ın initial_prompt'u kodladığı gibi: ' ' + metin, özel token yok."""
    return len(hf_tokenizer.encode(" " + metin.strip(), add_special_tokens=False).ids)


def siniri_kontrol_et(hf_tokenizer, metin: str) -> int:
    """Sınır aşılırsa uyar: Whisper metnin BAŞINI sessizce atar. Token sayısını döndürür."""
    n = token_sayisi(hf_tokenizer, metin) if metin else 0
    if n > PROMPT_SINIRI:
        warnings.warn(
            f"initial_prompt {n} token; Whisper yalnızca son {PROMPT_SINIRI} tokeni "
            f"kullanır, baştaki {n - PROMPT_SINIRI} token atılacak",
            stacklevel=2,
        )
    return n


# ---------------------------------------------------------------------------
# 2. HALÜSİNASYON, TEKRAR DÖNGÜSÜ VE SÖZLÜKTEN KOPYA FİLTRELERİ (stt.py)
# ---------------------------------------------------------------------------
# Whisper sessizlikte / gürültüde bunları uydurur (Türkçe altyazı verisinden).
HALUSINASYONLAR: tuple[str, ...] = (
    "altyazı",
    "alt yazı",
    "abone ol",
    "izlediğiniz için",
    "teşekkürler",
    "teşekkür ederim",
    "beğenmeyi unutmayın",
    "www.",
    ".com",
    "m.k.",
    "devam edecek",
)

# Whisper'ın kendi eşiği: metin zlib ile bu orandan fazla sıkışıyorsa tekrar döngüsüdür
# ("in, in, in, in..." veya "5 metre, 5 metre...").
TEKRAR_ORANI: float = 2.4

# Sözlükten kopya için no_speech_prob eşiği. Gürültüden sözlükten kopyalanan cümlelerde
# no_speech_prob 0.58-0.88 arasındadır; bu filtre VAD'dan sonra ikinci savunma hattıdır.
KOPYA_SESSIZLIK_ESIGI: float = 0.5

# Durdurma içeren metin hiçbir filtreyle atılmaz: yanlışlıkla durmak her zaman güvenlidir.
# Liste parser ile ORTAKTIR (acil_kelimeler.py): STT'nin koruduğu her kelime parser'da
# da acil yoldan 'dur' olur.
import os as _os
import sys as _sys

_LLM_DIZINI = _os.path.dirname(_os.path.abspath(__file__))
if _LLM_DIZINI not in _sys.path:
    _sys.path.insert(0, _LLM_DIZINI)
from acil_kelimeler import ACIL_KELIMELER, acil_mi  # noqa: E402

DURDURMA: frozenset[str] = ACIL_KELIMELER


def _sade(metin: str) -> str:
    """Türkçe küçük harf ('İ'.lower() hatasını önler) ve noktalama temizliği."""
    metin = metin.replace("İ", "i").replace("I", "ı").lower()
    return " ".join(re.sub(r"[^\w\s]", " ", metin).split())


def durdurma_mi(metin: str) -> bool:
    """Metinde acil/durdurma kelimesi geçiyor mu? (parser'daki acil_mi ile aynı)"""
    return acil_mi(metin)


def sozlukten_kopya_mi(metin: str, sozluk: str | None) -> bool:
    """Ses yokken Whisper initial_prompt'tan kelime kopyalar ("Yüksel, irtifa kaybet.").
    Sıra karışık olabilir; cümledeki BÜTÜN kelimeler sözlükte geçiyorsa kopya sayılır.
    """
    kelimeler = set(_sade(metin).split())
    return bool(kelimeler and sozluk) and kelimeler <= set(_sade(sozluk).split())


def halusinasyon_mu(metin: str) -> tuple[bool, str]:
    """Çıkan metnin bilinen bir YouTube altyazı halüsinasyonu olup olmadığını kontrol eder."""
    temiz = metin.replace("İ", "i").replace("I", "ı").strip().lower()
    if not temiz:
        return False, ""
    for kalip in HALUSINASYONLAR:
        if kalip in temiz:
            return True, kalip
    return False, ""


def segmentleri_suz(
    segmentler,
    sozluk: str | None = DRONE_SOZLUGU,
    sessizlik_esigi: float = 0.6,
) -> tuple[str, list[str]]:
    """Whisper segmentlerini 4 aşamalı güvenlik süzgecinden geçirir -> (temiz_metin, atilanlar).

    Filtreler:
      1. Tekrar döngüsü (s.compression_ratio > 2.4): "in, in, in..." kekelemelerini atar.
         Ancak içinde durdurma varsa ("Dur. Dur. Dur...") ilk cümleyi korur!
      2. Düşük güven + sessizlik (s.no_speech_prob > 0.6 ve s.avg_logprob < -1.0): Gürültüyü atar.
      3. Sözlükten kopya (s.no_speech_prob > 0.5 ve tüm kelimeler sözlükten):
         Ses yokken sözlükten kopyalanan cümle modele "kolay" gelir (logprob yüksek çıkar),
         onu yalnızca no_speech_prob + sozlukten_kopya_mi yakalar! (Durdurma hariç).
      4. YouTube altyazı halüsinasyonu ('altyazı', 'abone ol' vb.).
    """
    metinler: list[str] = []
    atilan: list[str] = []

    for s in segmentler:
        metin = s.text.strip()
        if not metin:
            continue

        s_compression = getattr(s, "compression_ratio", 1.0)
        s_no_speech = getattr(s, "no_speech_prob", 0.0)
        s_logprob = getattr(s, "avg_logprob", 0.0)

        # Kural 1: Tekrar döngüsü ("in, in, in, in...")
        if s_compression > TEKRAR_ORANI:
            atilan.append(f"tekrar ({s_compression:.1f}): {metin[:40]}...")
            if durdurma_mi(metin):  # "Dur. Dur. Dur..." -> bir kez "Dur." koru
                metinler.append(re.split(r"(?<=[.!?,])\s", metin)[0])
        # Kural 2: Yüksek sessizlik olasılığı + düşük kelime güveni
        elif s_no_speech > sessizlik_esigi and s_logprob < -1.0:
            atilan.append(f"düşük_güven (ns={s_no_speech:.2f}, lp={s_logprob:.2f}): {metin}")
        # Kural 3: Gürültüden sözlük kopyalama (no_speech > 0.5 ve tüm kelimeler sözlükte)
        elif (
            s_no_speech > KOPYA_SESSIZLIK_ESIGI
            and not durdurma_mi(metin)
            and sozlukten_kopya_mi(metin, sozluk)
        ):
            atilan.append(f"sözlükten kopya (ns={s_no_speech:.2f}): {metin}")
        else:
            metinler.append(metin)

    birlesik_metin = " ".join(m for m in metinler if m).strip()
    hal_mi, kalip = halusinasyon_mu(birlesik_metin)
    if hal_mi:
        atilan.append(f"halüsinasyon ('{kalip}'): {birlesik_metin}")
        birlesik_metin = ""

    return birlesik_metin, atilan


# Geriye dönük uyumluluk için tekil segment fonksiyonu
def segment_gecerli_mi(
    no_speech_prob: float,
    avg_logprob: float,
    sessizlik_esigi: float = 0.6,
    min_logprob: float = -1.0,
) -> tuple[bool, str]:
    if no_speech_prob > sessizlik_esigi and avg_logprob < min_logprob:
        return False, f"sessizlik_ve_dusuk_guven (ns={no_speech_prob:.2f}, lp={avg_logprob:.2f})"
    return True, ""


# ---------------------------------------------------------------------------
# 3. KELİME FARKLARI (difflib.SequenceMatcher ile Hizalı Karşılaştırma)
# ---------------------------------------------------------------------------
def kelime_farklari(beklenen: str, duyulan: str) -> list[tuple[str, str]]:
    """Normalize iki cümle arasındaki kelime farkları: [(beklenen, duyulan), ...].

    difflib.SequenceMatcher kullanır; böylece araya fazladan bir kelime girse bile
    sonraki kelimelerin hizası kaymaz.
    Örnek:
      Eksik kelime : ('yüksel', '')
      Fazla kelime : ('', 've')
      Yanlış kelime: ('ilerle', 'idareli')
    """
    b = _sade(beklenen).split()
    d = _sade(duyulan).split()
    farklar: list[tuple[str, str]] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=b, b=d, autojunk=False).get_opcodes():
        if op != "equal":
            farklar.append((" ".join(b[i1:i2]), " ".join(d[j1:j2])))
    return farklar


# ---------------------------------------------------------------------------
# Doğrudan Çalıştırma Birim Testi
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    from dataclasses import dataclass

    @dataclass
    class _SahteSegment:
        text: str
        no_speech_prob: float = 0.05
        avg_logprob: float = -0.20
        compression_ratio: float = 1.2

    print("=== 08_stt_sozluk_ve_filtre.py (Repo Uyumlu) Birim Testi ===\n")
    print(f"DRONE_SOZLUGU Karakter Uzunluğu: {len(DRONE_SOZLUGU)} karakter")
    print(f"DRONE_SOZLUGU İçeriği:\n  {DRONE_SOZLUGU}\n")

    testler = [
        (
            "1. Normal geçerli komut",
            [_SahteSegment("200 metre ilerle.", no_speech_prob=0.05, avg_logprob=-0.15)],
            "200 metre ilerle.",
        ),
        (
            "2. 'in, in, in...' tekrar döngüsü (compression_ratio > 2.4)",
            [_SahteSegment("Ardından in, in, in, in, in, in, in, in", compression_ratio=4.8)],
            "",
        ),
        (
            "3. 'Dur. Dur. Dur...' tekrar döngüsü (durdurma korunmalı!)",
            [_SahteSegment("Dur. Dur. Dur. Dur. Dur.", compression_ratio=3.5)],
            "Dur.",
        ),
        (
            "4. Gürültüde sözlükten kopya (no_speech=0.72, ama logprob yüksek=-0.25)",
            [_SahteSegment("Yüksel, irtifa kaybet.", no_speech_prob=0.72, avg_logprob=-0.25)],
            "",
        ),
        (
            "5. Gürültüde 'Acil dur' (no_speech=0.75 olsa bile durdurma ASLA atılmaz!)",
            [_SahteSegment("Acil dur.", no_speech_prob=0.75, avg_logprob=-0.30)],
            "Acil dur.",
        ),
    ]

    for baslik, segs, beklenen in testler:
        cikti, atilan = segmentleri_suz(segs, DRONE_SOZLUGU)
        durum = "GEÇTİ" if cikti == beklenen else "HATA"
        print(f"  [{durum}] {baslik}")
        print(f"         -> Çıktı: {cikti!r} | Atılan: {atilan}")
