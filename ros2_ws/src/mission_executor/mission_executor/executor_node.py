#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
executor_node.py: Görev Yürütücü Düğüm (Mission Executor Node).
--------------------------------------------------------------
Faz 1 kapsamında /drone/command konusundan gelen sıralı komut listesini (CommandList)
dinler, kuyruğa alır ve PX4 Offboard arayüzü (PX4Interface) üzerinden sırayla yürütür.

Temel Görevler:
1. 20 Hz Heartbeat & Setpoint Döngüsü:
   - PX4 Failsafe mekanizmasının tetiklenmemesi için kesintisiz yayın yapar.
2. Komut Kuyruğu (Queue Management):
   - Adımları sırayla işler (kalk, git_yon, yuksel, alcal, don, git_koordinat, in, eve_don, dur).
3. Hedefe Ulaşma Denetimi (Distance & Velocity Thresholds):
   - Mevcut konum ile hedef konum arasındaki mesafe < 0.5 m VE hız < 0.3 m/s olduğunda
     adım tamamlandı sayılır ve sonraki adıma geçilir.
4. Geri Bildirim Yayını (/drone/feedback):
   - Her aşamada durum ("BEKLEMEDE", "KALKIYOR", "HAVADA", "YURUTULUYOR", "INIYOR")
     ve açıklayıcı mesajı yayınlar.
