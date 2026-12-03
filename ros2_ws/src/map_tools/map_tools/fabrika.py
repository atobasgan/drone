"""Parametredeki ada gore saglayici olusturur: 'yerel' (cevrimdisi liste) | 'osm' (ucretsiz) |
'google' (API anahtari). Virgulle zincir: 'yerel,osm' = once liste, bulunamazsa OSM.
onbellek_s > 0 ise saglayici OnbellekliSaglayici ile sarilir (0: onbellek yok)."""
from .onbellek import OnbellekliSaglayici


def _tek(ad, zaman_asimi):
    if ad == 'yerel':
        from .yerel import YerelSaglayici
        return YerelSaglayici()
    if ad == 'osm':
        from .osm import OSMSaglayici
        return OSMSaglayici(zaman_asimi=zaman_asimi)
    if ad == 'google':
        from .google_places import GooglePlacesSaglayici
        return GooglePlacesSaglayici(zaman_asimi=zaman_asimi)
    raise ValueError(f'bilinmeyen harita sağlayıcısı: {ad} (yerel | osm | google)')


def saglayici_olustur(ad, zaman_asimi=8.0, onbellek_s=600.0):
    parcalar = [_tek(p.strip(), zaman_asimi) for p in ad.split(',') if p.strip()]
    if not parcalar:
        raise ValueError('harita sağlayıcısı boş (yerel | osm | google)')
    if len(parcalar) == 1:
        saglayici = parcalar[0]
    else:
        from .yerel import ZincirSaglayici
        saglayici = ZincirSaglayici(parcalar)
    return OnbellekliSaglayici(saglayici, onbellek_s) if onbellek_s > 0 else saglayici
