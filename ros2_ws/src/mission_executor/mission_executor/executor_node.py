"""Gorev yurutucu: /drone/command dinler, drone'u PX4 offboard ile ucurur.

Tasarim (MIMARI.txt 3.9, KAVRAMLAR 5.2):
  - 20-50 Hz zamanlayici her tikte OffboardControlMode + mevcut hedefi yayinlar.
    Bu dongu HIC durmaz; yeni komut yalnizca hedef degiskenini gunceller.
  - Komutlar kuyrukta tutulur; biri bitince siradakine gecilir.
  - Her komut ve her liste once safety.Guvenlik'ten gecer.
  - Her komutun t3/t4/t5 damgalari /latency/olcum'a yayinlanir (Gorev 3.5).
"""
from collections import deque
import math

from drone_interfaces.msg import CommandList, Feedback, LatencySample
import rclpy
from rclpy.node import Node
from rclpy.time import Time
from std_msgs.msg import Empty

from . import mesajlar
from .gecikme import GecikmeIzleyici
from .geo import aci_sar
from .planlayici import Poz
from .px4_interface import PX4Arayuz
from .safety import AracDurumu, Guvenlik, Limitler, Reddedildi

BEKLEMEDE = 'BEKLEMEDE'
KALKIYOR = 'KALKIYOR'
HAVADA = 'HAVADA'
YURUTUYOR = 'YURUTUYOR'
INIYOR = 'INIYOR'

# in / eve_don sirasinda PX4'un olmasi beklenen navigasyon durumlari (VehicleStatus.nav_state)
BEKLENEN_MODLAR = {'in': {12, 18, 20}, 'eve_don': {5, 18, 20}}   # DESCEND, RTL, LAND, PRECLAND
MOD_ARALIGI_S = 1.0
OFFBOARD_TOLERANSI_S = 2.0

MSG_ALANLARI = ('komut', 'metre', 'derece', 'yon', 'enlem', 'boylam', 'tur', 'saniye', 'mps')


def msg_to_komut(adim):
    return {alan: getattr(adim, alan) for alan in MSG_ALANLARI}


