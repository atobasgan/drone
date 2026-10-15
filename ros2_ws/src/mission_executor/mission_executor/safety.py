#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
safety.py: Güvenlik ve Doğrulama Katmanı (Safety Validator).
-----------------------------------------------------------
Görev 1.5 Kapsamı:
LLM veya kullanıcıdan gelen komutları drona göndermeden ve yürütmeden önce
fiziksel limitler, coğrafi sınırlar ve uçuş güvenliği açısından doğrular.

Özellikler:
1. İrtifa limit denetimi (min/max tavan).
2. Tekil adım mesafe ve dönüş açısı sınırları.
3. Yön ('ileri', 'geri', 'sag', 'sol', vb.) geçerlilik denetimi.
4. Acil durum / durdurma denetimi.
"""

from typing import Tuple, Set
from drone_interfaces.msg import DroneCommand


class DroneSafetyValidator:
    """Uçuş güvenliği ve komut doğrulama sınıfı."""

    GECERLI_KOMUTLAR: Set[str] = {
        "kalk", "in", "yuksel", "alcal", "irtifaya_cik",
        "git_yon", "don", "git_koordinat", "bekle", "dur", "eve_don", "hiz_ayarla"
    }

    GECERLI_YONLER: Set[str] = {
        "ileri", "geri", "sag", "sağ", "sol",
        "kuzey", "guney", "güney", "dogu", "doğu", "bati", "batı"
    }

    # Varsayılan Güvenlik Limitleri
    MAX_IRTIFA: float = 50.0        # Maksimum tavan irtifası (metre)
    MIN_IRTIFA: float = 0.5         # Minimum kalkış irtifası (metre)
    MAX_TEKIL_MESAFE: float = 50.0  # Tek bir adımda izin verilen azami mesafe (metre)
    MAX_BEKLEME_SURESI: float = 60.0 # Azami bekleme süresi (saniye)
    MIN_HIZ: float = 0.5            # Asgari uçuş hızı (m/s) (~1.8 km/sa)
    MAX_HIZ: float = 12.0           # Azami güvenli uçuş hızı (m/s) (~43.2 km/sa)

    @classmethod
    def dogrula(cls, cmd: DroneCommand, mevcut_irtifa: float = 0.0) -> Tuple[bool, str]:
        """
        Gelen komutun güvenlik sınırları içerisinde olup olmadığını denetler.

        Dönüş:
            (gecerli: bool, aciklama: str)
        """
        komut_tipi = cmd.komut.lower().strip()

        if komut_tipi not in cls.GECERLI_KOMUTLAR:
            return False, f"Bilinmeyen veya desteklenmeyen komut türü: '{cmd.komut}'"

        # Özel Hız Denetimi (Herhangi bir komutla birlikte özel hız verilmişse)
        hiz_degeri = getattr(cmd, 'hiz', 0.0)
        if hiz_degeri != 0.0:
            if hiz_degeri < 0.0:
                return False, f"Uçuş hızı negatif olamaz: {hiz_degeri} m/s"
            if hiz_degeri < cls.MIN_HIZ:
                return False, f"Uçuş hızı çok düşük ({hiz_degeri * 3.6:.1f} km/sa < {cls.MIN_HIZ * 3.6:.1f} km/sa)"
            if hiz_degeri > cls.MAX_HIZ:
                return False, f"Aşırı hız riski! Hedef hız ({hiz_degeri * 3.6:.1f} km/sa) maksimum limit olan {cls.MAX_HIZ * 3.6:.1f} km/sa sınırını aşıyor."

        # 1. Kalkış denetimi
        if komut_tipi == "kalk":
            if cmd.metre < cls.MIN_IRTIFA:
                return False, f"Kalkış irtifası çok düşük ({cmd.metre:.1f}m < {cls.MIN_IRTIFA}m)"
            if cmd.metre > cls.MAX_IRTIFA:
                return False, f"Kalkış irtifası tavan sınırını aşıyor ({cmd.metre:.1f}m > {cls.MAX_IRTIFA}m)"

        # 2. İrtifa değişimi denetimi
        elif komut_tipi in ("yuksel", "alcal", "irtifaya_cik"):
            if komut_tipi in ("yuksel", "alcal") and cmd.metre <= 0:
                return False, f"Yükselme/Alçalma mesafesi pozitif olmalıdır (girilen: {cmd.metre})"

            if komut_tipi == "yuksel":
                hedef_irtifa = mevcut_irtifa + cmd.metre
            elif komut_tipi == "alcal":
                hedef_irtifa = mevcut_irtifa - cmd.metre
            else:
                hedef_irtifa = cmd.metre

            if hedef_irtifa > cls.MAX_IRTIFA:
                return False, f"İrtifa tavanı ({cls.MAX_IRTIFA}m) aşılacak! Hedef irtifa: {hedef_irtifa:.1f}m"
            if hedef_irtifa < 0.0:
                return False, f"Yere çarpma riski! Hedef irtifa negatif olamaz: {hedef_irtifa:.1f}m"

        # 3. Yönlü hareket denetimi
        elif komut_tipi == "git_yon":
            yon = cmd.yon.lower().strip()
            if yon not in cls.GECERLI_YONLER:
                return False, f"Geçersiz yön: '{cmd.yon}'. İzin verilenler: {cls.GECERLI_YONLER}"
            if cmd.metre <= 0:
                return False, f"Mesafe pozitif olmalıdır (girilen: {cmd.metre})"
            if cmd.metre > cls.MAX_TEKIL_MESAFE:
                return False, f"Tek adımda maksimum {cls.MAX_TEKIL_MESAFE}m gidilebilir (girilen: {cmd.metre}m)"

        # 4. Dönüş denetimi
        elif komut_tipi == "don":
            if abs(cmd.derece) > 360:
                return False, f"Dönüş açısı [-360, 360] aralığında olmalıdır: {cmd.derece}"

        # 5. Bekleme süresi denetimi
        elif komut_tipi == "bekle":
            if cmd.saniye <= 0 or cmd.saniye > cls.MAX_BEKLEME_SURESI:
                return False, f"Bekleme süresi 0-{cls.MAX_BEKLEME_SURESI} saniye arasında olmalıdır (girilen: {cmd.saniye}s)"

        # 6. GPS koordinat denetimi
        elif komut_tipi == "git_koordinat":
            if not (-90.0 <= cmd.enlem <= 90.0):
                return False, f"Geçersiz enlem: {cmd.enlem}"
            if not (-180.0 <= cmd.boylam <= 180.0):
                return False, f"Geçersiz boylam: {cmd.boylam}"

        # 7. Hız ayarlama denetimi
        elif komut_tipi == "hiz_ayarla":
            hedef_hiz = getattr(cmd, 'hiz', 0.0)
            if hedef_hiz == 0.0:
                hedef_hiz = cmd.metre
            if hedef_hiz < cls.MIN_HIZ or hedef_hiz > cls.MAX_HIZ:
                return False, f"Hız ayarı sınır dışı ({hedef_hiz * 3.6:.1f} km/sa)! İzin verilen aralık: {cls.MIN_HIZ * 3.6:.1f} - {cls.MAX_HIZ * 3.6:.1f} km/sa"

        return True, "Komut güvenlik filtresinden başarıyla geçti."

