# 🚁 Otonom Ses ve LLM Kontrollü İHA Sistemi

Bu proje, sesli komutlar ve Büyük Dil Modelleri (LLM) aracılığıyla PX4 Autopilot ve ROS 2 tabanlı otonom insansız hava araçlarının (İHA / Multirotor) görev planlamasını ve güvenli kontrolünü gerçekleştiren iki katmanlı bir otonom uçuş kontrol sistemidir.

---

## 📌 Proje Durumu: FAZ 1 Tamamlandı ✅

Faz 1 kapsamında deterministik robotik kontrol, donanım soyutlama (HAL), emniyet filtreleri ve Offboard kontrol döngüsü canlı Gazebo Harmonic simülasyonunda test edilmiş ve doğrulanmıştır.

### Mimari Bileşenler

```
[Kullanıcı / LLM / Terminal]
            │ (CommandList.msg / DroneCommand.msg)
            ▼
   [/drone/command Topic]
            │
            ▼
┌────────────────────────────────────────────────────────┐
│             mission_executor (ROS 2 Düğümü)            │
│                                                        │
│  1. Fast-Path Bypass: Acil Durdurma (<0.25 ms kesme)   │
│  2. Safety Layer (safety.py):                          │
│     - İrtifa tavanı (maks 50m, min 0.5m)               │
│     - Yere çarpma önleme kümülatif simülasyonu         │
│     - Dinamik hız limitleri (0.5 - 12.0 m/s)           │
│  3. 20 Hz Offboard Döngüsü (executor_node.py):         │
│     - Heartbeat / Trajectory Setpoint yayını           │
│     - FIFO görev kuyruğu ve durum makinesi (FSM)       │
│     - Görev bitimi otomatik hız sıfırlama              │
│  4. Donanım Soyutlama Katmanı (px4_interface.py):      │
│     - Gövde ekseninden Dünya NED eksenine dönüşüm      │
│     - MAVLink VehicleCommand & Setpoint paketleme      │
│                                                        │
│  [Publisher] /drone/feedback  (Anlık durum bildirim)   │
└──────────────────────────┬─────────────────────────────┘
                           │ (DDS / UDP 8888)
                           ▼
                  [MicroXRCEAgent]
                           │
                           ▼
              [PX4 Autopilot / Gazebo SITL]
```

---

## 📂 Dizin Yapısı

* **`ros2_ws/src/drone_interfaces/`**: Özel ROS 2 mesaj tipleri:
  * `DroneCommand.msg`: Tekil komut (komut türü, metre, yön, derece, enlem, boylam, hız).
  * `CommandList.msg`: Çok adımlı sıralı komut listesi ve kuyruk ekleme bayrağı.
  * `Feedback.msg`: Dronun operatöre veya LLM'e döndüğü durum ve açıklama mesajı.
* **`ros2_ws/src/mission_executor/`**: Ana görev icra ve emniyet paketi:
  * `executor_node.py`: 20 Hz Offboard yürütücü ve durum makinesi.
  * `safety.py`: Havacılık ve fiziksel limit güvenlik doğrulayıcısı.
  * `px4_interface.py`: PX4 uORB ve ROS 2 (uXRCE-DDS) sürücüsü.
  * `drone_bringup.launch.py`: Sistemi tek komutla ayağa kaldıran ROS 2 Launch dosyası.
* **`ros2_ws/src/px4_msgs/`**: PX4 v1.15.0 uyumlu uORB mesaj tanımları.
* **`test_drone_logic.py`**: Tüm görev ve güvenlik mantığını bağımsız test eden simülasyon testi.

---

## 🚀 Kurulum ve Çalıştırma

### 1. Çalışma Alanını Derleme
```bash
cd ros2_ws
colcon build --symlink-install --packages-select drone_interfaces mission_executor
source install/setup.bash
```

### 2. Canlı Simülasyonu Başlatma (4 Terminal)

* **Terminal 1 (PX4 & Gazebo):**
  ```bash
  cd PX4-Autopilot
  make px4_sitl gz_x500
  ```

* **Terminal 2 (MicroXRCEAgent Köprüsü):**
  ```bash
  MicroXRCEAgent udp4 -p 8888
  ```

* **Terminal 3 (Mission Executor):**
  ```bash
  cd ros2_ws && source install/setup.bash
  ros2 run mission_executor executor
  # VEYA Launch ile:
  # ros2 launch mission_executor drone_bringup.launch.py
  ```

* **Terminal 4 (Komut Örneği):**
  ```bash
  cd ros2_ws && source install/setup.bash
  ros2 topic pub --once /drone/command drone_interfaces/msg/CommandList "{
    kuyruga_ekle: false,
    adimlar: [
      {komut: 'kalk', metre: 3.0},
      {komut: 'git_yon', yon: 'ileri', metre: 15.0, hiz: 6.94},
      {komut: 'in'}
    ]
  }"
  ```

---

## 🔮 Sıradaki Aşama: FAZ 2 (LLM & Ses Kontrolü)
* Mikrofon / Whisper STT ses tanıma katmanı.
* LLM Function Calling ile serbest metinden `CommandList` JSON üretimi.
* `llm_commander_node` köprüsü ile iki yönlü canlı sesli kontrol.
