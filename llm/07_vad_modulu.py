#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ADIM 3.1: KONUŞMA ALGILAMA VE AYIRMA MODÜLÜ (VAD - Voice Activity Detection)
===========================================================================
Sürekli akan 16 kHz mikrofon sesini 32 milisaniyelik (512 örnek) pencerelerle
dinler, sessizliği ve kısa gürültüleri eler, yalnızca gerçek insan konuşmasını
paketleyip STT (Whisper) motoruna teslim eder.

MİMARİ ÖZELLİKLER (atobasgan/drone vad.py referanslı):
1. Hazır Yerel ONNX Modeli (İndirme Gerektirmez):
   - Bilgisayarınızda kurulu olan 'faster-whisper' paketinin içindeki hazır
     'silero_vad_v6.onnx' modelini doğrudan ONNX Runtime ile çalıştırır.
   - Ekstra 2 GB PyTorch kurmaya veya HuggingFace'ten indirme yapmaya gerek yoktur.
2. Akıllı Durum Makinesi (KonusmaAyirici):
   - Ön Tampon (on_kayit_ms = 200 ms): Konuşma başlamadan hemen önceki 200 ms'yi
     korur; böylece kelimenin ilk harfi ("K-alk") asla yutulmaz.
   - Bitiş Sessizliği (bitis_sessizlik_ms = 400 ms): Kullanıcı sustuktan sonra
     400 ms sessizlik olunca cümlenin bittiğine karar verir.
   - Gürültü Filtresi (min_konusma_ms = 250 ms): Klavye tıkırtısı, öksürük gibi
     250 ms'den kısa anlık sesleri çöpe atar, Whisper'ı boşuna uyandırmaz.
   - Maksimum Süre (max_konusma_s = 10.0 sn): Çok uzun konuşmaları 10 saniyede
     güvenle keser.
"""

import os
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, List, Optional

import numpy as np

# Sabit Ses Parametreleri (Silero VAD ve Whisper Standardı)
HZ: int = 16000          # 16 kHz örnekleme frekansı (saniyede 16.000 örnek)
CERCEVE: int = 512       # Silero VAD 16 kHz'de tam 512 örnek (32 ms) pencere ister
BAGLAM_ORNEK: int = 64   # Silero VAD v6 önceki çerçeveden 64 örnek bağlam (context) kullanır


@dataclass
class Konusma:
    """
    VAD tarafından yakalanıp tamamlanmış tek bir konuşma cümlesi paketi.
    """
    ornekler: np.ndarray    # 16 kHz, float32 ses dizisi (-1.0 .. +1.0)
    bitis_ornek: int        # Akışın başından itibaren konuşmanın bittiği örnek indeksi

    @property
    def sure_s(self) -> float:
        """Konuşma paketinin saniye cinsinden uzunluğu."""
        return len(self.ornekler) / HZ


def _cerceve_sayisi(ms: float) -> int:
    """Milisaniyeyi 32 ms'lik (512 örnek) çerçeve sayısına çevirir."""
    return int(round((ms / 1000.0) * HZ / CERCEVE))