class ExecutorNode(Node):

    def __init__(self):
        super().__init__('mission_executor')

        p = self.declare_parameter
        self.frekans = p('frekans_hz', 20.0).value
        self.varis_esigi = p('varis_esigi_m', 0.5).value
        self.varis_hiz_esigi = p('varis_hiz_esigi_mps', 0.3).value
        self.yaw_esigi = math.radians(p('yaw_esigi_derece', 5.0).value)
        self.isinma_tik = int(p('offboard_isinma_tik', 20).value)
        self.hiz_siniri = float(p('hiz_mps', 0.0).value)   # 0 = PX4 limitleri
        on_ek = p('px4_on_ek', '/fmu').value
        self.gecikme = GecikmeIzleyici(
            esik_mps=float(p('olcum_hiz_esigi_mps', 0.2).value),
            zaman_asimi_s=float(p('olcum_zaman_asimi_s', 5.0).value),
        )

        varsayilan = Limitler()
        limitler = Limitler(**{
            alan: float(p(alan, getattr(varsayilan, alan)).value)
            for alan in Limitler.__dataclass_fields__
        })
        self.guvenlik = Guvenlik(limitler)
        self.get_logger().info(f'Güvenlik limitleri: {limitler}')

        self.mod_max_deneme = int(p('mod_max_deneme', 5).value)
        self.px4 = PX4Arayuz(self, on_ek, float(p('telemetri_zaman_asimi_s', 0.5).value))
        self.create_subscription(CommandList, '/drone/command', self._komut_cb, 10)
        self.create_subscription(Empty, '/drone/emergency_stop', self._acil_cb, 10)
        self.feedback_pub = self.create_publisher(Feedback, '/drone/feedback', 10)
        self.gecikme_pub = self.create_publisher(LatencySample, '/latency/olcum', 10)

        self.durum = BEKLEMEDE
        self.kuyruk = deque()
        self.aktif = None            # (komut sozlugu, Hedef)
        self.final = None            # aktif komutun hedef pozu
        self.setpoint = None         # yayinlanan (hiz sinirli) setpoint pozu
        self.isinma = 0
        self.bekle_bitis = None
        self._son_istek = 0          # offboard/arm isteklerini seyreltmek icin
        self._telemetri_kayip = False
        self._mod_deneme = 0         # in / eve_don kac kez gonderildi
        self._mod_onaylandi = False  # PX4 beklenen moda gecti mi
        self._offboard_disi = None   # gorev sirasinda offboard disinda kalinan ilk an

        self.dt = 1.0 / self.frekans
        self.create_timer(self.dt, self._tik)
        self.get_logger().info(f'Yürütücü hazır ({self.frekans:g} Hz)')

    # ------------------------------------------------------------------ yardimci
    def _geri_bildir(self, durum, mesaj):
        self.feedback_pub.publish(Feedback(durum=durum, mesaj=mesaj))
        log = self.get_logger().warn if durum in ('reddedildi', 'hata') else self.get_logger().info
        log(f'[{durum}] {mesaj}')

    def _havada(self):
        return self.px4.havada or self.durum == KALKIYOR

    def _baz_poz(self):
        """Yeni komutun goreli hesaplanacagi poz: havada asili kalirken son hedef."""
        if self.final is not None and self.durum in (HAVADA, YURUTUYOR) and self.px4.offboardda:
            return self.final
        return self.px4.poz()

    def _arac_durumu(self, poz=None):
        return AracDurumu(
            poz=poz or self._baz_poz(),
            havada=self._havada(),
            batarya=self.px4.batarya_orani,
            ref_latlon=self.px4.ref_latlon,
        )

    def _yerinde_kal(self):
        """Hedefi mevcut konuma esitle (anlik fren) ve offboard'da tut."""
        poz = self.px4.poz()
        self.final = poz
        self.setpoint = poz
        if self.px4.armli and not self.px4.offboardda:
            self.px4.offboard_moduna_gec()

    def _iptal(self, sebep=None):
        self.kuyruk.clear()
        self.aktif = None
        self.bekle_bitis = None
        if self.px4.havada:
            self._yerinde_kal()
            self.durum = HAVADA
        elif self.durum != BEKLEMEDE:
            # Kalkis henuz yerden kesilmeden iptal edildi.
            self.setpoint = self.final = self.px4.poz()
            self.durum = BEKLEMEDE
        if sebep:
            self._geri_bildir('bilgi', sebep)

    # ------------------------------------------------------------------ callback
    def _komut_cb(self, msg):
        komutlar = [msg_to_komut(a) for a in msg.adimlar]
        if not komutlar:
            return
        t3 = self.get_clock().now().nanoseconds
        hiz = self.px4.hiz_vektoru() if self.px4.hazir else (0.0, 0.0, 0.0)
        self._olcum_yayinla(self.gecikme.baslat(msg, t3, hiz))
        # "dur" her seyin onune gecer: PX4 verisi yokken / bayatken BILE islenir.
        if any(k['komut'] == 'dur' for k in komutlar):
            self._dur(mesajlar.baslarken({'komut': 'dur'}))
            return

        if not self.px4.hazir:
            self._geri_bildir('reddedildi', 'PX4 konum verisi yok ya da bayat')
            self._olcum_yayinla(self.gecikme.kapat('reddedildi'))
            return

        # Kalkis sirasinda gelen komut kalkisi iptal etmez, arkasina eklenir.
        ekle = msg.kuyruga_ekle or self.durum == KALKIYOR

        if ekle and (self.aktif or self.kuyruk):
            durum = self._arac_durumu()
            if self.aktif:
                durum = Guvenlik.sonraki_durum(durum, self.aktif[1])
            kontrol_listesi = list(self.kuyruk) + komutlar
            atla = len(self.kuyruk)
        else:
            durum = self._arac_durumu(self.px4.poz() if self.aktif else None)
            kontrol_listesi = komutlar
            atla = 0

        try:
            self.guvenlik.liste_kontrol_et(kontrol_listesi, durum)
        except Reddedildi as e:
            self._geri_bildir('reddedildi', str(e))
            self._olcum_yayinla(self.gecikme.kapat('reddedildi'))
            return

        if ekle and (self.aktif or self.kuyruk):
            # Hedef simdi degismeyecek; t4/t5 bu komut icin anlamsiz.
            self._olcum_yayinla(self.gecikme.kapat('kuyrukta'))
        if not ekle:
            self._iptal()
        self.kuyruk.extend(kontrol_listesi[atla:])
        self._geri_bildir('kabul', f'{len(komutlar)} adım kabul edildi ({msg.kaynak or "?"})')
        if self.aktif is None:
            self._siradaki()

    def _acil_cb(self, _msg):
        self._dur('ACİL DUR: kuyruk boşaltıldı, yerinde asılı kalıyorum')

    def _dur(self, mesaj):
        if self.px4.hazir:
            self._iptal()
        else:
            # Konum bilinmiyor: hedefi bayat konuma cekme, yalnizca gorevi birak.
            self._gorevi_birak()
            mesaj = 'görev kuyruğu temizlendi (PX4 verisi yok: son hedefte kalınıyor)'
        self._geri_bildir('acil_dur', mesaj)

    def _gorevi_birak(self):
        self.kuyruk.clear()
        self.aktif = None
        self.bekle_bitis = None
        self._offboard_disi = None

    def _olcum_yayinla(self, o):
        if o is None:
            return
        m = o.msg

        def zaman(ns):
            return Time(nanoseconds=ns).to_msg()

        self.gecikme_pub.publish(LatencySample(
            metin=m.metin, kaynak=m.kaynak, ses_kaynagi=m.ses_kaynagi, sonuc=o.sonuc,
            t0_konusma_bitti=m.t_konusma_bitti, t1_stt_bitti=m.t_stt_bitti,
            t_metin_geldi=m.t_metin_geldi, t2_komut_hazir=m.t_komut_hazir,
            t3_yurutucu_aldi=zaman(o.t3), t4_ilk_setpoint=zaman(o.t4),
            t5_hiz_degisti=zaman(o.t5),
        ))

    # ------------------------------------------------------------------ yurutme
    def _siradaki(self):
        while self.kuyruk:
            komut = self.kuyruk.popleft()
            if self._baslat(komut):
                return
        self.aktif = None

    def _baslat(self, komut):
        """Komutu baslatir. Hemen biten komutlarda False dondurur (siradakine gecilir)."""
        try:
            hedef = self.guvenlik.kontrol_et(komut, self._arac_durumu())
        except Reddedildi as e:
            self._geri_bildir('reddedildi', str(e))
            self.kuyruk.clear()
            return False

        ad = komut['komut']
        self._geri_bildir('yurutuyor', mesajlar.baslarken(komut))

        if hedef.tip == 'hiz':
            self.hiz_siniri = hedef.mps
            self._geri_bildir('tamamlandi', f'{ad} tamamlandı')
            return False
        if hedef.tip == 'dur':
            self._yerinde_kal()
            return False

        self.aktif = (komut, hedef)
        if hedef.tip == 'konum':
            if ad == 'kalk':
                self.setpoint = self.px4.poz()
                self.isinma = 0
                self.durum = KALKIYOR
            else:
                if not self.px4.offboardda:
                    self._yerinde_kal()
                self.durum = YURUTUYOR
            self.final = hedef.poz
        elif hedef.tip == 'bekle':
            self.bekle_bitis = self.get_clock().now().nanoseconds / 1e9 + hedef.saniye
            self.durum = YURUTUYOR
        elif hedef.tip in ('in', 'eve_don'):
            self.durum = INIYOR
            self._mod_deneme = 0
            self._mod_onaylandi = False
            self._mod_gonder()
        return True

    def _mod_gonder(self):
        _, hedef = self.aktif
        if hedef.tip == 'in':
            self.px4.in_()
        else:
            self.px4.eve_don()
        self._mod_deneme += 1
        self._son_istek = self.get_clock().now().nanoseconds / 1e9

    def _mod_denetle(self, simdi):
        """in / eve_don: PX4 moda gecene kadar yeniden gonder; disaridan kesilirse birak."""
        _, hedef = self.aktif
        if self.px4.nav_durumu in BEKLENEN_MODLAR[hedef.tip]:
            self._mod_onaylandi = True
        elif self._mod_onaylandi:
            self._gorevi_birak()
            self.durum = HAVADA
            self._geri_bildir('hata', 'iniş / eve dönüş dışarıdan kesildi; komut bekliyorum')
        elif simdi - self._son_istek >= MOD_ARALIGI_S:
            if self._mod_deneme < self.mod_max_deneme:
                self._mod_gonder()
            else:
                self._iptal()
                self._geri_bildir('hata', 'PX4 iniş / eve dönüş komutunu kabul etmedi')

    def _offboard_denetle(self, simdi):
        """Gorev sirasinda pilot / failsafe baska moda aldiysa zorla geri ALMA; gorevi birak."""
        if not self.px4.havada or self.px4.offboardda:
            self._offboard_disi = None
            return False
        if self._offboard_disi is None:
            self._offboard_disi = simdi
        if simdi - self._offboard_disi <= OFFBOARD_TOLERANSI_S:
            return False
        self._gorevi_birak()
        self.durum = HAVADA
        self._geri_bildir('hata', 'PX4 başka moda geçti (pilot / failsafe); görev iptal edildi')
        return True

    def _telemetri_koptu(self):
        if self.setpoint is None:
            return
        # Akisi kesme: kisa kopmada PX4 offboard'dan dusmesin.
        self.px4.kontrol_modu_yayinla(konum=True)
        sp = self.setpoint
        self.px4.hedef_yayinla(sp.x, sp.y, sp.z, sp.yaw)
        if not self._telemetri_kayip:
            self._telemetri_kayip = True
            if self.aktif or self.kuyruk:
                self._gorevi_birak()
                self._geri_bildir('hata', 'PX4 verisi kesildi; görev iptal edildi')

    def _bitir(self):
        komut, _ = self.aktif
        self._geri_bildir('tamamlandi', f'{komut["komut"]} tamamlandı')
        self.aktif = None
        self.bekle_bitis = None
        if self.durum != BEKLEMEDE:
            self.durum = HAVADA
        self._siradaki()

    def _setpoint_ilerlet(self):
        """Hiz siniri varsa setpoint'i final'e dogru hiz*dt adimlarla tasir."""
        if self.final is None:
            return
        if self.setpoint is None or self.hiz_siniri <= 0:
            self.setpoint = self.final
            return
        s, f = self.setpoint, self.final
        d = (f.x - s.x, f.y - s.y, f.z - s.z)
        mesafe = math.sqrt(sum(v * v for v in d))
        adim = self.hiz_siniri * self.dt
        if mesafe <= adim:
            self.setpoint = f
        else:
            k = adim / mesafe
            self.setpoint = Poz(s.x + d[0] * k, s.y + d[1] * k, s.z + d[2] * k, f.yaw)

    def _vardi_mi(self):
        p, f = self.px4.poz(), self.final
        mesafe = math.dist((p.x, p.y, p.z), (f.x, f.y, f.z))
        yaw_hatasi = abs(aci_sar(p.yaw - f.yaw))
        return mesafe < self.varis_esigi and self.px4.hiz() < self.varis_hiz_esigi \
            and yaw_hatasi < self.yaw_esigi

    def _tik(self):
        if not self.px4.hazir:
            self._telemetri_koptu()
            return
        if self._telemetri_kayip:
            self._telemetri_kayip = False
            self.setpoint = self.final = self.px4.poz()
            self.durum = HAVADA if self.px4.havada else BEKLEMEDE
            self._geri_bildir('bilgi', 'PX4 verisi geri geldi')
        if self.setpoint is None:
            self.setpoint = self.final = self.px4.poz()

        # 1) Akis: her tikte kontrol modu + setpoint (offboard'dan dusmemek icin)
        self._setpoint_ilerlet()
        sp = self.setpoint
        self.px4.kontrol_modu_yayinla(konum=True)
        self.px4.hedef_yayinla(sp.x, sp.y, sp.z, sp.yaw)
        simdi_ns = self.get_clock().now().nanoseconds
        self._olcum_yayinla(self.gecikme.tik(simdi_ns, self.px4.hiz_vektoru()))

        # 2) Durum makinesi
        simdi = simdi_ns / 1e9

        if self.durum == KALKIYOR:
            self.isinma += 1
            if self.isinma >= self.isinma_tik and simdi - self._son_istek > 1.0:
                if not self.px4.offboardda:
                    self.px4.offboard_moduna_gec()
                if not self.px4.armli:
                    self.px4.arm()
                self._son_istek = simdi
            if self.px4.armli and self.px4.offboardda and self._vardi_mi():
                self.durum = HAVADA
                self._bitir()

        elif self.durum == YURUTUYOR and self.aktif:
            if self._offboard_denetle(simdi):
                return
            _, hedef = self.aktif
            if hedef.tip == 'bekle':
                if simdi >= self.bekle_bitis:
                    self._bitir()
            elif self._vardi_mi():
                self._bitir()

        elif self.durum == INIYOR:
            if self.px4.yerde or not self.px4.armli:
                self.durum = BEKLEMEDE
                self.setpoint = self.final = self.px4.poz()
                if self.aktif:
                    self._bitir()
            elif self.aktif:
                self._mod_denetle(simdi)

        elif self.durum == HAVADA and not self.px4.armli:
            # Ornegin QGC'den elle inildi ya da failsafe.
            self.durum = BEKLEMEDE
            self._iptal('drone artık arm değil; kuyruk temizlendi')


def main(args=None):
    rclpy.init(args=args)
    node = ExecutorNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
