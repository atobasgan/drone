from map_tools.fabrika import saglayici_olustur

MERKEZ = (39.9120, 32.8080)


def test_yerel_listeden_ad_ve_tur():
    s = saglayici_olustur('yerel', onbellek_s=0)
    assert s.ara('armada', *MERKEZ, 3000.0).ad == 'Armada AVM'
    assert s.en_yakin('hastane', *MERKEZ, 3000.0).kaynak == 'yerel'
    assert s.ara('olmayan yer', *MERKEZ, 3000.0) is None
