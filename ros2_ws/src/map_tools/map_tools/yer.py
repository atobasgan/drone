#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
yer.py: Harita katmanının ortak tipleri ve yardımcıları (ROS'tan bağımsız).

  Yer           : bulunan yer (ad, enlem, boylam, arama noktasına mesafe, kaynak)
  HaritaHatasi  : sağlayıcıya ulaşılamadı / cevap bozuk -> komut REDDEDİLİR, drone kıpırdamaz
  YerSaglayici  : tüm sağlayıcıların arayüzü (en_yakin: türle, ara: adla)
"""

import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Iterable, Optional, Tuple

DUNYA_YARICAPI_M = 6371000.0


class HaritaHatasi(RuntimeError):
    """Harita servisine ulaşılamadı, zaman aşımı ya da geçersiz cevap."""


@dataclass(frozen=True)
class Yer:
    ad: str
    enlem: float
    boylam: float
    mesafe_m: float     # arama noktasına yatay uzaklık
    kaynak: str         # 'yerel' | 'osm' | 'google'


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * DUNYA_YARICAPI_M * math.asin(min(1.0, math.sqrt(a)))


def en_yakini_sec(adaylar: Iterable[Tuple[str, float, float]], enlem: float, boylam: float,
                  kaynak: str) -> Optional[Yer]:
    """(ad, enlem, boylam) adaylarından arama noktasına en yakınını Yer olarak döner; yoksa None."""
    en_iyi = None
    for ad, lat, lon in adaylar:
        d = haversine_m(enlem, boylam, lat, lon)
        if en_iyi is None or d < en_iyi.mesafe_m:
            en_iyi = Yer(ad, float(lat), float(lon), d, kaynak)
    return en_iyi


class YerSaglayici:
    """Sağlayıcı arayüzü. Bulunamazsa None, servis hatasında HaritaHatasi."""
    ad = 'temel'

    def en_yakin(self, tur: str, enlem: float, boylam: float, yaricap_m: float) -> Optional[Yer]:
        raise NotImplementedError

    def ara(self, ad: str, enlem: float, boylam: float, yaricap_m: float) -> Optional[Yer]:
        raise NotImplementedError


def json_iste(url: str, zaman_asimi: float, *, params: Optional[dict] = None,
              veri: Optional[bytes] = None, basliklar: Optional[dict] = None):
    """
    HTTP GET (veri yoksa) ya da POST isteği atıp JSON döner. Standart kütüphane (urllib):
    ek paket gerekmez. Her türlü ağ/biçim hatası HaritaHatasi'na çevrilir.
    """
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    istek = urllib.request.Request(url, data=veri, headers=basliklar or {},
                                   method='POST' if veri is not None else 'GET')
    try:
        with urllib.request.urlopen(istek, timeout=zaman_asimi) as cevap:
            return json.loads(cevap.read().decode('utf-8'))
    except TimeoutError as e:
        raise HaritaHatasi(f"harita servisi {zaman_asimi:g} sn içinde cevap vermedi") from e
    except urllib.error.HTTPError as e:
        raise HaritaHatasi(f"harita servisi hata döndü (HTTP {e.code})") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HaritaHatasi(f"harita servisine ulaşılamadı ({type(e).__name__})") from e


class HizSinirlayici:
    """Ardışık istekler arasında en az 'aralik_s' bekler (Nominatim kullanım kuralı: 1 istek/sn)."""

    def __init__(self, aralik_s: float, saat=time.monotonic, uyu=time.sleep):
        self.aralik_s, self._saat, self._uyu = aralik_s, saat, uyu
        self._son = None

    def bekle(self):
        if self._son is not None:
            kalan = self.aralik_s - (self._saat() - self._son)
            if kalan > 0:
                self._uyu(kalan)
        self._son = self._saat()
