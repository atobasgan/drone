#!/usr/bin/env bash
# ROS gerektirmeyen birim testleri (safety, geo, normalize, hizli yol, sema, LLM istemcisi,
# VAD, gecikme olcumu).
set -euo pipefail
kok="$(cd "$(dirname "$0")/.." && pwd)"
for paket in command_parser voice_input latency_monitor; do
  echo "=== $paket ==="
  (cd "$kok/ros2_ws/src/$paket" && python3 -m pytest -q "$@")
done
echo "=== gorev yurutucu + guvenlik (ROS'suz) ==="
python3 "$kok/test_drone_logic.py"
