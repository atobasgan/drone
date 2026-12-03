# Türkçe Sesli Komutla Drone Kontrolü

Gazebo Jetty + ROS 2 Lyrical + PX4 (SITL) + yerel küçük LLM.

| Belge | İçerik |
|---|---|
| [MIMARI.txt](MIMARI.txt) | ne ve neden: mimari, model seçimi, komut şeması |
| [YOL_HARITASI.txt](YOL_HARITASI.txt) | hangi sırayla: fazlar ve görev listesi |
| [KAVRAMLAR.txt](KAVRAMLAR.txt) | gereken kavramlar |
| [LLM_API_SENARYOSU.txt](LLM_API_SENARYOSU.txt) | LLM bize hazır verilirse: API + few-shot ile Faz 2 |
| [DRONE_SOZLUGU.txt](DRONE_SOZLUGU.txt) | Whisper `initial_prompt` sözlüğü: tasarım, ölçümler, uydurma filtresi |
| [finetune/README.md](finetune/README.md) | Faz 4: veri üretimi, LoRA fine-tune, değerlendirme, devreye alma, sonuçlar |
| [ros2_ws/src/map_tools/README.md](ros2_ws/src/map_tools/README.md) | Faz 5: harita komutları ("en yakın hastaneye git", "Anıtkabir'e git"), OSM / Google Places |
| [NOTLAR.md](NOTLAR.md) | sürümler, ölçümler, görev durumu |

## Durum

**Faz 0–4 kodu hazır** (kurulum betikleri, `drone_interfaces`, `mission_executor`,
`command_parser`, `voice_input`, `latency_monitor`, `drone_bringup`, `finetune`). Faz 4'te
kendi fine-tune'lu modelimiz eğitildi ve ölçüldü ([finetune/README.md](finetune/README.md)).
Faz 5'te harita komutları eklendi: yeni `map_tools` paketi, Faz 0–4 fonksiyonlarına dokunmadan
([map_tools/README.md](ros2_ws/src/map_tools/README.md)). Faz 3'ün insan ses kayıtları sırada. Hangi görevin makinede doğrulanması gerektiği
[NOTLAR.md](NOTLAR.md)'de.

## Akış

```
mikrofon ─> stt_node (VAD + STT) ─/voice/stt (VoiceText: metin + t0, t1)─┐
                                                                        v
/voice/text (String) ──> command_parser ──/drone/command (CommandList)──> mission_executor ──/fmu/in/*──> PX4
                         normalize                                       safety (limitler)
                         acil kelime ("dur")                             durum makinesi (20 Hz)
                         hızlı yol (regex, <5 ms)                        <──/fmu/out/*── PX4
                         LLM (llama-server, JSON şema)  /drone/feedback <──
                                                         /latency/olcum (t0..t5) ──> latency_monitor ──> CSV
```

## Klasörler

```
scripts/                   kurulum, derleme, başlatma, LLM betikleri
docker/                    Dockerfile + docker-compose (sim, agent, llm, dev)
ros2_ws/src/
  drone_interfaces/        DroneCommand, CommandList, Feedback mesajları
  mission_executor/        px4_interface.py, safety.py, planlayici.py, geo.py, executor_node.py
  command_parser/          normalize.py, fast_path.py, schema.py, prompt.py, llm_client.py, parser_node.py
  voice_input/             vad.py, stt.py, stt_sozlugu.py, stt_node.py, kayit_al.py, stt_karsilastir.py,
                           sentetik_set.py, ses_testi.py
  latency_monitor/         monitor_node.py (CSV), ozet.py (ort / p50 / p95)
  drone_bringup/           launch/ + config/guvenlik.yaml, config/parser.yaml, config/parser_ft.yaml, config/harita.yaml
  map_tools/               Faz 5: osm.py, google_places.py, onbellek.py, yer_cozucu.py, harita_node.py, places_node.py
finetune/                  Faz 4: data_gen/ (veri üretimi), data/, train/ (LoRA), eval/ (ölçüm, sonuçlar)
                           Faz 5: data_gen/uret_harita.py -> data_faz5/, eval/olc_harita.py, eval/hf_sunucu.py
recordings/                cumleler.jsonl (okunacak 107 cümle), *.wav + etiketler.csv
araclar/sahte_sim/         ROS'suz uçtan uca test (sahte rclpy + basit araç modeli)
```

## Kurulum (Faz 0)

```bash
./scripts/kurulum_faz0.sh                 # ROS 2, Gazebo, PX4, XRCE Agent, ros2_ws
# ya da adım adım: ./scripts/kurulum_faz0.sh ros gazebo px4 agent workspace
./scripts/surumleri_yaz.sh >> NOTLAR.md   # çalışan sürümleri dondur
```

PX4 sürümünü ve px4_msgs dalını eşleştir: `PX4_VERSION=release/1.16 ./scripts/kurulum_faz0.sh px4 workspace`.
Alternatif: `docker compose -f docker/docker-compose.yml build`.

## Faz 1 — terminalden JSON ile uçuş

```bash
./scripts/hepsini_baslat.sh faz1          # tmux: PX4+Gazebo, Agent, executor
# başka terminalde:
ros2 run mission_executor konum_izleyici  # Görev 1.3: konum/durum
./scripts/komut_gonder.sh "{komut: 'kalk', metre: 10.0}"
./scripts/komut_gonder.sh "{komut: 'yuksel', metre: 50.0}"
./scripts/komut_gonder.sh "{komut: 'don', yon: 'sag', derece: 90.0}" "{komut: 'git_yon', yon: 'ileri', metre: 20.0}"
./scripts/komut_gonder.sh "{komut: 'dur'}"
ros2 topic pub --once /drone/emergency_stop std_msgs/msg/Empty
ros2 topic echo /drone/feedback
```