# ==============================================================================
# 1. KONUŞMA AYIRICI DURUM MAKİNESİ (KonusmaAyirici)
# ==============================================================================
class KonusmaAyirici:
    """
    Sürekli ses akışını konuşma parçalarına bölen durum makinesi (FSM).
    Olasılık fonksiyonu dışarıdan verilir; böylece hem gerçek SileroVAD ile
    hem de yapay test fonksiyonlarıyla çalışabilir.
    """

    def __init__(
        self,
        olasilik_fn: Callable[[np.ndarray], float],
        esik: float = 0.5,
        bitis_sessizlik_ms: float = 400.0,
        on_kayit_ms: float = 200.0,
        min_konusma_ms: float = 250.0,
        max_konusma_s: float = 10.0,
    ):
        self.olasilik = olasilik_fn
        self.esik = esik
        self.bitis_cerceve = max(1, _cerceve_sayisi(bitis_sessizlik_ms))
        self.min_cerceve = max(1, _cerceve_sayisi(min_konusma_ms))
        self.max_cerceve = max(1, _cerceve_sayisi(max_konusma_s * 1000.0))

        # Konuşma başlamadan önceki sesleri tutan dairesel ön kayıt tamponu (200 ms)
        self._on_tampon = deque(maxlen=_cerceve_sayisi(on_kayit_ms))
        self._ham_tampon = np.zeros(0, dtype=np.float32)
        self._toplam_ornek = 0
        self._sifirla_parca()

    def _sifirla_parca(self):
        """Aktif konuşma durumu değişkenlerini sıfırlar."""
        self.konusuyor: bool = False
        self._parca: List[np.ndarray] = []
        self._konusma_cerceve_sayisi: int = 0   # Eşik üstü çerçeve sayısı
        self._sessiz_cerceve_sayisi: int = 0    # Sondaki ardışık sessiz çerçeve sayısı

    def sifirla(self):
        """Tüm tamponları ve VAD iç durumunu (LSTM h/c) sıfırlar."""
        self._on_tampon.clear()
        self._ham_tampon = np.zeros(0, dtype=np.float32)
        self._sifirla_parca()
        sifirla_fn = getattr(self.olasilik, "sifirla", None)
        if callable(sifirla_fn):
            sifirla_fn()

    def besle(self, yeni_ornekler: np.ndarray) -> List[Konusma]:
        """
        Mikrofondan gelen herhangi uzunluktaki float32 ses parçasını alır;
        512'lik çerçevelere bölerek işler ve tamamlanan konuşmaların listesini döner.
        """
        self._ham_tampon = np.concatenate([
            self._ham_tampon,
            np.asarray(yeni_ornekler, dtype=np.float32)
        ])
        biten_konusmalar: List[Konusma] = []

        while len(self._ham_tampon) >= CERCEVE:
            cerceve = self._ham_tampon[:CERCEVE]
            self._ham_tampon = self._ham_tampon[CERCEVE:]
            self._toplam_ornek += CERCEVE

            tamamlanan = self._cerceve_isle(cerceve)
            if tamamlanan is not None:
                biten_konusmalar.append(tamamlanan)

        return biten_konusmalar

    def bosalt(self) -> Optional[Konusma]:
        """Akış veya dosya bittiğinde içeride devam eden konuşma varsa tamamlar."""
        return self._bitir() if self.konusuyor else None

    def _cerceve_isle(self, cerceve: np.ndarray) -> Optional[Konusma]:
        """Tek bir 512 örneklik (32 ms) ses çerçevesini değerlendirir."""
        insan_sesi_var = self.olasilik(cerceve) >= self.esik

        # DURUM 1: Henüz konuşma başlamadıysa (Sessizlik nöbeti)
        if not self.konusuyor:
            if insan_sesi_var:
                # Konuşma yeni başladı! Ön tampondaki (200 ms) sesleri de başa ekle
                self.konusuyor = True
                self._parca = list(self._on_tampon) + [cerceve]
                self._konusma_cerceve_sayisi = 1
                self._sessiz_cerceve_sayisi = 0
            else:
                # Sessizlik devam ediyor; çerçeveyi ön tampona kaydır
                self._on_tampon.append(cerceve)
            return None

        # DURUM 2: Konuşma devam ediyorsa
        self._parca.append(cerceve)
        if insan_sesi_var:
            self._konusma_cerceve_sayisi += 1
            self._sessiz_cerceve_sayisi = 0
        else:
            self._sessiz_cerceve_sayisi += 1

        # Bitiş koşulu: Yeterince sessizlik olduysa (400 ms) VEYA maksimum süre (10 sn) dolduysa
        if self._sessiz_cerceve_sayisi >= self.bitis_cerceve or len(self._parca) >= self.max_cerceve:
            return self._bitir()

        return None

    def _bitir(self) -> Optional[Konusma]:
        """Aktif konuşmayı paketler; çok kısaysa (gürültüyse) None döner."""
        parca = self._parca
        konusma_sayisi = self._konusma_cerceve_sayisi
        sessiz_sayisi = self._sessiz_cerceve_sayisi

        self._sifirla_parca()
        self._on_tampon.clear()

        # Gürültü Koruması: 250 ms'den az konuşma içeren tıkırtıları at
        if konusma_sayisi < self.min_cerceve:
            return None

        # Sondaki bekleme sessizliğinin sadece ~100 ms'sini (3 çerçeve) bırak, fazlasını kırp
        kirpilacak = max(0, sessiz_sayisi - 3)
        if kirpilacak > 0:
            parca = parca[:-kirpilacak]

        birlestirilmis = np.concatenate(parca).astype(np.float32)
        return Konusma(ornekler=birlestirilmis, bitis_ornek=self._toplam_ornek)


# ==============================================================================
# 2. SİLERO VAD MOTORU (Yerel ONNX Runtime Destekli)
# ==============================================================================
class SileroVAD:
    """
    Her 512 örneklik (32 ms) ses çerçevesi için [0.0, 1.0] aralığında
    insan konuşması olasılığı döndüren Silero VAD v6 modeli.

    Bilgisayarınızda kurulu olan 'faster_whisper/assets/silero_vad_v6.onnx'
    dosyasını doğrudan kullanır (İnternetten indirme yapmaz!).
    """

    def __init__(self, model_yolu: Optional[str] = None, thread_sayisi: int = 1):
        import onnxruntime

        if model_yolu is None:
            from faster_whisper.utils import get_assets_path
            model_yolu = os.path.join(get_assets_path(), "silero_vad_v6.onnx")

        if not os.path.exists(model_yolu):
            raise FileNotFoundError(f"Silero VAD ONNX modeli bulunamadı: {model_yolu}")

        self.model_yolu = model_yolu

        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = thread_sayisi
        opts.intra_op_num_threads = thread_sayisi
        opts.enable_cpu_mem_arena = False
        opts.log_severity_level = 4

        self.session = onnxruntime.InferenceSession(
            model_yolu,
            providers=["CPUExecutionProvider"],
            sess_options=opts,
        )
        self.sifirla()

    def sifirla(self):
        """LSTM hafıza durumlarını (h, c) ve 64 örneklik bağlam penceresini sıfırlar."""
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._baglam = np.zeros((1, BAGLAM_ORNEK), dtype=np.float32)

    def __call__(self, cerceve: np.ndarray) -> float:
        """
        512 örneklik float32 ses çerçevesini alır ve konuşma olasılığını (0.0 - 1.0) döner.
        """
        cerceve_2b = np.asarray(cerceve, dtype=np.float32).reshape(1, CERCEVE)
        girdi = np.concatenate([self._baglam, cerceve_2b], axis=1)

        cikti, self._h, self._c = self.session.run(
            None,
            {"input": girdi, "h": self._h, "c": self._c}
        )
        # Son 64 örneği bir sonraki çerçevenin bağlamı olarak sakla
        self._baglam = cerceve_2b[:, -BAGLAM_ORNEK:]
        return float(cikti.squeeze())


