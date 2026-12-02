#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
places_node.py: /map/find_nearest servisi (drone_interfaces/srv/FindNearest).
Elle sorgu / test / başka düğümler için: verilen noktaya göre türle (en yakın) ya da adla arar.

  ros2 service call /map/find_nearest drone_interfaces/srv/FindNearest \
      "{tur: 'hastane', enlem: 39.9120, boylam: 32.8080, yaricap_m: 0}"
"""

import rclpy
from rclpy.executors import ExternalShutdownException
from rclpy.node import Node

from drone_interfaces.srv import FindNearest

from map_tools.fabrika import saglayici_olustur
from map_tools.yer import HaritaHatasi


def sorgula(saglayici, tur: str, ad: str, enlem: float, boylam: float, yaricap_m: float):
    """(Yer | None, hata_metni) döner."""
    try:
        if tur:
            yer = saglayici.en_yakin(tur, enlem, boylam, yaricap_m)
        elif ad:
            yer = saglayici.ara(ad, enlem, boylam, yaricap_m)
        else:
            return None, 'tur ya da ad verilmeli'
    except (HaritaHatasi, KeyError) as e:
        return None, str(e).strip("'")
    if yer is None:
        return None, f'{yaricap_m:g} m içinde bulunamadı'
    return yer, ''


class PlacesNode(Node):

    def __init__(self):
        super().__init__('places_node')
        p = self.declare_parameter
        self.saglayici = saglayici_olustur(
            str(p('saglayici', 'osm').value), float(p('zaman_asimi_s', 8.0).value),
            float(p('onbellek_s', 600.0).value), str(p('yer_dosyasi', '').value) or None)
        self.yaricap = float(p('arama_yaricapi_m', 3000.0).value)
        self.create_service(FindNearest, '/map/find_nearest', self._cb)
        self.get_logger().info(f"/map/find_nearest hazır (sağlayıcı='{self.saglayici.ad}')")

    def _cb(self, istek, cevap):
        yer, hata = sorgula(self.saglayici, istek.tur.strip().lower(), istek.ad.strip(),
                            istek.enlem, istek.boylam, float(istek.yaricap_m) or self.yaricap)
        cevap.bulundu, cevap.hata = yer is not None, hata
        if yer is not None:
            cevap.yer_adi, cevap.enlem, cevap.boylam = yer.ad, yer.enlem, yer.boylam
            cevap.mesafe_m, cevap.kaynak = float(yer.mesafe_m), yer.kaynak
        return cevap


def main(args=None):
    rclpy.init(args=args)
    node = PlacesNode()
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    except Exception:
        if rclpy.ok():   # Ctrl+C sonrası bağlam kapanınca gelen hata normaldir
            raise
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
