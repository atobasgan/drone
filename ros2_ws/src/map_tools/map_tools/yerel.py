"""Cevrimdisi saglayici: mission_executor/config/yerler.json (internet gerekmez).

DIKKAT: dosyadaki "TEST" kayitlari uydurmadir, yalnizca simulasyon icindir.
"""
import os

from mission_executor.geo import haversine_m
from mission_executor.yer_rehberi import VARSAYILAN_DOSYA, yerleri_yukle

from .saglayici import YerSaglayici
from .yer import HaritaHatasi, Yer


def varsayilan_dosya():
    """Kurulu paketteki config/yerler.json; yoksa kaynak agactaki."""
    try:
        from ament_index_python.packages import get_package_share_directory
        yol = os.path.join(get_package_share_directory('mission_executor'), 'config', 'yerler.json')
        if os.path.isfile(yol):
            return yol
    except (ImportError, LookupError):
        pass
    return VARSAYILAN_DOSYA


def _sade(metin):
    return ' '.join(metin.replace('İ', 'i').replace('I', 'ı').lower().split())


class YerelSaglayici(YerSaglayici):
    ad = 'yerel'

    def __init__(self, dosya=None):
        self.yerler = yerleri_yukle(dosya or varsayilan_dosya())

    def _en_yakin(self, adaylar, enlem, boylam, yaricap_m):
        sonuc = [Yer(y.ad, y.enlem, y.boylam, haversine_m(enlem, boylam, y.enlem, y.boylam), self.ad)
                 for y in adaylar]
        sonuc = [y for y in sonuc if y.mesafe_m <= yaricap_m]
        return min(sonuc, key=lambda y: y.mesafe_m) if sonuc else None

    def en_yakin(self, tur, enlem, boylam, yaricap_m):
        return self._en_yakin([y for y in self.yerler if y.tur == tur], enlem, boylam, yaricap_m)

    def ara(self, ad, enlem, boylam, yaricap_m):
        aranan = _sade(ad)
        adaylar = [y for y in self.yerler if aranan in (_sade(y.ad), *y.takma_adlar)]
        return self._en_yakin(adaylar, enlem, boylam, yaricap_m)


class ZincirSaglayici(YerSaglayici):
    """Saglayicilari sirayla dener; ilk bulunan sonuc doner."""

    def __init__(self, saglayicilar):
        self.saglayicilar = saglayicilar
        self.ad = ','.join(s.ad for s in saglayicilar)

    def _dene(self, yontem, *arg):
        hata = None
        for s in self.saglayicilar:
            try:
                yer = getattr(s, yontem)(*arg)
            except HaritaHatasi as e:
                hata = e
                continue
            if yer is not None:
                return yer
        if hata:
            raise hata
        return None

    def en_yakin(self, *arg):
        return self._dene('en_yakin', *arg)

    def ara(self, *arg):
        return self._dene('ara', *arg)