# ==============================================================================
# 3. BİRİM VE PERFORMANS TESTLERİ
# ==============================================================================
if __name__ == "__main__":
    print("=" * 70)
    print(" 🎙️ ADIM 3.1: SİLERO VAD VE KONUŞMA AYIRICI TESTİ")
    print("=" * 70)

    # 1. Yerel ONNX modelini yükle ve hızını ölç
    vad = SileroVAD()
    print(f"✅ Hazır yerel VAD modeli yüklendi:\n   {vad.model_yolu}")

    ornek_cerceve = np.zeros(CERCEVE, dtype=np.float32)
    # İlk ısınma çağrısı
    _ = vad(ornek_cerceve)

    t0 = time.perf_counter()
    for _ in range(100):
        olasilik = vad(ornek_cerceve)
    ort_ms = ((time.perf_counter() - t0) * 1000.0) / 100.0
    print(f"⚡ 32 ms'lik ses çerçevesi analiz süresi: {ort_ms:.3f} ms (Sessizlik olasılığı: {olasilik:.4f})")

    # 2. KonusmaAyirici Durum Makinesi Testleri (Sahte/Kontrollü olasılıklarla)
    # Eşik üstü (>0.5) = konuşma (1.0), eşik altı = sessizlik (0.0)
    print("\n--- Durum Makinesi Senaryo Testleri ---")

    # Senaryo A: Çok kısa tıkırtı (3 çerçeve = 96 ms < 250 ms) -> Atılmalı!
    ayirici = KonusmaAyirici(olasilik_fn=lambda c: float(np.mean(c)))
    sahte_akis = np.concatenate([
        np.zeros(10 * CERCEVE, dtype=np.float32),   # Sessizlik
        np.ones(3 * CERCEVE, dtype=np.float32),     # 96 ms kısa tıkırtı
        np.zeros(20 * CERCEVE, dtype=np.float32),   # Sessizlik
    ])
    sonuc_a = ayirici.besle(sahte_akis)
    assert len(sonuc_a) == 0, "Kısa gürültü atılmalıydı!"
    print("✅ Test 1 Geçti: 96 ms'lik kısa klavye/tıkırtı gürültüsü başarıyla elendi.")

    # Senaryo B: Gerçek konuşma (15 çerçeve = 480 ms >= 250 ms) + 400 ms sessizlik -> Yakalanmalı!
    ayirici.sifirla()
    sahte_konusma = np.concatenate([
        np.zeros(10 * CERCEVE, dtype=np.float32),   # Başlangıç sessizliği (ön tampon buradan 200ms alır)
        np.ones(15 * CERCEVE, dtype=np.float32),    # 480 ms gerçek konuşma
        np.zeros(15 * CERCEVE, dtype=np.float32),   # 480 ms bitiş sessizliği (> 400 ms)
    ])
    sonuc_b = ayirici.besle(sahte_konusma)
    assert len(sonuc_b) == 1, f"1 konuşma yakalanmalıydı, {len(sonuc_b)} bulundu!"
    yakalanan = sonuc_b[0]
    print(f"✅ Test 2 Geçti: Konuşma başarıyla yakalandı ve kesildi! (Uzunluk: {yakalanan.sure_s:.2f} sn, {len(yakalanan.ornekler)} örnek)")

    # Senaryo C: Peş peşe iki ayrı cümle
    ayirici.sifirla()
    iki_cumle = np.concatenate([
        np.zeros(5 * CERCEVE, dtype=np.float32),
        np.ones(12 * CERCEVE, dtype=np.float32),    # 1. Cümle ("kalk")
        np.zeros(15 * CERCEVE, dtype=np.float32),   # Ara sessizlik
        np.ones(20 * CERCEVE, dtype=np.float32),    # 2. Cümle ("yirmi metre yüksel")
        np.zeros(15 * CERCEVE, dtype=np.float32),   # Bitiş sessizliği
    ])
    sonuc_c = ayirici.besle(iki_cumle)
    assert len(sonuc_c) == 2, f"2 ayrı cümle yakalanmalıydı, {len(sonuc_c)} bulundu!"
    print(f"✅ Test 3 Geçti: Peş peşe 2 cümle ayrı ayrı paketlendi ({sonuc_c[0].sure_s:.2f} sn ve {sonuc_c[1].sure_s:.2f} sn).")
    print("=" * 70)
