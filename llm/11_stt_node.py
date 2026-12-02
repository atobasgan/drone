#!/usr/bin/env python3
"""
Faz 3 — Adım 3.3 (Modül 2/2): ROS 2 STT Düğümü (3 İş Parçacıklı Boru Hattı).

Bu düğüm, 3 önceki modülü birleştirerek mikrofondan (veya WAV dosyasından)
gelen sesi dinler ve `/voice/stt` topiğine `drone_interfaces/msg/VoiceText`
mesajı yayınlar:
  - 07_vad_modulu.py          : SileroVAD ve KonusmaAyirici
  - 09_stt_motoru.py          : FasterWhisperSTT (Sözlük + Halüsinasyon Filtreli)
  - 10_ses_kaynagi.py         : MikrofonAkisi ve wav_oku_16k

3 İş Parçacıklı (Thread) Mimari:
  [Thread 1: MikrofonAkisi] --(512 örnek)--> [_ses_kuyrugu]
  [Thread 2: _vad_dongusu ] --(Konusma)----> [_stt_kuyrugu]
  [Thread 3: _stt_dongusu ] --(VoiceText)--> /voice/stt (ROS 2 Topic)

Kullanım Örnekleri:
  # 1. Bilgisayardaki mikrofonları listele:
  python3 11_stt_node.py --list-devices

  # 2. Canlı mikrofon ile başlat (varsayılan mikrofon):
  python3 11_stt_node.py

  # 3. Belirli bir mikrofon numarası ile başlat (örn. cihaz 1):
  python3 11_stt_node.py --device 1

  # 4. Mikrofon açmadan bir WAV dosyasını test et ve çık:
  python3 11_stt_node.py --no-mic --wav ornek_komut.wav
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import importlib.util
from pathlib import Path
import queue
import sys
import threading
import time

from builtin_interfaces.msg import Time
import rclpy
from rclpy.node import Node
from std_msgs.msg import String

# ---------------------------------------------------------------------------
# Sanal Ortam (venv) ve ROS 2 Çalışma Alanı (ros2_ws) Yollarını Otomatik Ekle
# ---------------------------------------------------------------------------
_BU_DIZIN = Path(__file__).resolve().parent
_VENV_SITE = _BU_DIZIN.parent / "venv" / "lib" / "python3.14" / "site-packages"
_ROS_WS_SITE = (
    _BU_DIZIN.parent
    / "ros2_ws"
    / "install"
    / "drone_interfaces"
    / "lib"
    / "python3.14"
    / "site-packages"
)

for _ek_yol in (_VENV_SITE, _ROS_WS_SITE):
    if _ek_yol.is_dir() and str(_ek_yol) not in sys.path:
        sys.path.insert(0, str(_ek_yol))

from drone_interfaces.msg import VoiceText  # noqa: E402


def _yukle(modul_adi: str, dosya_adi: str):
    """Aynı klasördeki numaralı modülleri dinamik olarak yükler."""
    yol = _BU_DIZIN / dosya_adi
    spec = importlib.util.spec_from_file_location(modul_adi, yol)
    modul = importlib.util.module_from_spec(spec)
    sys.modules[modul_adi] = modul
    spec.loader.exec_module(modul)
    return modul


# Alt modülleri yükle
_vad_mod = _yukle("vad_modulu", "07_vad_modulu.py")
_stt_mod = _yukle("stt_motoru", "09_stt_motoru.py")
_ses_mod = _yukle("ses_kaynagi", "10_ses_kaynagi.py")

SileroVAD = _vad_mod.SileroVAD
KonusmaAyirici = _vad_mod.KonusmaAyirici
Konusma = _vad_mod.Konusma

FasterWhisperSTT = _stt_mod.FasterWhisperSTT
VARSAYILAN_MODEL_YOLU = _stt_mod.VARSAYILAN_MODEL_YOLU
DRONE_SOZLUGU = _stt_mod.DRONE_SOZLUGU
PROMPT_SINIRI = _stt_mod.PROMPT_SINIRI
sozluk_sec = _stt_mod.sozluk_sec

MikrofonAkisi = _ses_mod.MikrofonAkisi
wav_oku_16k = _ses_mod.wav_oku_16k
wav_yaz = _ses_mod.wav_yaz
mikrofonlari_listele = _ses_mod.mikrofonlari_listele
ORNEKLEME_HIZI = _ses_mod.ORNEKLEME_HIZI
BLOK_ORNEK = _ses_mod.BLOK_ORNEK


# ---------------------------------------------------------------------------
# 1. VAD -> STT Arası Kuyruk Veri Paketi
# ---------------------------------------------------------------------------
@dataclass
class ZamanliKonusma:
    """VAD'dan çıkan tek parça konuşmayı ve bittiği anın ROS zamanını tutar.

    Neden bu sınıf var?
      VAD konuşmanın bittiğini anladığı anda (`t_konusma_bitti`) saati kaydederiz.
      Cümle `stt_kuyrugu`nda sırasını beklerken bu zaman damgası kaybolmaz.
    """

    konusma: Konusma
    t_konusma_bitti: Time
    kaynak: str = "mikrofon"  # 'mikrofon' | 'dosya'
    dosya: str = ""


# ---------------------------------------------------------------------------
# 2. ROS 2 STT Düğümü (STTNode)
# ---------------------------------------------------------------------------
class STTNode(Node):
    """Mikrofon -> VAD -> Whisper STT -> /voice/stt boru hattını yöneten düğüm."""

    def __init__(
        self,
        model_yolu: str = VARSAYILAN_MODEL_YOLU,
        cihaz: str = "cpu",
        hesap_tipi: str = "int8",
        ilk_prompt: str = DRONE_SOZLUGU,
        vad_esik: float = 0.5,
        bitis_sessizlik_ms: int = 400,
        mikrofon_ac: bool = True,
        mikrofon_cihazi: int | str | None = None,
        kayit_klasoru: str = "",
    ):
        super().__init__("stt_node")
        self.kayit_klasoru = str(Path(kayit_klasoru).expanduser()) if kayit_klasoru else ""

        # --- Adım 1: ROS 2 Yayıncı ve Abone Kurulumu ---
        self.yayinci = self.create_publisher(VoiceText, "/voice/stt", 10)
        self.wav_abone = self.create_subscription(
            String, "/voice/wav_tetik", self._wav_tetik_cb, 10
        )
        self.dosya_abone = self.create_subscription(
            String, "/voice/dosya", self._wav_tetik_cb, 10
        )

        # --- Adım 2: VAD ve Konuşma Ayırıcı Kurulumu ---
        self.get_logger().info("1/3 Silero VAD yükleniyor...")
        self._vad = SileroVAD()
        self._ayirici = KonusmaAyirici(
            olasilik_fn=self._vad,
            esik=vad_esik,
            bitis_sessizlik_ms=bitis_sessizlik_ms,
        )

        # --- Adım 3: Faster-Whisper STT Motoru Kurulumu ve Isıtma ---
        self.get_logger().info(f"2/3 Faster-Whisper yükleniyor ({model_yolu})...")
        t0 = time.perf_counter()
        self._stt = FasterWhisperSTT(
            model_yolu=model_yolu,
            cihaz=cihaz,
            hesap_tipi=hesap_tipi,
            ilk_prompt=ilk_prompt,
        )
        yukleme_ms = (time.perf_counter() - t0) * 1000.0
        isitma_ms = self._stt.isit()
        self.get_logger().info(
            f"    -> Whisper hazır (yükleme={yukleme_ms:.0f} ms, ısıtma={isitma_ms:.0f} ms, "
            f"sözlük={self._stt.prompt_token}/{PROMPT_SINIRI} token)"
        )

        # --- Adım 4: İş Parçacıkları Arası FIFO Kuyruklar ---
        # _ses_kuyrugu: Mikrofon -> VAD arası (~10 saniyelik 512 örnek tamponu)
        self._ses_kuyrugu: queue.Queue = queue.Queue(maxsize=320)
        # _stt_kuyrugu: VAD -> STT arası (Tamamlanmış konuşma paketleri)
        self._stt_kuyrugu: queue.Queue = queue.Queue(maxsize=16)

        self._calisiyor = True

        # --- Adım 5: Thread 2 (VAD) ve Thread 3 (STT) Başlat ---
        self._vad_thread = threading.Thread(
            target=self._vad_dongusu, name="vad_thread", daemon=True
        )
        self._stt_thread = threading.Thread(
            target=self._stt_dongusu, name="stt_thread", daemon=True
        )
        self._vad_thread.start()
        self._stt_thread.start()

        # --- Adım 6: Thread 1 (Mikrofon Donanımı) Başlat ---
        self._mikrofon: MikrofonAkisi | None = None
        if mikrofon_ac:
            self.get_logger().info("3/3 Mikrofon akışı başlatılıyor...")
            self._mikrofon = MikrofonAkisi(
                ses_kuyrugu=self._ses_kuyrugu,
                cihaz=mikrofon_cihazi,
            )
            self._mikrofon.baslat()
            self.get_logger().info(
                f"Mikrofon DİNLİYOR: {self._mikrofon.aktif_cihaz_bilgisi} "
                f"(16 kHz, 32 ms çerçeve, VAD eşik={vad_esik})"
            )
        else:
            self.get_logger().info(
                "3/3 Mikrofon kapalı (--no-mic). Sadece WAV dosyası / tetik modu aktif."
            )

    # -----------------------------------------------------------------------
    # Thread 2: VAD Döngüsü (512 örnek alır -> Cümle bitince tek parça yapar)
    # -----------------------------------------------------------------------
    def _vad_dongusu(self) -> None:
        """_ses_kuyrugu'ndan sırayla 32 ms'lik çerçeveleri çekip VAD'a verir."""
        while self._calisiyor:
            try:
                cerceve = self._ses_kuyrugu.get(timeout=0.1)
            except queue.Empty:
                continue

            # KonusmaAyirici çerçeveleri besle() ile biriktirir; 400 ms sessizlik olunca
            # biten konuşmaları liste halinde döndürür.
            konusmalar = self._ayirici.besle(cerceve)
            for konusma in konusmalar:
                # Konuşma tam şu an bitti! ROS zaman damgasını vur:
                t_bitti = self.get_clock().now().to_msg()
                paket = ZamanliKonusma(
                    konusma=konusma,
                    t_konusma_bitti=t_bitti,
                    kaynak="mikrofon",
                )

                try:
                    self._stt_kuyrugu.put_nowait(paket)
                    self.get_logger().info(
                        f"[VAD] Konuşma yakalandı ({konusma.sure_s:.2f} sn) -> STT kuyruğuna eklendi."
                    )
                except queue.Full:
                    self.get_logger().warning("[VAD] STT kuyruğu dolu, konuşma atlandı!")

    # -----------------------------------------------------------------------
    # Thread 3: STT Döngüsü (Konusma alır -> Metne çevirir -> ROS'a yayınlar)
    # -----------------------------------------------------------------------
    def _stt_dongusu(self) -> None:
        """_stt_kuyrugu'ndan sırayla konuşmaları çekip Whisper ile metne çevirir."""
        while self._calisiyor:
            try:
                zk: ZamanliKonusma = self._stt_kuyrugu.get(timeout=0.1)
            except queue.Empty:
                continue

            # Whisper modeliyle sesi Türkçe metne çevir
            sonuc = self._stt.cevir(zk.konusma.ornekler)
            t_stt_bitti = self.get_clock().now().to_msg()

            # Eğer metin boşsa (gürültü veya halüsinasyon filtresine takıldıysa):
            if not sonuc.metin:
                if sonuc.atilan:
                    self.get_logger().info(
                        f"[STT] Filtrelendi ({sonuc.sure_ms:.0f} ms): {sonuc.atilan}"
                    )
                continue

            # Geçerli komut metni çıktı -> /voice/stt topiğine yayınla!
            self._yayinla(
                metin=sonuc.metin,
                kaynak=zk.kaynak,
                dosya=zk.dosya,
                t_konusma_bitti=zk.t_konusma_bitti,
                t_stt_bitti=t_stt_bitti,
                konusma_s=zk.konusma.sure_s,
                stt_ms=sonuc.sure_ms,
                atilan=sonuc.atilan,
            )
            if zk.kaynak == "mikrofon" and self.kayit_klasoru:
                self._kaydet(zk.konusma.ornekler, sonuc.metin)

    def _kaydet(self, ornekler, metin: str) -> None:
        """Her mikrofon konuşmasını WAV + duyulanlar.tsv olarak saklar (veri toplama için)."""
        import datetime

        klasor = Path(self.kayit_klasoru)
        klasor.mkdir(parents=True, exist_ok=True)
        ad = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        wav_yaz(klasor / f"{ad}.wav", ornekler)
        with open(klasor / "duyulanlar.tsv", "a", encoding="utf-8") as f:
            f.write(f"{ad}.wav\t{metin}\n")

    # -----------------------------------------------------------------------
    # ROS 2 Mesaj Yayınlama Yardımcıları
    # -----------------------------------------------------------------------
    def _yayinla(
        self,
        metin: str,
        kaynak: str,
        dosya: str,
        t_konusma_bitti: Time,
        t_stt_bitti: Time,
        konusma_s: float,
        stt_ms: float,
        atilan: str = "",
    ) -> None:
        """VoiceText mesajını oluşturup /voice/stt topiğine basar."""
        msg = VoiceText()
        msg.metin = metin
        msg.kaynak = kaynak
        msg.dosya = dosya
        msg.t_konusma_bitti = t_konusma_bitti
        msg.t_stt_bitti = t_stt_bitti
        msg.konusma_s = float(konusma_s)

        self.yayinci.publish(msg)
        ek = f" [atılan: {atilan}]" if atilan else ""
        self.get_logger().info(
            f"[STT -> /voice/stt] ({kaynak}, ses={konusma_s:.2f}s, stt={stt_ms:.0f}ms): "
            f"{metin!r}{ek}"
        )

    # -----------------------------------------------------------------------
    # WAV Dosyası İşleme (Test ve Otomasyon İçin)
    # -----------------------------------------------------------------------
    def _wav_tetik_cb(self, msg: String) -> None:
        """/voice/wav_tetik veya /voice/dosya topiğinden dosya yolu gelirse o WAV dosyasını işler."""
        yol = msg.data.strip()
        if yol:
            self.wav_isle(yol)

    def wav_isle(self, dosya_yolu: str) -> None:
        """Bir WAV dosyasını okuyup VAD + STT boru hattından geçirir."""
        yol = Path(dosya_yolu).expanduser()
        if not yol.is_file():
            self.get_logger().error(f"WAV dosyası bulunamadı: {dosya_yolu}")
            return

        ornekler = wav_oku_16k(yol)
        yerel_vad = SileroVAD()
        yerel_ayirici = KonusmaAyirici(olasilik_fn=yerel_vad)
        konusmalar = yerel_ayirici.besle(ornekler)
        k_son = yerel_ayirici.bosalt()
        if k_son is not None:
            konusmalar.append(k_son)

        # Eğer WAV dosyası çok kısa veya VAD eşiğinin altında kaldıysa tüm dosyayı tek parça al
        if not konusmalar:
            konusmalar = [
                Konusma(
                    ornekler=ornekler,
                    bitis_ornek=len(ornekler),
                )
            ]

        Simdi = self.get_clock().now().to_msg()
        for kon in konusmalar:
            self._stt_kuyrugu.put(
                ZamanliKonusma(
                    konusma=kon,
                    t_konusma_bitti=Simdi,
                    kaynak="dosya",
                    dosya=yol.name,
                )
            )

    def kapat(self) -> None:
        """Düğüm kapanırken mikrofonu ve iş parçacıklarını temiz şekilde durdurur."""
        self._calisiyor = False
        if self._mikrofon is not None:
            self._mikrofon.durdur()


