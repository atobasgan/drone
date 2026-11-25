#!/usr/bin/env python3
"""Telefondan gelen sesi bilgisayarda yaziya ceviren kopru (internet yokken).

  /mobil/ses       (std_msgs/String) <- {"id", "parca": 0.., "toplam", "pcm": base64(16 kHz mono PCM16)}
  /mobil/stt_sonuc (std_msgs/String) -> {"id": "...", "metin": "..."} ya da {"id", "hata"}

Kayit uzunlugu sinirsizdir: telefon sesi parcalar halinde yollar.
Ses WAV olarak kaydedilir ve backend'in kendi motoruyla (llm/09_stt_motoru.py)
cevrilir. Komut CALISTIRMAZ: metin telefona doner, kullanici gonderince parser'a gider.

    python3 mobil_kopru/ses_koprusu.py
"""
import base64
import importlib.util
import json
from pathlib import Path
import sys
import time
import wave

import numpy as np
import rclpy
from rclpy.node import Node
from std_msgs.msg import String

HIZ = 16000
MOTOR_YOLU = Path(__file__).resolve().parent.parent / 'llm' / '09_stt_motoru.py'


def motoru_yukle(model_yolu):
    """Backend'in STT motorunu yukler; cevir(float32) -> STTSonucu dondurur."""
    spec = importlib.util.spec_from_file_location('stt_motoru', MOTOR_YOLU)
    modul = importlib.util.module_from_spec(spec)
    sys.modules['stt_motoru'] = modul
    spec.loader.exec_module(modul)
    motor = modul.FasterWhisperSTT(model_yolu=model_yolu or modul.VARSAYILAN_MODEL_YOLU)
    motor.isit()
    return motor.cevir


class SesKoprusu(Node):

    def __init__(self):
        super().__init__('mobil_ses_koprusu')
        model = self.declare_parameter('model_yolu', '').value
        self.klasor = Path(self.declare_parameter(
            'kayit_klasoru', '~/drone_mobil_sesleri').value).expanduser()
        self.klasor.mkdir(parents=True, exist_ok=True)
        # Model acilista yuklenir: eksikse ucustan once belli olsun.
        self.cevir = motoru_yukle(model)
        self.yayinci = self.create_publisher(String, '/mobil/stt_sonuc', 10)
        self.parcalar = {}  # id -> o ana kadar gelen ses
        self.sayac = {}     # id -> beklenen parca sirasi
        self.create_subscription(String, '/mobil/ses', self._ses_cb, 1000)
        self.get_logger().info(f'Ses köprüsü hazır; kayıtlar: {self.klasor}')

    def _ses_cb(self, msg):
        kimlik = ''
        try:
            veri = json.loads(msg.data)
            kimlik = str(veri['id'])
            sira, toplam = int(veri['parca']), int(veri['toplam'])
            parca = base64.b64decode(veri['pcm'], validate=True)
            if sira == 0:
                self.parcalar = {kimlik: bytearray()}  # yarim kalan eski kayit atilir
                self.sayac = {kimlik: 0}
            if self.sayac.get(kimlik) != sira:
                self.parcalar.pop(kimlik, None)
                self.sayac.pop(kimlik, None)
                raise ValueError('ses parçası kayıp, tekrar kaydedin')
            self.parcalar[kimlik] += parca
            self.sayac[kimlik] += 1
            if sira < toplam - 1:
                return
            pcm = bytes(self.parcalar.pop(kimlik))
            del self.sayac[kimlik]
            if not pcm or len(pcm) % 2:
                raise ValueError('ses boş ya da bozuk')
            # Dosya adinda telefondan gelen metin kullanilmaz.
            yol = self.klasor / f'{time.time_ns()}.wav'
            with wave.open(str(yol), 'wb') as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(HIZ)
                w.writeframes(pcm)
            sonuc = self.cevir(np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0)
            self.get_logger().info(f'{yol.name} -> "{sonuc.metin}" ({sonuc.sure_ms:.0f} ms)')
            cevap = {'id': kimlik, 'metin': sonuc.metin}
        except Exception as e:  # dugum olmesin, telefon sebebi gorsun
            self.get_logger().error(f'Ses çevrilemedi: {e}')
            cevap = {'id': kimlik, 'hata': str(e)}
        self.yayinci.publish(String(data=json.dumps(cevap, ensure_ascii=False)))


def main():
    rclpy.init()
    dugum = SesKoprusu()
    try:
        rclpy.spin(dugum)
    except KeyboardInterrupt:
        pass
    finally:
        dugum.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