"""

import time
import math
from collections import deque

import rclpy
from rclpy.node import Node

# Projemizin özel mesaj tipleri
from drone_interfaces.msg import DroneCommand, CommandList, Feedback
from px4_msgs.msg import VehicleStatus

# Görev 1.3 ve 1.5 modülleri
from mission_executor.px4_interface import PX4Interface
from mission_executor.safety import DroneSafetyValidator


class MissionExecutorNode(Node):
    def __init__(self):
        super().__init__('mission_executor')

        # 1. PX4 Arayüzünü Başlat
        self.px4 = PX4Interface(self)

        # 2. Komut Kuyruğu ve Durum Değişkenleri
        self.komut_kuyrugu = deque()
        self.aktif_komut: DroneCommand = None
        self.durum = "BEKLEMEDE"
        self.adim_bekleme_zamani = 0.0
        self.hedefe_varis_ani = None
        self.tick_sayaci = 0

        # Hedefe varış toleransları
        self.VARIS_MESAFE_ESIGI = 0.5  # metre
        self.VARIS_HIZ_ESIGI = 0.3     # m/s
        self.BEKLEME_HOLD_SURESI = 0.3  # saniye (her adımdan sonra stabilizasyon süresi)

        # Dinamik Hız Yönetimi
        self.varsayilan_hiz: float = 5.0  # m/s (~18 km/sa varsayılan uçuş hızı)
        self.gecici_hiz_aktif: bool = False

        # 3. Subscriber: /drone/command
        self.sub_command = self.create_subscription(
            CommandList,
            '/drone/command',
            self._komut_listesi_cb,
            10
        )

        # 4. Publisher: /drone/feedback
        self.pub_feedback = self.create_publisher(
            Feedback,
            '/drone/feedback',
            10
        )

        # 5. Ana Yürütme Döngüsü: 20 Hz (0.05 sn)
        # PX4 Offboard modu en az 2 Hz gerektirir; 20 Hz güvenli ve akıcı kontrol sağlar.
        self.timer = self.create_timer(0.05, self._dongu_20hz)

        self.get_logger().info("MissionExecutorNode 20 Hz döngü ile başlatıldı. Komutlar bekleniyor...")
        self._feedback_yayinla("BEKLEMEDE", "Dron hazır, görev komutları bekleniyor.")

    def _dongu_20hz(self):
        """20 Hz periyodik ana döngü: Setpoint yayını ve görev yürütme."""
        # A) PX4 Heartbeat Setpoint Yayınla (PX4 Failsafe kuralı)
        self.px4.setpoint_yayinla()

        # Uçuş esnasında arm ve offboard modunu 1 Hz sıklıkla kontrol et / yenile
        self.tick_sayaci += 1
        if self.durum in ["KALKIYOR", "YURUTULUYOR"]:
            if self.tick_sayaci % 20 == 0:
                if not self.px4.armed:
                    self.px4.arm()
                if self.px4.nav_state != getattr(VehicleStatus, 'NAVIGATION_STATE_OFFBOARD', 14):
                    self.px4.offboard_moduna_gec()

        # B) Kuyrukta veya aktifte bir komut yoksa bekle
        if not self.aktif_komut and not self.komut_kuyrugu:
            return

        # C) Aktif komut yoksa kuyruktan sıradakini al
        if not self.aktif_komut and self.komut_kuyrugu:
            self.aktif_komut = self.komut_kuyrugu.popleft()
            self._yeni_komutu_baslat(self.aktif_komut)

        # D) Aktif komutun ilerlemesini kontrol et
        if self.aktif_komut:
            self._aktif_komut_denetle()

    def _komut_listesi_cb(self, msg: CommandList):
        """/drone/command konusundan gelen yeni komut listesi callback'i."""
        self.get_logger().info(f"Yeni komut listesi alındı: {len(msg.adimlar)} adım. Kuyruğa ekle: {msg.kuyruga_ekle}")

        # 1. HIZLI BYPASS: Acil 'dur' komutu var mı denetle (<5ms acil durum hattı)
        for adim in msg.adimlar:
            if adim.komut.lower().strip() == 'dur':
                self.get_logger().warning("🛑 ACİL DURDURMA ALINDI! Kuyruk iptal ediliyor, havada asılı kalınıyor.")
                self.komut_kuyrugu.clear()
                self.aktif_komut = None
                if self.gecici_hiz_aktif:
                    self.px4.hiz_ayarla(self.varsayilan_hiz)
                    self.gecici_hiz_aktif = False
                self.px4.hedef_yayinla(
                    x=self.px4.mevcut_x,
                    y=self.px4.mevcut_y,
                    z=self.px4.mevcut_z,
                    yaw=self.px4.mevcut_yaw
                )
                self.durum = "HAVADA"
                self._feedback_yayinla("ACIL_DURDURULDU", "Acil durdurma tetiklendi. Drone sabitlendi.")
                return

        # 2. GÜVENLİK DENETİMİ: Tüm adımları uçuş limitleri filtresinden geçir
        # Başlangıç: Dronun anlık irtifasını doğrudan al
        simule_irtifa = -self.px4.z
        for i, adim in enumerate(msg.adimlar, 1):
            gecerli, sebep = DroneSafetyValidator.dogrula(adim, mevcut_irtifa=simule_irtifa)
            if not gecerli:
                self.get_logger().error(f"❌ Güvenlik İhlali (Adım {i}): {sebep}")
                self._feedback_yayinla("REDDEDILDI", f"{i}. Adım Güvenlik İhlali: {sebep}")
                return

            # Bir sonraki adımın kontrolü için irtifayı güncelle
            k_tipi = adim.komut.lower().strip()
            if k_tipi == 'kalk':
                simule_irtifa = adim.metre
            elif k_tipi == 'yuksel':
                simule_irtifa += adim.metre
            elif k_tipi == 'alcal':
                simule_irtifa -= adim.metre
            elif k_tipi in ('in', 'eve_don'):
                simule_irtifa = 0.0

        # 3. Kuyruk Yönetimi
        if not msg.kuyruga_ekle:
            self.komut_kuyrugu.clear()
            self.aktif_komut = None

        for adim in msg.adimlar:
            self.komut_kuyrugu.append(adim)

        self._feedback_yayinla("YURUTULUYOR", f"{len(msg.adimlar)} yeni görev adımı kuyruğa alındı.")

    def _yeni_komutu_baslat(self, cmd: DroneCommand):
        """Yeni bir göreve başlarken hedef pozisyonu ve PX4 modunu ayarlar."""
        komut_tipi = cmd.komut.lower()
        self.hedefe_varis_ani = None

        hiz_degeri = getattr(cmd, 'hiz', 0.0)
        hiz_metin = f", hiz={hiz_degeri:.2f}m/s ({hiz_degeri*3.6:.1f}km/sa)" if hiz_degeri > 0.0 else ""
        self.get_logger().info(f"==> ADIM BAŞLATILIYOR: '{komut_tipi}' | metre={cmd.metre}, yon='{cmd.yon}', derece={cmd.derece}{hiz_metin}")

        # Özel Hız Denetimi: Komuta özel hız verilmişse bu adım boyunca uygula
        if hiz_degeri > 0.0:
            self.get_logger().info(f"⚡ Bu adım için özel hız uygulanıyor: {hiz_degeri:.2f} m/s ({hiz_degeri * 3.6:.1f} km/sa)")
            self.px4.hiz_ayarla(hiz_degeri)
            self.gecici_hiz_aktif = True

        if komut_tipi == 'kalk':
            irtifa = cmd.metre if cmd.metre > 0.0 else 3.0
            self.durum = "KALKIYOR"
            self._feedback_yayinla(self.durum, f"{irtifa} metreye kalkış yapılıyor.")

            # Hedef: mevcut x, y konumunda, mevcut Z'den irtifa kadar yukarıya (NED kuralı: yukarı negatif)
            hedef_z = self.px4.mevcut_z - abs(irtifa)
            self.px4.hedef_yayinla(
                x=self.px4.mevcut_x,
                y=self.px4.mevcut_y,
                z=hedef_z,
                yaw=self.px4.mevcut_yaw
            )

            # Offboard moduna geç ve ARM et
            self.px4.offboard_moduna_gec()
            self.px4.arm()

        elif komut_tipi in ['yuksel', 'alcal', 'irtifaya_cik']:
            self.durum = "YURUTULUYOR"
            if komut_tipi == 'yuksel':
                hedef_z = self.px4.mevcut_z - abs(cmd.metre)  # NED: yukarı eksi
                self._feedback_yayinla(self.durum, f"{cmd.metre} metre yükseliniyor.")
            elif komut_tipi == 'alcal':
                hedef_z = self.px4.mevcut_z + abs(cmd.metre)  # NED: aşağı artı
                self._feedback_yayinla(self.durum, f"{cmd.metre} metre alçalınıyor.")
            else:
                hedef_z = -abs(cmd.metre)  # İrtifaya çık
                self._feedback_yayinla(self.durum, f"{cmd.metre} metre irtifaya çıkılıyor.")

            self.px4.hedef_yayinla(
                x=self.px4.mevcut_x,
                y=self.px4.mevcut_y,
                z=hedef_z,
                yaw=self.px4.mevcut_yaw
            )

        elif komut_tipi == 'git_yon':
            self.durum = "YURUTULUYOR"
            yon = cmd.yon.lower()
            mesafe = abs(cmd.metre)

            # Gövde ekseninden NED koordinatlarına dönüştür
            dx_ned, dy_ned = self.px4.govde_yon_to_ned(mesafe, yon)
            hedef_x = self.px4.mevcut_x + dx_ned
            hedef_y = self.px4.mevcut_y + dy_ned

            self._feedback_yayinla(self.durum, f"{yon} yönünde {mesafe} metre ilerleniyor.")
            self.px4.hedef_yayinla(
                x=hedef_x,
                y=hedef_y,
                z=self.px4.mevcut_z,
                yaw=self.px4.mevcut_yaw
            )

        elif komut_tipi == 'don':
            self.durum = "YURUTULUYOR"
            rad_degisim = math.radians(cmd.derece)
            hedef_yaw = self.px4.mevcut_yaw + rad_degisim
            # [-pi, pi] aralığına normalize et
            hedef_yaw = math.atan2(math.sin(hedef_yaw), math.cos(hedef_yaw))

            self._feedback_yayinla(self.durum, f"{cmd.derece} derece dönülüyor.")
            self.px4.hedef_yayinla(
                x=self.px4.mevcut_x,
                y=self.px4.mevcut_y,
                z=self.px4.mevcut_z,
                yaw=hedef_yaw
            )

        elif komut_tipi == 'git_koordinat':
            self.durum = "YURUTULUYOR"
            hedef_x, hedef_y = self.px4.enlem_boylam_fark_to_ned(cmd.enlem, cmd.boylam)
            hedef_z = -abs(cmd.metre) if cmd.metre > 0 else self.px4.mevcut_z

            self._feedback_yayinla(self.durum, f"GPS ({cmd.enlem}, {cmd.boylam}) koordinatına gidiliyor.")
            self.px4.hedef_yayinla(
                x=hedef_x,
                y=hedef_y,
                z=hedef_z,
                yaw=self.px4.mevcut_yaw
            )

        elif komut_tipi == 'bekle':
            self.durum = "HAVADA"
            self.adim_bekleme_zamani = time.time() + (cmd.saniye if cmd.saniye > 0 else 1.0)
            self._feedback_yayinla(self.durum, f"{cmd.saniye} saniye havada bekleniyor.")

        elif komut_tipi == 'in':
            self.durum = "INIYOR"
            self._feedback_yayinla(self.durum, "İniş yapılıyor...")
            self.px4.inis_yap()

        elif komut_tipi == 'eve_don':
            self.durum = "YURUTULUYOR"
            self._feedback_yayinla(self.durum, "Eve dönüş (RTL) moduna geçiliyor.")
            self.px4.eve_don()

        elif komut_tipi == 'hiz_ayarla':
            yeni_hiz = getattr(cmd, 'hiz', 0.0)
            if yeni_hiz == 0.0:
                yeni_hiz = cmd.metre
            self.varsayilan_hiz = float(yeni_hiz)
            self.px4.hiz_ayarla(self.varsayilan_hiz)
            self.gecici_hiz_aktif = False
            self.durum = "HAVADA"
            self._feedback_yayinla(self.durum, f"Varsayılan uçuş hızı {self.varsayilan_hiz:.2f} m/s ({self.varsayilan_hiz * 3.6:.1f} km/sa) olarak ayarlandı.")
            self.aktif_komut = None

        elif komut_tipi == 'dur':
            self.durum = "HAVADA"
            # Olduğu yerde kal
            self.px4.hedef_yayinla(
                x=self.px4.mevcut_x,
                y=self.px4.mevcut_y,
                z=self.px4.mevcut_z,
                yaw=self.px4.mevcut_yaw
            )
            self.komut_kuyrugu.clear()
            self._adimi_bitir("HAVADA", "Acil duruldu, havada asılı kalınıyor.")

        else:
            self.get_logger().warning(f"Bilinmeyen komut: {komut_tipi}")
            self._adimi_bitir()

    def _adimi_bitir(self, durum: str = "HAVADA", mesaj: str = ""):
        """Aktif adımı tamamlar, geçici hız atanmışsa varsayılan hıza geri döner."""
        if self.gecici_hiz_aktif:
            self.get_logger().info(
                f"🔄 Adım tamamlandı. Uçuş hızı varsayılana sıfırlanıyor: {self.varsayilan_hiz:.2f} m/s ({self.varsayilan_hiz * 3.6:.1f} km/sa)"
            )
            self.px4.hiz_ayarla(self.varsayilan_hiz)
            self.gecici_hiz_aktif = False

        if mesaj:
            self.durum = durum
            self._feedback_yayinla(durum, mesaj)

        self.aktif_komut = None
        self.hedefe_varis_ani = None

    def _aktif_komut_denetle(self):
        """Aktif komutun hedefine ulaşıp ulaşmadığını denetler."""
        komut_tipi = self.aktif_komut.komut.lower()

        # 1. Bekleme komutu kontrolü
        if komut_tipi == 'bekle':
            if time.time() >= self.adim_bekleme_zamani:
                self.get_logger().info("Bekleme süresi tamamlandı.")
                self._adimi_bitir("HAVADA", "Bekleme tamamlandı.")
            return

        # 2. İniş komutu kontrolü (motorlar disarm olunca biter)
        if komut_tipi == 'in':
            if not self.px4.armed:
                self.get_logger().info("İniş tamamlandı ve motorlar durduruldu.")
                self._adimi_bitir("BEKLEMEDE", "İniş başarıyla tamamlandı.")
            return

        # 3. Eve Dönüş (RTL) kontrolü
        if komut_tipi == 'eve_don':
            if not self.px4.armed:
                self.get_logger().info("Eve dönüş ve iniş tamamlandı.")
                self._adimi_bitir("BEKLEMEDE", "Eve dönüş başarıyla tamamlandı.")
            return

        # 4. Pozisyon / İrtifa / Yön / Dönüş komutları için mesafe ve hız kontrolü
        dx = self.px4.hedef_x - self.px4.mevcut_x
        dy = self.px4.hedef_y - self.px4.mevcut_y
        dz = self.px4.hedef_z - self.px4.mevcut_z
        kalan_mesafe = math.sqrt(dx**2 + dy**2 + dz**2)

        # Yaw hatası (don komutu için)
        yaw_farki = abs(math.atan2(
            math.sin(self.px4.hedef_yaw - self.px4.mevcut_yaw),
            math.cos(self.px4.hedef_yaw - self.px4.mevcut_yaw)
        ))

        mevcut_hiz = math.sqrt(self.px4.mevcut_vx**2 + self.px4.mevcut_vy**2 + self.px4.mevcut_vz**2)

        yaw_uygun = (yaw_farki < 0.17) if komut_tipi == 'don' else True

        # Hedefe varış kriteri: Mesafe < 0.5 m VE Hız < 0.3 m/s (ve dönüş için açı farkı < 10°)
        if kalan_mesafe < self.VARIS_MESAFE_ESIGI and mevcut_hiz < self.VARIS_HIZ_ESIGI and yaw_uygun:
            if self.hedefe_varis_ani is None:
                self.hedefe_varis_ani = time.time()
                self.get_logger().info(f"Hedefe ulaşıldı (Kalan: {kalan_mesafe:.2f}m, Yaw farkı: {math.degrees(yaw_farki):.1f}°, Hız: {mevcut_hiz:.2f}m/s). Sabitlenme bekleniyor...")

            # 1 saniye boyunca hedefe yakın ve sakin durduysa adımı bitir
            if time.time() - self.hedefe_varis_ani >= self.BEKLEME_HOLD_SURESI:
                self.get_logger().info(f"Adım tamamlandı: {self.aktif_komut.komut}")
                self._adimi_bitir("HAVADA", f"'{self.aktif_komut.komut}' adımı tamamlandı.")
        else:
            # Hedef dışına savrulduysa zamanlayıcıyı sıfırla
            self.hedefe_varis_ani = None

    def _feedback_yayinla(self, durum: str, mesaj: str):
        """/drone/feedback konusuna anlık durum yayını yapar."""
        fb = Feedback()
        fb.durum = durum
        fb.mesaj = mesaj
        self.pub_feedback.publish(fb)


def main(args=None):
    rclpy.init(args=args)
    node = MissionExecutorNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        node.get_logger().info("MissionExecutor klavyeden durduruldu.")
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()

