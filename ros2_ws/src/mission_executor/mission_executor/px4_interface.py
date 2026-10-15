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
"""

import math
from typing import Tuple, Optional
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy, HistoryPolicy

from px4_msgs.msg import (
    OffboardControlMode,
    TrajectorySetpoint,
    VehicleCommand,
    VehicleLocalPosition,
    VehicleGlobalPosition,
    VehicleStatus,
)


class PX4Interface:
    """PX4 Autopilot ile konuşan yardımcı sürücü sınıfı."""

    def __init__(self, node: Node):
        self.node = node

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
        self.sub_global_pos = self.node.create_subscription(
            VehicleGlobalPosition,
            "/fmu/out/vehicle_global_position",
            self._cb_global_position,
            self.qos_sub,
        )
        self.sub_status = self.node.create_subscription(
            VehicleStatus,
            "/fmu/out/vehicle_status",
            self._cb_vehicle_status,
            self.qos_sub,
        )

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

        # Aktif Hedef Değişkenleri
        self.hedef_x: float = 0.0
        self.hedef_y: float = 0.0
        self.hedef_z: float = 0.0
        self.hedef_yaw: float = 0.0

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

    # ==========================================================================
    # SUBSCRIBER CALLBACK'LERİ
    # ==========================================================================

    def _cb_local_position(self, msg: VehicleLocalPosition):
        """PX4 yerel konum bilgisini günceller."""
        self.x = msg.x
        self.y = msg.y
        self.z = msg.z
        self.yaw = msg.heading
        self.vx = msg.vx
        self.vy = msg.vy
        self.vz = msg.vz
        self.veri_aliyor_mu = True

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
        PX4 uçuş hızını m/s cinsinden ayarlar (VEHICLE_CMD_DO_CHANGE_SPEED).
        param1 = 1.0 (Yer Hızı / Groundspeed)
        param2 = hedef hız (m/s)
        """
        self.node.get_logger().info(f"🚀 PX4: Uçuş hızı ayarlanıyor: {hiz_m_s:.2f} m/s ({hiz_m_s * 3.6:.1f} km/sa)")
        self._komut_gonder(
            command=VehicleCommand.VEHICLE_CMD_DO_CHANGE_SPEED,
            param1=1.0,
            param2=float(hiz_m_s),
        )

    # ==========================================================================
    # SETPOINT VE OFFBOARD YAYIN METODLARI
    # ==========================================================================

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
        PX4'e gidilmesi istenen hedef NED koordinatını ve baş açısını basar.
        DİKKAT: Z ekseni NED formatında negatiftir (Örn: 5m irtifa = z: -5.0).
        """
        self.hedef_x = float(x)
        self.hedef_y = float(y)
        self.hedef_z = float(z)
        self.hedef_yaw = float(yaw)

        sp = TrajectorySetpoint()
        sp.timestamp = self._get_timestamp_microseconds()
        sp.position = [float(x), float(y), float(z)]
        sp.yaw = float(yaw)
        self.pub_trajectory_setpoint.publish(sp)

    def setpoint_yayinla(self):
        """20 Hz periyodik Offboard kontrol modu ve son hedef TrajectorySetpoint yayını."""
        self.offboard_kontrol_modu_yayinla(position=True)
        sp = TrajectorySetpoint()
        sp.timestamp = self._get_timestamp_microseconds()
        sp.position = [float(self.hedef_x), float(self.hedef_y), float(self.hedef_z)]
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
        Hedef GPS koordinatı ile referans kalkış noktası arasındaki mesafeyi
        yerel NED (Kuzey / Doğu metre) formatına çevirir (Equirectangular).
        """
        R = 6378137.0  # WGS84 Dünya yarıçapı (metre)
        lat_rad = math.radians(lat)
        lon_rad = math.radians(lon)
        ref_lat_rad = math.radians(ref_lat)
        ref_lon_rad = math.radians(ref_lon)

        delta_x = (lat_rad - ref_lat_rad) * R
        delta_y = (lon_rad - ref_lon_rad) * R * math.cos(ref_lat_rad)
        return delta_x, delta_y

    def enlem_boylam_fark_to_ned(self, lat: float, lon: float) -> Tuple[float, float]:
        """GPS koordinat farkını referans noktasına göre NED metre farkına çevirir."""
        ref_lat = self.lat if abs(self.lat) > 0.0001 else lat
        ref_lon = self.lon if abs(self.lon) > 0.0001 else lon
        return self.enlem_boylam_to_ned(lat, lon, ref_lat, ref_lon)

