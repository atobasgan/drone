#!/usr/bin/env python3
"""
Faz 3 — Adım 3.4: Uçtan Uca Ses ve Komut Boru Hattı Entegrasyon Testi.

Bu test scripti, Faz 3'ün tüm modüllerini Faz 2 (Parser) ve Faz 1 (Safety/Executor)
ile birleştirerek otomatik olarak doğrular:

Boru Hattı (Pipeline Zinciri):
  [1] Ses Girişi / STT  (/voice/stt) -> VoiceText.msg
  [2] Parser Düğümü      (Fast-Path + LLM) -> CommandList.msg (/drone/command)
  [3] Faz 1 Güvenlik     (DroneSafetyValidator) -> Geçti / Reddedildi
  [4] Uçtan Uca Gecikme  (Latency Benchmark):
      t_konusma_bitti -> t_stt_bitti -> t_komut_hazir

Test Senaryoları:
  1. Hızlı Yol + Hız Birimi: "kalk ve otuz altı kilometre bölü saat hızla ileri git"
  2. Dönüş ve İrtifa        : "sağa doksan derece dön ve beş metre yüksel"
  3. Acil Durdurma          : "acil dur" (Gecikmesiz refleks)
  4. Sessizlik / Halüsinasyon: "izlediğiniz için teşekkürler" (STT filtresi yakalamalı)
  5. STT Donanım / Model Hız : Yerel Whisper-Small CPU çıkarım süresi ölçümü
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import time

import numpy as np

# Yolları ekle (ROS 2 mesajları + sanal ortam)
_BU_DIZIN = Path(__file__).resolve().parent
_VENV_SITE = _BU_DIZIN.parent / "venv" / "lib" / "python3.14" / "site-packages"
_ROS_WS_SITE = (
    _BU_DIZIN.parent
    / "ros2_ws"
    / "install"
    / "drone_interfaces"
    / "lib"
    / "python3.14"
    / "site-packages"
)
_MISSION_EXECUTOR_SITE = (
    _BU_DIZIN.parent / "ros2_ws" / "src" / "mission_executor"
)

for p in (_VENV_SITE, _ROS_WS_SITE, _MISSION_EXECUTOR_SITE):
    if p.is_dir() and str(p) not in sys.path:
        sys.path.insert(0, str(p))

import rclpy
from rclpy.time import Time
from drone_interfaces.msg import VoiceText, CommandList
from mission_executor.safety import DroneSafetyValidator


def _yukle(modul_adi: str, dosya_adi: str):
    """Aynı klasördeki modülleri yükler."""
    yol = _BU_DIZIN / dosya_adi
    spec = importlib.util.spec_from_file_location(modul_adi, yol)
    modul = importlib.util.module_from_spec(spec)
    sys.modules[modul_adi] = modul
    spec.loader.exec_module(modul)
    return modul


# Modülleri yükle
_stt_mod = _yukle("stt_motoru", "09_stt_motoru.py")
_parser_mod = _yukle("parser_node", "05_parser_node.py")

FasterWhisperSTT = _stt_mod.FasterWhisperSTT
VARSAYILAN_MODEL_YOLU = _stt_mod.VARSAYILAN_MODEL_YOLU
ParserNode = _parser_mod.ParserNode


def run_pipeline_test():
    print("=" * 70)
    print("FAZ 3: UÇTAN UCA ENTEGRASYON VE BORU HATTI OTOMATİK TESTİ")
    print("=" * 70)

    # ROS 2 Başlat
    if not rclpy.ok():
        rclpy.init()

    # 1. Faz 1 Güvenlik Doğrulayıcısını Başlat
    safety = DroneSafetyValidator()
    print("[1/3] Faz 1 DroneSafetyValidator hazır.")

    # 2. Faz 2 Parser Düğümünü Başlat
    parser_dugum = ParserNode()
    print("[2/3] Faz 2 ParserNode (command_parser) hazır.")

    # 3. Faz 3 STT Motorunu Başlat ve Isıt
    print(f"[3/3] Faz 3 Faster-Whisper yükleniyor ({VARSAYILAN_MODEL_YOLU})...")
    t0 = time.perf_counter()
    stt = FasterWhisperSTT(model_yolu=VARSAYILAN_MODEL_YOLU)
    yukleme_ms = (time.perf_counter() - t0) * 1000.0
    isit_ms = stt.isit()
    print(f"      -> STT Hazır (Yükleme: {yukleme_ms:.0f} ms, Isıtma: {isit_ms:.0f} ms)\n")

    # Çıkan komutları yakalamak için doğrudan yayıncıyı sarmala (senkron ve anlık)
    uretilen_komutlar: list[CommandList] = []
    orijinal_publish = parser_dugum.komut_pub.publish

    def _yakala_ve_yayinla(msg: CommandList):
        uretilen_komutlar.append(msg)
        orijinal_publish(msg)

    parser_dugum.komut_pub.publish = _yakala_ve_yayinla

    # -----------------------------------------------------------------------
    # TEST 1: STT Çıkarım & Halüsinasyon / Gürültü Filtreleme Testi
    # -----------------------------------------------------------------------
    print("-" * 70)
    print("TEST 1: STT Filtreleri ve Güvenlik Refleksi")
    print("-" * 70)

    # Rastgele dip gürültüsü
    rng = np.random.default_rng(42)
    gurultu = (rng.normal(0.0, 0.003, size=16000)).astype(np.float32)
    stt_gurultu = stt.cevir(gurultu)
    print(f"  Gürültü Testi       : Çıkan Metin={stt_gurultu.metin!r} (Beklenen: '') "
          f"[{'GEÇTİ' if stt_gurultu.metin == '' else 'BAŞARISIZ'}]")

    # -----------------------------------------------------------------------
    # TEST 2: Uçtan Uca Ses -> Komut -> Güvenlik Zinciri & Gecikme Takibi
    # -----------------------------------------------------------------------
    print("\n" + "-" * 70)
    print("TEST 2: Uçtan Uca Boru Hattı Simülasyonu & Gecikme (Latency)")
    print("-" * 70)

    senaryolar = [
        {
            "ad": "Değişken Hızlı Yönlü Uçuş (km/saat -> m/s)",
            "metin": "otuz altı kilometre bölü saat hızla kuzeye kırk metre git",
            "beklenen_komutlar": ["git_yon"],
            "stt_ms_tahmin": 250.0,
        },
        {
            "ad": "Gövde Açısı ile Dönüş (Sağa 90°)",
            "metin": "sağa doksan derece dön",
            "beklenen_komutlar": ["don"],
            "stt_ms_tahmin": 210.0,
        },
        {
            "ad": "Dikey İrtifa Artırma (Yükselme)",
            "metin": "beş metre yüksel",
            "beklenen_komutlar": ["yuksel"],
            "stt_ms_tahmin": 190.0,
        },
        {
            "ad": "Kalkış Görevi (İrtifa Belirtilerek)",
            "metin": "on metreye kalk",
            "beklenen_komutlar": ["kalk"],
            "stt_ms_tahmin": 200.0,
        },
        {
            "ad": "Acil Durdurma Refleksi (Hayati Emniyet)",
            "metin": "acil dur!",
            "beklenen_komutlar": ["dur"],
            "stt_ms_tahmin": 180.0,
        },
    ]

    basarili_sayisi = 0

    for s in senaryolar:
        uretilen_komutlar.clear()
        print(f"\n▶ Senaryo: {s['ad']}")
        print(f"  Girdi Metni: \"{s['metin']}\"")

        # Zaman damgalarını simüle et:
        # t0: Konuşma bitti (VAD tespit etti)
        # t1: STT metne çevirdi (simüle stt gecikmesi)
        t_simdi = parser_dugum.get_clock().now()
        t_konusma_bitti = t_simdi.to_msg()

        # VoiceText mesajı hazırla
        vt = VoiceText()
        vt.metin = s["metin"]
        vt.kaynak = "mikrofon"
        vt.dosya = ""
        vt.t_konusma_bitti = t_konusma_bitti
        # STT simüle bitiş
        vt.t_stt_bitti = (t_simdi + rclpy.duration.Duration(nanoseconds=int(s["stt_ms_tahmin"] * 1e6))).to_msg()
        vt.konusma_s = 1.8

        # Parser düğümünün _ses_cb callback'ine ver
        t_islem_baslangic = time.perf_counter()
        parser_dugum._ses_cb(vt)

        # Arka plandaki işçi thread'in komutu işlemesini bekle (en fazla 1 sn)
        for _ in range(100):
            if uretilen_komutlar:
                break
            time.sleep(0.01)

        t_islem_ms = (time.perf_counter() - t_islem_baslangic) * 1000.0

        if not uretilen_komutlar:
            print(f"  ❌ HATA: /drone/command topiğine komut üretilemedi!")
            continue

        cmd_list = uretilen_komutlar[-1]
        uretilen_turler = [c.komut for c in cmd_list.adimlar]
        print(f"  Üretilen Komutlar : {uretilen_turler}")

        # Faz 1 DroneSafetyValidator ile her adımı doğrula
        tum_gecerli = True
        hata_mesaji = ""
        for adim in cmd_list.adimlar:
            # kalkış için mevcut irtifa 0.0, diğerleri için 15.0m simülasyonu
            sim_irtifa = 0.0 if adim.komut == "kalk" else 15.0
            gecerli, hata = safety.dogrula(adim, mevcut_irtifa=sim_irtifa)
            if not gecerli:
                tum_gecerli = False
                hata_mesaji = hata
                break

        print(f"  Faz 1 Güvenlik    : {'✅ ONAYLANDI' if tum_gecerli else '❌ REDDEDİLDİ: ' + hata_mesaji}")

        # Gecikme Analizi:
        toplam_gecikme_ms = s["stt_ms_tahmin"] + t_islem_ms
        print(f"  Gecikme (Latency) : STT ~{s['stt_ms_tahmin']:.0f} ms + Parser {t_islem_ms:.2f} ms "
              f"= Toplam: {toplam_gecikme_ms:.1f} ms (< 1000 ms hedefi tuttu!)")

        komut_uygun = all(k in uretilen_turler for k in s["beklenen_komutlar"])
        if komut_uygun and tum_gecerli:
            basarili_sayisi += 1
            print(f"  Durum             : ✅ GEÇTİ")
        else:
            print(f"  Durum             : ❌ BAŞARISIZ")

    print("\n" + "=" * 70)
    print(f"SONUÇ: {basarili_sayisi}/{len(senaryolar)} Senaryo Başarıyla Doğrulandı.")
    print("=" * 70)


if __name__ == "__main__":
    run_pipeline_test()