Limitler `ros2_ws/src/drone_bringup/config/guvenlik.yaml`'da.

## Faz 2 — yazılı Türkçe cümleyle uçuş

```bash
./scripts/llama_cpp_kur.sh && ./scripts/model_indir.sh   # Qwen3 0.6B / 1.7B, GGUF Q4_K_M
./scripts/hepsini_baslat.sh                              # + llama-server + parser
./scripts/llm_curl_test.sh "500 m yüksel"                # sunucu cevap veriyor mu
./scripts/metin_gonder.sh "önce 20 metre yüksel sonra kuzeye 50 metre git"

# Baseline (Görev 2.4): 50 cümlelik test setinde doğruluk ve gecikme
ros2 run command_parser degerlendir --etiket qwen3-0.6b --tablo NOTLAR_sonuclar.md
ros2 run command_parser degerlendir --etiket qwen3-0.6b --sadece-llm --tablo NOTLAR_sonuclar.md
```

`llama-server` kapalıysa parser yalnızca hızlı yolla çalışmaya devam eder.

## Faz 3 — konuşarak uçuş

```bash
./scripts/ses_kur.sh                      # PortAudio, faster-whisper, Silero VAD, sounddevice
./scripts/derle.sh

# 3.1 Test kayıtları (ROS gerekmez; her konuşmacı 107 cümle, kaldığı yerden devam eder)
ros2 run voice_input kayit_al --konusmaci atakan        # depo kökünde çalıştır
# ROS'suz bir bilgisayarda (pip: numpy sounddevice):
PYTHONPATH=ros2_ws/src/voice_input:ros2_ws/src/command_parser python3 -m voice_input.kayit_al --konusmaci atakan

# 3.2 STT adaylarını ölç (ROS gerekmez) -> tablo + en sık yanlış duyulan kelimeler
ros2 run voice_input stt_karsilastir small:int8 medium:int8 --tablo NOTLAR_sonuclar.md --etiket "CPU 4c"
ros2 run voice_input stt_karsilastir large-v3-turbo:float16@cuda --llm http://127.0.0.1:8080
# Drone sözlüğünün etkisi (DRONE_SOZLUGU.txt): eski / yeni / sözlüksüz ya da kendi .txt dosyan
ros2 run voice_input stt_karsilastir small:int8 --sozluk yok --sozluk eski --sozluk yeni

# 3.3 / 3.4 Mikrofonla uç (stt_node, all.launch.py içinde)
./scripts/hepsini_baslat.sh
ros2 topic echo /voice/stt                # "on metre yüksel" -> metin + zaman damgaları

# 3.4 Kayıtlı 100+ dosyayla uçtan uca doğruluk (drone uçmaz)
ros2 launch drone_bringup ses_test.launch.py
ros2 run voice_input ses_testi --etiket "small int8 + qwen3-1.7b" --tablo NOTLAR_sonuclar.md

# 3.5 Aşama aşama gecikme (latency_monitor her komutu ~/llm_drone_gecikme/*.csv'ye yazar)
ros2 launch drone_bringup all.launch.py stt_mod:=ikisi   # yürütücü açık: t4, t5 de ölçülür
ros2 run voice_input ses_testi --ara 3
ros2 run latency_monitor ozet ~/llm_drone_gecikme/gecikme_*.csv --tablo NOTLAR_sonuclar.md
```

STT / VAD ayarları `ros2_ws/src/drone_bringup/config/ses.yaml`'da.

## Faz 4 — kendi fine-tune'lu modelin

Ayrıntı, kararlar ve sonuçlar: [finetune/README.md](finetune/README.md).

```bash
pip install torch transformers peft accelerate
python3 -m finetune.data_gen.uret --ek-veri finetune/data/stt_ciktilari.jsonl   # veri (git'te de var)
python3 -m finetune.train.egit                     # LoRA, Qwen3 0.6B (GPU'da dakikalar, CPU'da ~2 saat)
finetune/train/disa_aktar.sh drone-0.6b            # -> finetune/models/drone-0.6b/*.gguf
FT=1 ./scripts/hepsini_baslat.sh                   # fine-tune'lu model + kısa prompt (parser_ft.yaml)
```

## Faz 5 — harita komutları

Ayrıntı, kurallar ve KONTROL komutları: [ros2_ws/src/map_tools/README.md](ros2_ws/src/map_tools/README.md).

```
/voice/text -> harita_parser_node -/drone/command-> harita_node -/drone/command_harita-> mission_executor
                                                    (yakin_yere_git / yere_git -> irtifaya_cik 30 m + git_koordinat)
```

```bash
./scripts/derle.sh
ros2 launch drone_bringup harita.launch.py              # ya da: FT=1 ./scripts/harita_baslat.sh
./scripts/metin_gonder.sh "en yakın hastaneye git"
ros2 service call /map/find_nearest drone_interfaces/srv/FindNearest "{tur: hastane, enlem: 39.9208, boylam: 32.8541}"
python3 araclar/sahte_sim/sim_harita.py                 # ROS'suz uçtan uca (sahte harita)
```

## Testler (ROS gerektirmez)

```bash
pip install pytest requests
./scripts/testleri_calistir.sh
```

## Mobil uygulama (telsiz köprüsü)

Telefon, `ros2_ws/src/mobile_bridge` köprüsüne bağlanır (port 8765, token'lı):

```bash
ros2 launch mobile_bridge telsiz.launch.py
```

Kurulum ve protokol: [mobil/BACKEND_BAGLANTISI.md](mobil/BACKEND_BAGLANTISI.md).
Ankara simülasyon dünyası: `./simulasyon/gazebo_ankara.sh`.
