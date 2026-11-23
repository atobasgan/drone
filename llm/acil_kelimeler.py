#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
acil_kelimeler.py: ACİL DURDURMA KELİMELERİNİN TEK KAYNAĞI
==========================================================
Bu liste projede YALNIZCA burada tanımlanır. Diğer modüller buradan import eder:
  - 03_fast_path.py        -> acil_mi()   : parser LLM'i beklemeden 'dur' üretir
  - 04_komut_cozucu.py     -> (03 üzerinden)
  - 05_parser_node.py      -> (03 üzerinden) acil komut kilidi/kuyruğu atlar
  - 08_stt_sozluk_ve_filtre.py -> DURDURMA : STT filtreleri bu kelimeleri ASLA atmaz

Neden tek yer? Önceden STT filtresi {'vazgeç', 'fren'} kelimelerini durdurma sayıyor,
parser ise saymıyordu: STT "Fren yap." metnini korumaya alıyor, parser ise onu
acil yol yerine LLM'e gönderiyordu. İki liste ayrı tutulursa yine ayrışır.

Kural: Yanlışlıkla durmak her zaman güvenlidir; şüphede kelimeyi listeye ekle.
Eşleşme KELİME bazındadır: "durum nedir" cümlesindeki "durum" tetiklemez.
"""

import re

ACIL_KELIMELER = frozenset({
    'dur', 'durun', 'dursun', 'dursana',
    'durdur', 'durdurun',
    'stop',
    'acil',
    'iptal',
    'vazgeç', 'vazgec',
    'fren',
})

_NOKTALAMA = re.compile(r"[^\w\s]")


def tr_kucuk(metin: str) -> str:
    """Türkçe küçük harf: Python'da 'İ'.lower() 'i' + birleşik nokta verir, 'I' -> 'i' olur."""
    return metin.replace('İ', 'i').replace('I', 'ı').lower()


def kelimeler(metin: str) -> list:
    """Küçük harfe çevrilmiş, noktalaması atılmış kelime listesi."""
    return _NOKTALAMA.sub(' ', tr_kucuk(metin or '')).split()


def acil_mi(metin: str) -> bool:
    """Metinde acil durdurma kelimesi varsa True. Ham ya da normalize metinle çalışır."""
    return not ACIL_KELIMELER.isdisjoint(kelimeler(metin))


if __name__ == '__main__':
    ornekler = {
        'DUR!': True, 'Durun lütfen': True, 'fren yap': True, 'Vazgeç.': True,
        'İPTAL': True, 'acil dur': True, 'durum nedir': False, 'kuzeye 50 m git': False,
    }
    hata = 0
    for cumle, beklenen in ornekler.items():
        sonuc = acil_mi(cumle)
        if sonuc != beklenen:
            hata += 1
            print(f'❌ {cumle!r}: {sonuc} (beklenen {beklenen})')
    print(f'{len(ornekler) - hata}/{len(ornekler)} geçti')
