#!/usr/bin/env bash
# ==============================================================================
# gazebo_ankara.sh — PX4 SITL + Gazebo'yu Ankara konumlu dünya ile başlatır.
# ==============================================================================
# Neden bu betik? PX4 v1.15'te Gazebo dünyaları yalnızca
# PX4-Autopilot/Tools/simulation/gz/worlds/ içinden aranır (gz_env.sh PX4_GZ_WORLDS'ü
# sabitler) ve PX4_HOME_LAT/LON Gazebo'yu ETKİLEMEZ (yalnızca SIH). PX4-Autopilot/
# git'te takip edilmediği için dünyanın aslı simulasyon/worlds/ankara.sdf'te tutulur,
# buradan sembolik bağla PX4'e verilir.
#
# Kullanım:  ./simulasyon/gazebo_ankara.sh            (GUI ile)
#            HEADLESS=1 ./simulasyon/gazebo_ankara.sh  (GUI'siz)
# ==============================================================================
set -euo pipefail

KOK="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PX4_DIZIN="$KOK/PX4-Autopilot"
KAYNAK="$KOK/simulasyon/worlds/ankara.sdf"
HEDEF="$PX4_DIZIN/Tools/simulation/gz/worlds/ankara.sdf"

if [ ! -d "$PX4_DIZIN" ]; then
    echo "❌ PX4-Autopilot bulunamadı: $PX4_DIZIN"; exit 1
fi

# Bağ yoksa ya da başka yeri gösteriyorsa yeniden kur (gerçek bir dosyanın üstüne yazma).
if [ -e "$HEDEF" ] && [ ! -L "$HEDEF" ]; then
    echo "❌ $HEDEF bir sembolik bağ değil, gerçek dosya. Elle kontrol edip silin."; exit 1
fi
ln -sfn "$KAYNAK" "$HEDEF"
echo "✅ Dünya: $HEDEF -> $KAYNAK"

cd "$PX4_DIZIN"
PX4_GZ_WORLD=ankara exec make px4_sitl gz_x500