# ---------------------------------------------------------------------------
# Ana Giriş Noktası (CLI)
# ---------------------------------------------------------------------------
def _cihaz_argumanini_coz(deger: str | None) -> int | str | None:
    """'--device 1' verildiyse int(1), '--device pulse' verildiyse 'pulse' döndürür."""
    if deger is None:
        return None
    deger = deger.strip()
    if deger.isdigit():
        return int(deger)
    return deger


def main() -> None:
    parser = argparse.ArgumentParser(description="Faz 3 — ROS 2 STT Düğümü")
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="Sistemdeki mikrofonları listele ve çık",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Mikrofon cihaz numarası (örn. 0, 1) veya adı (varsayılan: sistem default)",
    )
    parser.add_argument(
        "--no-mic",
        action="store_true",
        help="Mikrofonu açma (sadece --wav veya /voice/dosya ile çalış)",
    )
    parser.add_argument(
        "--wav",
        default=None,
        help="Başlangıçta işlenecek test WAV dosyası yolu",
    )
    parser.add_argument(
        "--model",
        default=VARSAYILAN_MODEL_YOLU,
        help="Faster-Whisper yerel model dizini",
    )
    parser.add_argument(
        "--sozluk",
        default="yeni",
        help="STT sözlüğü: 'yeni' (varsayılan) | 'eski' | 'yok' veya .txt dosya yolu",
    )
    parser.add_argument(
        "--kayit-klasoru",
        default="",
        help="Mikrofon konuşmalarını WAV + TSV olarak kaydedecek klasör (isteğe bağlı)",
    )
    parser.add_argument(
        "--vad-esik",
        type=float,
        default=0.65,
        help="Silero VAD konuşma olasılık eşiği (0.0 .. 1.0)",
    )
    parser.add_argument(
        "--sessizlik-ms",
        type=int,
        default=600,
        help="Cümle sonu kabul edilecek sessizlik süresi (ms)",
    )
    args, ros_args = parser.parse_known_args()

    # Sadece mikrofon listesi istendiyse ROS başlatmadan listele ve çık
    if args.list_devices:
        print(mikrofonlari_listele())
        return

    rclpy.init(args=ros_args)
    dugum = STTNode(
        model_yolu=args.model,
        ilk_prompt=sozluk_sec(args.sozluk),
        vad_esik=args.vad_esik,
        bitis_sessizlik_ms=args.sessizlik_ms,
        mikrofon_ac=not args.no_mic,
        mikrofon_cihazi=_cihaz_argumanini_coz(args.device),
        kayit_klasoru=args.kayit_klasoru,
    )

    try:
        # Eğer --wav verilmişse hemen kuyruğa ekle
        if args.wav:
            dugum.wav_isle(args.wav)
            # Mikrofon kapalıysa (--no-mic), WAV işlenip yayınlanana kadar bekle ve çık
            if args.no_mic:
                while not dugum._stt_kuyrugu.empty():
                    rclpy.spin_once(dugum, timeout_sec=0.1)
                time.sleep(1.5)
                return

        rclpy.spin(dugum)
    except KeyboardInterrupt:
        pass
    finally:
        dugum.kapat()
        dugum.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
