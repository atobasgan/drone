#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ADIM 5: ROS 2 KOMUT AYRIŞTIRICI DÜĞÜMÜ (command_parser)
======================================================
Bu düğüm, sesli veya yazılı Türkçe metinleri dinler, '04_komut_cozucu'
boru hattından geçirerek drone_interfaces mesaj formatına çevirir ve yayınlar.

İŞ PARÇACIĞI MİMARİSİ (acil komut hiçbir zaman beklemez):

  /voice/text ─┐                          ┌─ acil kelime? ── EVET ─> hemen 'dur' yayınla
  /voice/stt  ─┴─> callback (hiç bloklanmaz) ┤                        + bekleyen işleri iptal et
                                          └─ HAYIR ─> _is_kuyrugu ─> [LLM işçi thread'i]

  Eskiden callback'ler LLM kilidini bekliyordu: 3 normal cümle art arda gelirse
  executor'ın 3 thread'i de kilitte/LLM'de takılı kalıyor, arkadan gelen "dur" için
  boş thread kalmıyordu (LLM zaman aşımı 15 sn -> "dur" saniyelerce gecikebilirdi).
  Artık callback'ler yalnızca normalize + acil kontrolü yapıp HEMEN döner; LLM işi
  tek bir işçi thread'inde sırayla yapılır.

  İptal nesli (_iptal_nesli): "dur" geldiğinde sayaç artar. LLM o sırada daha önceki
  bir cümleyi çözüyorsa, sonucu geldiğinde nesil değişmiş olur ve komut YAYINLANMAZ.
  Aksi halde "dur"dan sonra eski bir "kuzeye 50 m git" drone'u yeniden hareket ettirirdi.

Girişler:
   - /voice/text (std_msgs/String): Klavye / test girdileri.
   - /voice/stt (drone_interfaces/VoiceText): Faz 3 ses modülü (11_stt_node).
Çıkışlar:
   - /drone/command (drone_interfaces/CommandList): executor_node için görev adımları
     (zaman damgaları, metin, kaynak ve ses kaynağı dahil).
   - /drone/feedback (drone_interfaces/Feedback): Durum ve kullanıcı bilgilendirme metinleri.
"""

import importlib.util
import os
import queue
import threading
from dataclasses import dataclass
from typing import Any, Dict, Optional

import rclpy
from rclpy.callback_groups import MutuallyExclusiveCallbackGroup, ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.time import Time
from std_msgs.msg import String

# Mesaj tipleri yoksa düğüm AÇILMAMALI (sahte dataclass yedeği kaldırıldı).
from drone_interfaces.msg import CommandList, DroneCommand, Feedback, VoiceText

# ==============================================================================
# ÖNCEKİ ADIMLARIN MODÜLLERİNİ YÜKLEME
# Sessiz yedek YOK: modül yüklenemezse import hatası fırlar ve düğüm açılmaz.
# (Eskiden 03 yüklenemezse acil_mi kaba bir lambda'ya düşüyordu; hata görünmüyordu.)
# ==============================================================================
modul_dizini = os.path.dirname(os.path.abspath(__file__))


def _modul_yukle(ad: str, dosya: str):
    yol = os.path.join(modul_dizini, dosya)
    spec = importlib.util.spec_from_file_location(ad, yol)
    if spec is None or spec.loader is None:
        raise ImportError(f"{dosya} bulunamadı: {yol}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


normalize_et = _modul_yukle("normalizer", "02_turkce_normalizasyon.py").normalize_et
acil_mi = _modul_yukle("fast_path", "03_fast_path.py").acil_mi
_mod_cozucu = _modul_yukle("komut_cozucu", "04_komut_cozucu.py")
KomutCozucu = _mod_cozucu.KomutCozucu
Cozum = _mod_cozucu.Cozum
msg_alanlarina = _modul_yukle("llm_mod", "01_llm_prompt_ve_parametreler.py").msg_alanlarina


# ==============================================================================
# YARDIMCI DÖNÜŞTÜRÜCÜ: JSON Adımından ROS 2 DroneCommand Mesajına
# ==============================================================================
def adim_to_msg(adim: Dict[str, Any]) -> DroneCommand:
    """
    Sözlük formatındaki ayrıştırılmış adımı DroneCommand mesaj nesnesine dönüştürür.
    Örnek: {'komut': 'yuksel', 'metre': 20.0} -> DroneCommand(komut='yuksel', metre=20.0, ...)
    """
    msg = DroneCommand()
    temiz_alanlar = msg_alanlarina(adim)
    if temiz_alanlar.get('komut') == 'hiz_ayarla' and 'hiz' in temiz_alanlar:
        temiz_alanlar['mps'] = temiz_alanlar.pop('hiz')   # DroneCommand.msg alanı: mps
    for alan, deger in temiz_alanlar.items():
        if hasattr(msg, alan):
            # Sayısal alanları float/int tipine güvenle dök
            if isinstance(deger, (int, float)):
                setattr(msg, alan, float(deger))
            else:
                setattr(msg, alan, str(deger))
    return msg


@dataclass
class _Is:
    """LLM işçi thread'ine giden iş."""
    ham: str
    norm: str
    ses: Optional[Any]          # VoiceText ya da None (yazılı metin)
    t_metin_geldi: Time
    nesil: int                  # kuyruğa girdiği andaki iptal nesli


# ==============================================================================
# ROS 2 PARSER DÜĞÜMÜ
# ==============================================================================
class ParserNode(Node):
    """
    Türkçe konuşma/metin girdilerini ayrıştırıp /drone/command üzerinden
    yürütücü düğüme (executor_node) aktaran ROS 2 düğümü.
    """

    def __init__(self):
        super().__init__('command_parser')

        # 1. Parametre Tanımlamaları
        p = self.declare_parameter
        self.llm_aktif = p('llm_acik', True).value
        self.hizli_yol_aktif = p('hizli_yol_acik', True).value
        self.onbellek_boyutu = int(p('onbellek_boyutu', 256).value)
        self.llm_url = p('llm_url', 'http://127.0.0.1:8080').value
        is_kuyrugu_boyutu = int(p('is_kuyrugu_boyutu', 4).value)
        # Boş -> ros2_ws/src/mission_executor/config/yerler.json (executor ile aynı dosya olmalı)
        yer_dosyasi = str(p('yer_dosyasi', '').value) or None

        # 2. Komut Çözücü Motorunu Başlat
        self.cozucu = KomutCozucu(
            llm_aktif=self.llm_aktif,
            hizli_yol_aktif=self.hizli_yol_aktif,
            onbellek_boyutu=self.onbellek_boyutu,
            yer_dosyasi=yer_dosyasi
        )

        # 3. Yayıncılar (Publishers)
        self.komut_pub = self.create_publisher(CommandList, '/drone/command', 10)
        self.feedback_pub = self.create_publisher(Feedback, '/drone/feedback', 10)

        # 4. İş Parçacığı Yönetimi
        # LLM'e aynı anda tek istek gider (ısınma isteği ile işçi thread'i arasında kilit).
        self._llm_kilit = threading.Lock()
        # Acil olmayan cümleler bu kuyruktan TEK işçi thread'ine gider; callback beklemez.
        self._is_kuyrugu: "queue.Queue[Optional[_Is]]" = queue.Queue(maxsize=is_kuyrugu_boyutu)
        # "dur" her geldiğinde artar; eski nesilden kalan LLM sonuçları yayınlanmaz.
        self._iptal_nesli = 0
        self._nesil_kilit = threading.Lock()

        cb_group = ReentrantCallbackGroup()
        self.sub_text = self.create_subscription(
            String, '/voice/text', self._metin_cb, 10, callback_group=cb_group)
        self.sub_stt = self.create_subscription(
            VoiceText, '/voice/stt', self._ses_cb, 10, callback_group=cb_group)

        self._calisiyor = True
        self._isci = threading.Thread(target=self._isci_dongusu, name='llm_isci', daemon=True)
        self._isci.start()

        # 5. Asenkron LLM Isıtma Timer'ı (Başlangıçta düğümü dondurmamak için)
        if self.llm_aktif:
            self._isinma_timer = self.create_timer(
                0.1,
                self._isit_timer_cb,
                callback_group=MutuallyExclusiveCallbackGroup()
            )

        self.get_logger().info(
            f"Parser Düğümü Başlatıldı. LLM: {'Aktif (' + self.llm_url + ')' if self.llm_aktif else 'Kapalı'}, "
            f"Hızlı Yol: {'Açık' if self.hizli_yol_aktif else 'Kapalı'}"
        )

    # ------------------------------------------------------------------ ısınma
    def _isit_timer_cb(self):
        """Düğüm ayağa kalktıktan hemen sonra tek sefer çalışan ısınma fonksiyonu."""
        self._isinma_timer.cancel()
        self.get_logger().info("LLM ısınma (warm-up) isteği gönderiliyor...")

        with self._llm_kilit:
            if not self.cozucu.saglikli(sunucu_url=self.llm_url):
                self.get_logger().warning(
                    f"⚠️ llama-server'a ulaşılamadı ({self.llm_url}); yalnızca Hızlı Yol (Fast-Path) ve Acil Durdurma devrede."
                )
                return
            basarili = self.cozucu.isit(sunucu_url=self.llm_url)

        if basarili:
            self.get_logger().info("✅ LLM başarıyla ısıtıldı. KV-Cache hazır.")
        else:
            self.get_logger().warning(
                f"⚠️ llama-server'a ulaşılamadı ({self.llm_url}). "
                "Düğüm çalışmaya devam ediyor; yalnızca Hızlı Yol (Fast-Path) ve Acil Durdurma devrede."
            )

    # ------------------------------------------------------------------ girişler
    def _metin_cb(self, msg: String):
        """/voice/text konusundan gelen metin callback'i."""
        ham_metin = msg.data.strip()
        if ham_metin:
            self._al(ham_metin, ses_msg=None)

    def _ses_cb(self, msg: VoiceText):
        """/voice/stt konusundan gelen ses metni callback'i."""
        ham_metin = msg.metin.strip()
        if ham_metin:
            self._al(ham_metin, ses_msg=msg)

    def _al(self, ham_metin: str, ses_msg=None):
        """
        Callback'ten çağrılır ve HİÇBİR ZAMAN LLM'i beklemez.
        Acil cümle burada anında çözülür; diğerleri işçi kuyruğuna bırakılır.
        """
        t_metin_geldi = self.get_clock().now()
        norm_metin = normalize_et(ham_metin)

        if acil_mi(norm_metin):
            # 1) Bundan önce söylenmiş ve henüz yayınlanmamış her şeyi geçersiz kıl.
            with self._nesil_kilit:
                self._iptal_nesli += 1
            atilan = self._kuyrugu_bosalt()
            if atilan:
                self.get_logger().warning(f"🛑 Acil komut: bekleyen {atilan} cümle iptal edildi.")
            # 2) Kilitsiz çöz (acil yol LLM'e hiç gitmez) ve hemen yayınla.
            cozum = self.cozucu.coz(norm_metin, onceden_normalize=True)
            self._sonucu_yayinla(cozum, ham_metin, ses_msg, t_metin_geldi)
            return

        with self._nesil_kilit:
            nesil = self._iptal_nesli
        try:
            self._is_kuyrugu.put_nowait(_Is(ham_metin, norm_metin, ses_msg, t_metin_geldi, nesil))
        except queue.Full:
            self.get_logger().warning(f"❌ Parser meşgul, cümle atlandı: '{ham_metin}'")
            self._feedback("REDDEDILDI", f"Meşgulüm, tekrar söyleyin: '{ham_metin}'")

    def _kuyrugu_bosalt(self) -> int:
        sayi = 0
        while True:
            try:
                is_ = self._is_kuyrugu.get_nowait()
            except queue.Empty:
                return sayi
            if is_ is not None:
                sayi += 1

    # ------------------------------------------------------------------ LLM işçisi
    def _isci_dongusu(self):
        while self._calisiyor:
            is_ = self._is_kuyrugu.get()
            if is_ is None:          # kapanış işareti
                return
            try:
                with self._llm_kilit:
                    cozum = self.cozucu.coz(is_.norm, onceden_normalize=True)
            except Exception as e:  # işçi thread'i asla ölmemeli
                self.get_logger().error(f"Çözücü hatası '{is_.ham}': {e}")
                self._feedback("REDDEDILDI", f"İç hata: '{is_.ham}'")
                continue

            with self._nesil_kilit:
                gecersiz = is_.nesil != self._iptal_nesli
            if gecersiz:
                self.get_logger().warning(
                    f"⏭️ '{is_.ham}' çözüldü ama arada acil durdurma geldi; YAYINLANMADI.")
                continue
            self._sonucu_yayinla(cozum, is_.ham, is_.ses, is_.t_metin_geldi)

    # ------------------------------------------------------------------ çıktı
    def _feedback(self, durum: str, mesaj: str):
        fb = Feedback()
        fb.durum = durum
        fb.mesaj = mesaj
        self.feedback_pub.publish(fb)

    def _sonucu_yayinla(self, cozum, ham_metin: str, ses_msg, t_metin_geldi: Time):
        t_komut_hazir = self.get_clock().now()

        # 1. Komut Anlaşılamadıysa veya Boşsa:
        if not cozum.komut_var:
            self.get_logger().warning(
                f"❌ Reddedildi: '{ham_metin}' -> [{cozum.kaynak}] {cozum.hata} ({cozum.sure_ms:.1f} ms)"
            )
            self._feedback("REDDEDILDI", f"Anlaşılamadı: '{cozum.metin}' ({cozum.hata})")
            return

        # 2. Başarılı Komut Listesini Oluştur
        cikti = CommandList()
        cikti.adimlar = [adim_to_msg(adim) for adim in cozum.adimlar]
        cikti.kuyruga_ekle = cozum.kuyruga_ekle
        cikti.metin = cozum.metin
        cikti.kaynak = cozum.kaynak
        cikti.t_metin_geldi = t_metin_geldi.to_msg()
        cikti.t_komut_hazir = t_komut_hazir.to_msg()

        if ses_msg is not None:
            cikti.t_konusma_bitti = ses_msg.t_konusma_bitti
            cikti.t_stt_bitti = ses_msg.t_stt_bitti
            cikti.ses_kaynagi = ses_msg.kaynak
            t0 = ses_msg.t_konusma_bitti.sec + ses_msg.t_konusma_bitti.nanosec / 1e9
            t1 = ses_msg.t_stt_bitti.sec + ses_msg.t_stt_bitti.nanosec / 1e9
            self.get_logger().info(
                f"🎤 Ses [{ses_msg.kaynak}]: {ses_msg.konusma_s:.1f} sn konuşma, STT {(t1 - t0) * 1000:.0f} ms"
            )
        else:
            # Yazılı metinde konuşma yok; başlangıç = metnin geldiği an
            cikti.t_konusma_bitti = t_metin_geldi.to_msg()
            cikti.ses_kaynagi = ""

        # 3. /drone/command Konusuna Yayınla
        self.komut_pub.publish(cikti)

        # 4. Geri Bildirim Yayınla
        self._feedback(
            "ACIL_DURDURULDU" if cozum.kaynak == "acil" else "YURUTULUYOR",
            f"Komut işlendi ({cozum.kaynak}): {len(cozum.adimlar)} adım.",
        )

        # 5. Terminale Anlaşılır Bilgi Bas
        llm_bilgi = f", LLM süresi: {cozum.llm_ms:.1f} ms" if cozum.kaynak == "llm" else ""
        kuyruk_bilgi = " [Kuyruğa Eklenecek]" if cozum.kuyruga_ekle else " [Mevcut Görevi İptal Et]"
        bekleme_ms = (t_komut_hazir - t_metin_geldi).nanoseconds / 1e6
        self.get_logger().info(
            f"⚡ Çözüldü: '{ham_metin}' -> {len(cozum.adimlar)} adım [{cozum.kaynak}]{kuyruk_bilgi} "
            f"Çözüm: {cozum.sure_ms:.2f} ms, metin->komut: {bekleme_ms:.1f} ms{llm_bilgi}"
        )

    def kapat(self):
        self._calisiyor = False
        self._kuyrugu_bosalt()
        try:
            self._is_kuyrugu.put_nowait(None)
        except queue.Full:
            pass


# ==============================================================================
# MAIN FONKSİYONU
# ==============================================================================
def main(args=None):
    rclpy.init(args=args)
    node = ParserNode()

    # Callback'ler artık bloklanmadığı için 2 thread yeter: biri abonelikler,
    # biri ısınma timer'ı (ısınma LLM kilidini tutarken abonelikler çalışmaya devam eder).
    executor = MultiThreadedExecutor(num_threads=2)
    executor.add_node(node)

    try:
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        node.kapat()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
