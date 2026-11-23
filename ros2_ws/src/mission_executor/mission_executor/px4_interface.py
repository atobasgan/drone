#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
px4_interface.py
================
PX4 Autopilot ile ROS 2 (uXRCE-DDS) arasındaki iletişimi tek bir çatı altında
toplayan Donanım Soyutlama Katmanı (Hardware Abstraction Layer - HAL).

Görev 1.3 Kapsamı:
- Publisher'lar: offboard_control_mode, trajectory_setpoint, vehicle_command
- Subscriber'lar (QoS: BEST_EFFORT + TRANSIENT_LOCAL + depth 1):
  vehicle_local_position, vehicle_global_position, vehicle_status
- arm(), disarm(), offboard_moduna_gec(), in(), eve_don()
- hedef_yayinla(x, y, z, yaw)
- Dönüşümler: govde_to_ned, enlem_boylam_to_ned

Telemetri tazeliği: 'hazir' yalnızca konum verisi GEÇERLİ (xy_valid, z_valid) ve
son mesaj 'telemetri_zaman_asimi_s'den yeni ise True'dur. Agent/PX4 bağlantısı
koparsa son konum sonsuza kadar "güncel" sanılmaz.
"""

import math
from typing import Tuple, Optional
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy, HistoryPolicy

from px4_msgs.msg import (
    BatteryStatus,
    OffboardControlMode,
    TrajectorySetpoint,
    VehicleCommand,
    VehicleLandDetected,
    VehicleLocalPosition,
    VehicleGlobalPosition,
    VehicleStatus,
)

from mission_executor.safety import Poz, enlem_boylam_to_ned as _enlem_boylam_to_ned

# PX4 navigasyon durumları (px4_msgs/VehicleStatus)
NAV_AUTO_RTL = getattr(VehicleStatus, 'NAVIGATION_STATE_AUTO_RTL', 5)
NAV_DESCEND = getattr(VehicleStatus, 'NAVIGATION_STATE_DESCEND', 12)
NAV_OFFBOARD = getattr(VehicleStatus, 'NAVIGATION_STATE_OFFBOARD', 14)
NAV_AUTO_LAND = getattr(VehicleStatus, 'NAVIGATION_STATE_AUTO_LAND', 18)
NAV_AUTO_PRECLAND = getattr(VehicleStatus, 'NAVIGATION_STATE_AUTO_PRECLAND', 20)


class PX4Interface:
    """PX4 Autopilot ile konuşan yardımcı sürücü sınıfı."""

    def __init__(self, node: Node, telemetri_zaman_asimi_s: float = 0.5):
        self.node = node
        self.telemetri_zaman_asimi_s = float(telemetri_zaman_asimi_s)

        # ----------------------------------------------------------------------
        # QoS PROFİLLERİ (PX4 uXRCE-DDS Standardı)
        # ----------------------------------------------------------------------
        # Abone QoS: BEST_EFFORT + TRANSIENT_LOCAL + depth 1
        # (PX4 sensör konuları bu QoS ile yayınlanır, eşleşmezse veri gelmez!)
        self.qos_sub = QoSProfile(
            reliability=ReliabilityPolicy.BEST_EFFORT,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
            history=HistoryPolicy.KEEP_LAST,
            depth=1,
        )

        # Yayıncı QoS
        self.qos_pub = QoSProfile(
            reliability=ReliabilityPolicy.BEST_EFFORT,
            durability=DurabilityPolicy.VOLATILE,
            history=HistoryPolicy.KEEP_LAST,
            depth=1,
        )

        # ----------------------------------------------------------------------
        # PUBLISHER'LAR (PX4'e Emir Gönderenler)
        # ----------------------------------------------------------------------
        self.pub_offboard_mode = self.node.create_publisher(
            OffboardControlMode, "/fmu/in/offboard_control_mode", self.qos_pub
        )
        self.pub_trajectory_setpoint = self.node.create_publisher(
            TrajectorySetpoint, "/fmu/in/trajectory_setpoint", self.qos_pub
        )
        self.pub_vehicle_command = self.node.create_publisher(
            VehicleCommand, "/fmu/in/vehicle_command", self.qos_pub
        )

        # ----------------------------------------------------------------------
        # SUBSCRIBER'LAR (PX4'ten Veri Dinleyenler)
        # ----------------------------------------------------------------------
        self.sub_local_pos = self.node.create_subscription(
            VehicleLocalPosition,
            "/fmu/out/vehicle_local_position",
            self._cb_local_position,
            self.qos_sub,
        )
        self.sub_local_pos_v1 = self.node.create_subscription(
            VehicleLocalPosition,
            "/fmu/out/vehicle_local_position_v1",
            self._cb_local_position,
            self.qos_sub,
        )
        self.sub_global_pos = self.node.create_subscription(
            VehicleGlobalPosition,
            "/fmu/out/vehicle_global_position",
            self._cb_global_position,
            self.qos_sub,
        )
        self.sub_global_pos_v1 = self.node.create_subscription(
            VehicleGlobalPosition,
            "/fmu/out/vehicle_global_position_v1",
            self._cb_global_position,
            self.qos_sub,
        )
        self.sub_status = self.node.create_subscription(
            VehicleStatus,
            "/fmu/out/vehicle_status",
            self._cb_vehicle_status,
            self.qos_sub,
        )
        self.sub_status_v1 = self.node.create_subscription(
            VehicleStatus,
            "/fmu/out/vehicle_status_v1",
            self._cb_vehicle_status,
            self.qos_sub,
        )
        # İniş algılama (havada/yerde) ve batarya: güvenlik katmanı için
        self._ek_abonelikler = []
        for ek in ("", "_v1"):
            self._ek_abonelikler.append(self.node.create_subscription(
                VehicleLandDetected, f"/fmu/out/vehicle_land_detected{ek}",
                self._cb_land_detected, self.qos_sub))
            self._ek_abonelikler.append(self.node.create_subscription(
                BatteryStatus, f"/fmu/out/battery_status{ek}",
                self._cb_battery, self.qos_sub))

        # ----------------------------------------------------------------------
        # DRONE DURUM DEĞİŞKENLERİ
        # ----------------------------------------------------------------------
        # Yerel NED Konumu (X: Kuzey, Y: Doğu, Z: Aşağı - eksi irtifa)
        self.x: float = 0.0
        self.y: float = 0.0
        self.z: float = 0.0
        self.yaw: float = 0.0          # Radyan
        self.vx: float = 0.0
        self.vy: float = 0.0
        self.vz: float = 0.0

        # Küresel Konum (GPS)
        self.lat: float = 0.0
        self.lon: float = 0.0
        self.alt: float = 0.0

        # PX4 Durum Bayrakları
        self.arming_state: int = 0
        self.nav_state: int = 0
        self.veri_aliyor_mu: bool = False

        # Konum geçerliliği ve tazeliği
        self.xy_valid: bool = False
        self.z_valid: bool = False
        self._son_konum_ns: Optional[int] = None     # son konum mesajının alındığı an (node saati)
        # PX4 yerel NED çerçevesinin ORİJİNİ (git_koordinat bu noktaya göre hesaplanır)
        self.xy_global: bool = False
        self.ref_lat: float = 0.0
        self.ref_lon: float = 0.0

        # İniş algılayıcı ve batarya (mesaj gelmezse None / bilinmiyor)
        self.landed: Optional[bool] = None
        self.batarya_kalan: Optional[float] = None

        # Aktif Nihai Hedef Değişkenleri (Final Target)
        self.hedef_x: float = 0.0
        self.hedef_y: float = 0.0
        self.hedef_z: float = 0.0
        self.hedef_yaw: float = 0.0

        # Hız Sınırlı Ara Hedef Değişkenleri (Interpolated Setpoint - hiz * dt)
        self.setpoint_x: float = 0.0
        self.setpoint_y: float = 0.0
        self.setpoint_z: float = 0.0
        self.hiz_siniri: float = 5.0  # m/s (0.0 ise PX4 varsayılan maksimum hızı)

    @property
    def mevcut_x(self) -> float:
        return self.x

    @property
    def mevcut_y(self) -> float:
        return self.y

    @property
    def mevcut_z(self) -> float:
        return self.z

    @property
    def mevcut_yaw(self) -> float:
        return self.yaw

    @property
    def mevcut_vx(self) -> float:
        return self.vx

    @property
    def mevcut_vy(self) -> float:
        return self.vy

    @property
    def mevcut_vz(self) -> float:
        return self.vz

    @property
    def armed(self) -> bool:
        return self.arming_state == getattr(VehicleStatus, 'ARMING_STATE_ARMED', 2)

    @property
    def offboardda(self) -> bool:
        return self.nav_state == NAV_OFFBOARD

    @property
    def telemetri_yasi_s(self) -> float:
        """Son konum mesajından bu yana geçen süre (hiç gelmediyse sonsuz)."""
        if self._son_konum_ns is None:
            return math.inf
        return (self.node.get_clock().now().nanoseconds - self._son_konum_ns) / 1e9

    @property
    def hazir(self) -> bool:
        """Konum verisi var, PX4'e göre geçerli ve BAYAT DEĞİL."""
        return (self.veri_aliyor_mu and self.xy_valid and self.z_valid
                and self.telemetri_yasi_s <= self.telemetri_zaman_asimi_s)

    @property
    def yerde(self) -> bool:
        """İniş algılayıcısına göre yerde mi? Mesaj yoksa: arm değilse yerde say."""
        if self.landed is not None:
            return bool(self.landed)
        return not self.armed

    @property
    def havada(self) -> bool:
        return self.armed and not self.yerde

    @property
    def batarya_orani(self) -> float:
        """0..1; bilinmiyorsa 1.0 (batarya mesajı yayınlanmıyorsa kontrolü kilitlememek için)."""
        b = self.batarya_kalan
        if b is None or not math.isfinite(b) or b < 0.0:
            return 1.0
        return float(b)

    @property
    def ref_latlon(self) -> Optional[Tuple[float, float]]:
        """NED orijininin (enlem, boylam)'ı; PX4 global referans vermediyse None."""
        if not self.xy_global:
            return None
        return (float(self.ref_lat), float(self.ref_lon))

    def poz(self) -> Poz:
        return Poz(float(self.x), float(self.y), float(self.z), float(self.yaw))

    # ==========================================================================
    # SUBSCRIBER CALLBACK'LERİ
    # ==========================================================================

    def _cb_local_position(self, msg: VehicleLocalPosition):
        """PX4 yerel konum bilgisini günceller."""
        self.x = msg.x
        self.y = msg.y
        self.z = msg.z
        if math.isfinite(msg.heading):     # heading geçici olarak NaN olabilir
            self.yaw = msg.heading
        self.vx = msg.vx
        self.vy = msg.vy
        self.vz = msg.vz
        self.xy_valid = bool(msg.xy_valid)
        self.z_valid = bool(msg.z_valid)
        self.xy_global = bool(msg.xy_global)
        self.ref_lat = msg.ref_lat
        self.ref_lon = msg.ref_lon
        self._son_konum_ns = self.node.get_clock().now().nanoseconds
        self.veri_aliyor_mu = True

    def _cb_land_detected(self, msg: VehicleLandDetected):
        self.landed = bool(msg.landed)

    def _cb_battery(self, msg: BatteryStatus):
        self.batarya_kalan = float(msg.remaining)

    def _cb_global_position(self, msg: VehicleGlobalPosition):
        """PX4 küresel GPS konumunu günceller."""
        self.lat = msg.lat
        self.lon = msg.lon
        self.alt = msg.alt

    def _cb_vehicle_status(self, msg: VehicleStatus):
        """PX4 arm/nav uçuş modunu günceller."""
        self.arming_state = msg.arming_state
        self.nav_state = msg.nav_state

    # ==========================================================================
    # YARDIMCI ZAMAN FONKSİYONU
    # ==========================================================================

    def _get_timestamp_microseconds(self) -> int:
        """PX4 mesajları için mikrosaniye cinsinden zaman damgası üretir."""
        return int(self.node.get_clock().now().nanoseconds / 1000)

    # ==========================================================================
    # VEHICLE COMMAND GÖNDERME METODLARI
    # ==========================================================================

    def _komut_gonder(
        self,
        command: int,
        param1: float = 0.0,
        param2: float = 0.0,
        param3: float = 0.0,
        param4: float = 0.0,
        param5: float = 0.0,
        param6: float = 0.0,
        param7: float = 0.0,
    ):
        """PX4'e düşük seviyeli VehicleCommand fırlatır."""
        cmd = VehicleCommand()
        cmd.timestamp = self._get_timestamp_microseconds()
        cmd.command = command
        cmd.param1 = float(param1)
        cmd.param2 = float(param2)
        cmd.param3 = float(param3)
        cmd.param4 = float(param4)
        cmd.param5 = float(param5)
        cmd.param6 = float(param6)
        cmd.param7 = float(param7)
        cmd.target_system = 1
        cmd.target_component = 1
        cmd.source_system = 1
        cmd.source_component = 1
        cmd.from_external = True
        self.pub_vehicle_command.publish(cmd)

    def arm(self):
        """Motorları çalıştırır (ARM)."""
        self.node.get_logger().info("⚡ PX4: Motorlar ARM ediliyor...")
        self._komut_gonder(
            command=VehicleCommand.VEHICLE_CMD_COMPONENT_ARM_DISARM,
            param1=1.0,  # 1 = ARM
        )

    def disarm(self):
        """Motorları durdurur (DISARM)."""
        self.node.get_logger().info("🛑 PX4: Motorlar DISARM ediliyor...")
        self._komut_gonder(
            command=VehicleCommand.VEHICLE_CMD_COMPONENT_ARM_DISARM,
            param1=0.0,  # 0 = DISARM
        )

    def offboard_moduna_gec(self):
        """PX4 otopilotunu OFFBOARD kontrol moduna alır."""
        self.node.get_logger().info("🎮 PX4: OFFBOARD moduna geçiş emri veriliyor...")
        # VEHICLE_CMD_DO_SET_MODE: param1 = 1 (Özel mod), param2 = 6 (OFFBOARD)
        self._komut_gonder(
            command=VehicleCommand.VEHICLE_CMD_DO_SET_MODE,
            param1=1.0,
            param2=6.0,
        )

    def inis_yap(self):
        """Bulunulan noktada dikey iniş başlatır (LAND)."""
        self.node.get_logger().info("🛬 PX4: İniş (LAND) modu tetiklendi.")
        self._komut_gonder(command=VehicleCommand.VEHICLE_CMD_NAV_LAND)

    def eve_don(self):
        """Kalkış noktasına geri döner (Return-to-Launch / RTL)."""
        self.node.get_logger().info("🏠 PX4: Eve Dönüş (RTL) modu tetiklendi.")
        self._komut_gonder(command=VehicleCommand.VEHICLE_CMD_NAV_RETURN_TO_LAUNCH)

    def hiz_ayarla(self, hiz_m_s: float):
        """
        PX4 uçuş hızını m/s cinsinden ayarlar:
        1. Offboard konum modunda hız kontrolü için setpoint adım hızını (self.hiz_siniri) günceller.
        2. Auto/Mission modları için VEHICLE_CMD_DO_CHANGE_SPEED (178) komutunu gönderir.
        """
        self.hiz_siniri = float(hiz_m_s)
        self.node.get_logger().info(f"🚀 PX4: Uçuş hızı ayarlanıyor: {hiz_m_s:.2f} m/s ({hiz_m_s * 3.6:.1f} km/sa)")
        self._komut_gonder(
            command=VehicleCommand.VEHICLE_CMD_DO_CHANGE_SPEED,
            param1=1.0,
            param2=float(hiz_m_s),
        )

    # ==========================================================================
    # SETPOINT VE OFFBOARD YAYIN METODLARI
    # ==========================================================================

    def _setpoint_ilerlet(self, dt: float = 0.05):
        """Hız sınırı varsa setpoint'i nihai hedefe doğru hiz * dt adımlarla taşır."""
        if self.hiz_siniri <= 0.0:
            self.setpoint_x = self.hedef_x
            self.setpoint_y = self.hedef_y
            self.setpoint_z = self.hedef_z
            return

        dx = self.hedef_x - self.setpoint_x
        dy = self.hedef_y - self.setpoint_y
        dz = self.hedef_z - self.setpoint_z
        mesafe = math.sqrt(dx * dx + dy * dy + dz * dz)
        adim = self.hiz_siniri * dt

        if mesafe <= adim:
            self.setpoint_x = self.hedef_x
            self.setpoint_y = self.hedef_y
            self.setpoint_z = self.hedef_z
        else:
            k = adim / mesafe
            self.setpoint_x += dx * k
            self.setpoint_y += dy * k
            self.setpoint_z += dz * k

    def offboard_kontrol_modu_yayinla(self, position: bool = True, velocity: bool = False):
        """
        PX4 Failsafe kuralı: Bu mesaj saniyede en az 2Hz (tercihen 20-50Hz)
        yayınlanmalıdır. Pozisyon kontrolü yapmak istediğimizi beyan eder.
        """
        msg = OffboardControlMode()
        msg.timestamp = self._get_timestamp_microseconds()
        msg.position = position
        msg.velocity = velocity
        msg.acceleration = False
        msg.attitude = False
        msg.body_rate = False
        self.pub_offboard_mode.publish(msg)

    def hedef_yayinla(self, x: float, y: float, z: float, yaw: float = 0.0):
        """
        PX4'e gidilmesi istenen nihai hedef NED koordinatını ve baş açısını belirler.
        Ara setpoint mevcut konumdan başlayarak hiz * dt adımlarla bu hedefe yürütülür.
        DİKKAT: Z ekseni NED formatında negatiftir (Örn: 5m irtifa = z: -5.0).
        """
        self.hedef_x = float(x)
        self.hedef_y = float(y)
        self.hedef_z = float(z)
        self.hedef_yaw = float(yaw)

        # Ara setpoint'i mevcut drone konumundan başlat ve ilk adımı ilerlet
        self.setpoint_x = float(self.x)
        self.setpoint_y = float(self.y)
        self.setpoint_z = float(self.z)
        self._setpoint_ilerlet(dt=0.05)

        sp = TrajectorySetpoint()
        sp.timestamp = self._get_timestamp_microseconds()
        sp.position = [float(self.setpoint_x), float(self.setpoint_y), float(self.setpoint_z)]
        sp.yaw = float(self.hedef_yaw)
        self.pub_trajectory_setpoint.publish(sp)

    def setpoint_yayinla(self, dt: float = 0.05):
        """20 Hz periyodik Offboard kontrol modu ve hız sınırlı (hiz * dt) TrajectorySetpoint yayını."""
        self._setpoint_ilerlet(dt=dt)
        self.offboard_kontrol_modu_yayinla(position=True)
        sp = TrajectorySetpoint()
        sp.timestamp = self._get_timestamp_microseconds()
        sp.position = [float(self.setpoint_x), float(self.setpoint_y), float(self.setpoint_z)]
        sp.yaw = float(self.hedef_yaw)
        self.pub_trajectory_setpoint.publish(sp)

    # ==========================================================================
    # KOORDİNAT DÖNÜŞÜMLERİ (Dönüşüm Matematiği)
    # ==========================================================================

    @staticmethod
    def govde_to_ned(ileri: float, sag: float, yaw: float) -> Tuple[float, float]:
        """                                                                                                  
        Dronun kendi gövde eksenindeki (İleri / Sağ) mesafeyi,
        dronun baktığı pusula açısına (Yaw) göre dünya NED (Kuzey / Doğu)
        koordinat farkına dönüştürür.
        """
        # NED: X = Kuzey, Y = Doğu. Yaw = 0 Kuzey, saat yönü pozitif.
        delta_x = ileri * math.cos(yaw) - sag * math.sin(yaw)
        delta_y = ileri * math.sin(yaw) + sag * math.cos(yaw)
        return delta_x, delta_y

    def govde_yon_to_ned(self, mesafe: float, yon: str) -> Tuple[float, float]:
        """
        Kullanıcıdan gelen yön metnine ('ileri', 'geri', 'sag', 'sol') göre
        anlık yaw açısını kullanarak dünya NED koordinat farkını hesaplar.
        """
        yon_str = yon.lower().strip()
        # 1. Coğrafi / Pusula Yönleri (Dünya NED Ekseninde Sabit)
        if yon_str in ['kuzey', 'north']:
            return mesafe, 0.0
        elif yon_str in ['guney', 'güney', 'south']:
            return -mesafe, 0.0
        elif yon_str in ['dogu', 'doğu', 'east']:
            return 0.0, mesafe
        elif yon_str in ['bati', 'batı', 'west']:
            return 0.0, -mesafe

        # 2. Gövde Eksenli Yönler (Dronun Baktığı Açıya Göre Bağıl)
        ileri = 0.0
        sag = 0.0
        if yon_str in ['ileri', 'forward']:
            ileri = mesafe
        elif yon_str in ['geri', 'backward', 'back']:
            ileri = -mesafe
        elif yon_str in ['sag', 'sağ', 'right']:
            sag = mesafe
        elif yon_str in ['sol', 'left']:
            sag = -mesafe
        return self.govde_to_ned(ileri, sag, self.yaw)

    @staticmethod
    def enlem_boylam_to_ned(
        lat: float, lon: float, ref_lat: float, ref_lon: float
    ) -> Tuple[float, float]:
        """
        Hedef GPS koordinatını, (ref_lat, ref_lon) noktasına göre yerel NED (Kuzey / Doğu
        metre) koordinatına çevirir. Hesap safety.py'dedir (PX4 map_projection ile aynı).
        """
        return _enlem_boylam_to_ned(lat, lon, ref_lat, ref_lon)

    def enlem_boylam_fark_to_ned(self, lat: float, lon: float) -> Optional[Tuple[float, float]]:
        """
        GPS koordinatını PX4 yerel çerçevesinde MUTLAK NED (x, y)'ye çevirir.

        DÜZELTME: Eskiden referans olarak drone'un ŞU ANKİ GPS konumu kullanılıyordu;
        çıkan sonuç "drone'a göre fark" iken executor onu "orijine göre mutlak hedef"
        gibi kullanıyordu (drone orijinde değilse yanlış yere gider). GPS yoksa
        referans hedefin kendisi oluyor ve drone (0, 0)'a gidiyordu. Artık referans
        PX4'ün NED orijinidir (VehicleLocalPosition.ref_lat/ref_lon); yoksa None.
        """
        ref = self.ref_latlon
        if ref is None:
            return None
        return self.enlem_boylam_to_ned(lat, lon, *ref)

