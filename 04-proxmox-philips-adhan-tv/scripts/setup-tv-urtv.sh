#!/usr/bin/env bash
# Reproducible ADB setup, UrTV configuration, and safe reversible debloat
# for Philips Android TV (QM163E / Android 8.0, 1.34 GB RAM).
#
# Usage:
#   TV_IP=192.168.0.100:5555 bash scripts/setup-tv-urtv.sh

set -euo pipefail

TV_IP="${TV_IP:-192.168.0.100:5555}"

echo "[1/5] Connecting to Philips TV at ${TV_IP}..."
adb connect "${TV_IP}" >/dev/null || true

echo "[2/5] Applying display density and fast animation scales..."
adb -s "${TV_IP}" shell wm density 320
adb -s "${TV_IP}" shell settings put global window_animation_scale 0.5
adb -s "${TV_IP}" shell settings put global transition_animation_scale 0.5
adb -s "${TV_IP}" shell settings put global animator_duration_scale 0.5
adb -s "${TV_IP}" shell settings put secure screensaver_enabled 0

echo "[3/5] Applying UrTV home layout & full-adhan preferences..."
# Two-card single-row layout (prayers + verse) prevents automatic font shrinking,
# large clock, and background dimming for crisp Arabic readability.
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.screensaver/.SaverReceiver -a sa.urtv.screensaver.SET --es home_panel prayers,verse --es clocksize large --es walldim 35 --es cleartext on"
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.home/.DockReceiver -a sa.urtv.home.SET_DOCK --es dock org.jellyfin.androidtv,org.smarttube.stable,com.netflix.ninja,com.amazon.amazonvideo.livingroom,com.android.vending"

# Enable automatic full Adhan in UrTV (disable short 1-min cutoff and takbir-only mode)
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.home/.tilawah.MusicReceiver -a sa.urtv.home.ADHAN_ON"
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.home/.tilawah.MusicReceiver -a sa.urtv.home.ADHAN_SHORT --ez on false"
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.home/.tilawah.MusicReceiver -a sa.urtv.home.ADHAN_TAKBIR --ez on false"
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.home/.tilawah.MusicReceiver -a sa.urtv.home.ADHAN_STOPKEY --ez on true"
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.home/.tilawah.MusicReceiver -a sa.urtv.home.ADHAN_SAVERAT --ez on true"
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.home/.tilawah.MusicReceiver -a sa.urtv.home.ADHAN_NOTICE --ez on true"
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.home/.tilawah.MusicReceiver -a sa.urtv.home.ADHAN_VOLUME --ei percent 40"

echo "[4/5] Applying safe, reversible debloat (disabled for user 0)..."
DISABLED_PACKAGES=(
  "com.google.android.tvlauncher"
  "com.google.android.tvrecommendations"
  "com.google.android.tv.bugreportsender"
  "com.google.android.tvtutorials"
  "com.google.android.videos"
  "com.google.android.music"
  "com.google.android.play.games"
  "com.google.android.feedback"
  "com.google.android.onetimeinitializer"
  "com.google.android.sss"
  "com.android.providers.calendar"
  "com.android.inputmethod.pinyin"
  "com.android.printspooler"
  "com.android.printservice.recommendation"
  "com.android.calculator2"
  "jp.co.omronsoft.openwnn"
  "com.gameloft.android.HEP.GloftANHP"
  "org.droidtv.candeebug"
  "org.droidtv.demome"
  "org.droidtv.tv.frameworklogger"
  "org.droidtv.twittershare"
  "org.droidtv.nettvrecommender"
  "org.droidtv.nettvapps"
  "org.droidtv.nettv.market"
  "org.droidtv.nettvregistration"
  "org.droidtv.gel"
  "org.droidtv.dropboxprovider"
  "org.droidtv.usagelogger"
  "org.droidtv.sticker"
)

for pkg in "${DISABLED_PACKAGES[@]}"; do
  adb -s "${TV_IP}" shell pm disable-user --user 0 "${pkg}" || true
done

# Optional: hide stock YouTube when SmartTube (org.smarttube.stable) is installed
# adb -s "${TV_IP}" shell pm uninstall -k --user 0 com.google.android.youtube.tv

echo "[5/5] Reloading UrTV home and verifying state..."
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.home/.tilawah.MusicReceiver -a sa.urtv.home.ADHAN_RESCHEDULE"
adb -s "${TV_IP}" shell "am broadcast -f 0x01000000 -n sa.urtv.home/.tilawah.MusicReceiver -a sa.urtv.home.GET_PLAYER"

# --- Rollback Reference ---
# Re-enable any disabled package:
#   adb -s "$TV_IP" shell pm enable <package>
# Restore stock YouTube:
#   adb -s "$TV_IP" shell cmd package install-existing com.google.android.youtube.tv
