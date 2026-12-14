# Proxmox + Philips Android TV (`Adhan-TV` & `UrTV`)

Automated **Adhan wake-up, Mawaqit prayer-time sync, UrTV interface tuning, and smart sleep** stack running in a lightweight Debian LXC container on **Proxmox VE**, paired with a **Philips Android TV (`QM163E` / Android 8.0)**.

---

## Architecture

| Component | Role |
|---|---|
| **Proxmox LXC (`adhan-tv`)** | FastAPI web panel & background scheduler (`app.py`, `tv_controller.py`, `prayers.py`, `artwork.py`) on port `8080` |
| **Prayer Time Sources** | Live **Mawaqit** mosque scraper (`mawaqit_slug`) with **AlAdhan** coordinate/city fallback |
| **UrTV Daily Sync** | Computes per-prayer minute offsets (`prayeradj`) against UrTV's built-in calculation and safely reloads the `UrTV` WebView once a day |
| **Smart Wake & Sleep** | Sends `Wake-on-LAN` (`Wi-Fi` + `LAN`) `wake_before_seconds` before Adhan (default `300s` / 5 min), exits Philips `HDMI` (`org.droidtv.zapster`) into `UrTV`, waits for the full Adhan to finish, then sends `KEYCODE_SLEEP` after `post_adhan_wait_seconds` if the TV was idle |
| **Philips TV Optimization** | Reversible `pm disable-user` debloat, `0.5x` animations, `SmartTube`, updated `Android System WebView`, and two-card `UrTV` layout (`prayers,verse`) |

---

## Container Specifications (Proxmox LXC)

- **OS:** Debian LXC (unprivileged, `nesting=1`, `onboot=1`)
- **Resources:** `1 vCPU`, `512 MB RAM`, `256 MB Swap`, `4 GB` rootfs
- **Runtime Path:** `/opt/adhan-tv`
- **Required System Packages:** `python3`, `python3-venv`, `adb` (`android-tools-adb`)

---

## Installation on Proxmox LXC

```bash
apt update && apt install -y python3 python3-venv adb

mkdir -p /opt/adhan-tv/media
# Copy contents of adhan-tv/ into /opt/adhan-tv/

python3 -m venv /opt/adhan-tv/venv
/opt/adhan-tv/venv/bin/pip install --upgrade pip
/opt/adhan-tv/venv/bin/pip install -r /opt/adhan-tv/requirements.txt

cp /opt/adhan-tv/config.example.json /opt/adhan-tv/config.json
# Edit /opt/adhan-tv/config.json with your TV IPs, MACs, and mosque slug (or configure via Web UI)

cp /opt/adhan-tv/adhan-tv.service /etc/systemd/system/adhan-tv.service
systemctl daemon-reload
systemctl enable --now adhan-tv
systemctl status adhan-tv
```

Access the Arabic Web Dashboard at: `http://<container-ip>:8080` (or via local DNS such as `http://adhan.lan:8080`).

---

## Configuration (`config.json` / Web UI)

| Field | Example | Purpose |
|---|---|---|
| `tv_ip` / `tv_fallback_ip` | `192.168.0.100` / `192.168.0.101` | Primary (Wi-Fi) and fallback (LAN) TV IPs |
| `tv_mac` / `tv_wifi_mac` | `AA:BB:CC:DD:EE:01` / `AA:BB:CC:DD:EE:02` | Wired & Wi-Fi MACs for `Wake-on-LAN` |
| `wake_before_seconds` | `300` | Seconds before prayer time to wake the TV (`max_pre_wait` adapts automatically up to `1800s`) |
| `post_adhan_wait_seconds` | `30` | Idle delay after Adhan ends before sending `KEYCODE_SLEEP` |
| `play_adhan_audio` | `false` | `false` = wake/sleep TV while `UrTV` plays full Adhan; `true` = stream local MP3/MP4 via Chromecast (`media/adhan.mp3`, `media/adhan_fajr.mp3`) |
| `source` / `mawaqit_slug` | `mawaqit` / `your-mosque-slug` | Mosque schedule from Mawaqit |

> **Note on Audio Files:** `adhan.mp3` and `adhan_fajr.mp3` are excluded from Git by `.gitignore`. Upload them directly through the Web UI (`/api/upload-adhan`) if you enable Chromecast mode.

---

## Philips TV & UrTV Setup

1. Enable **Developer Options → Network / USB Debugging** on the Philips TV and authorize the ADB key from the LXC container (`/api/test/adb-pair`).
2. Update **Android System WebView** from Google Play so `UrTV` (`4.3.8`) renders its cards cleanly on Android 8.0.
3. Run the reproducible TV script from the container (or any host with ADB):

```bash
TV_IP=192.168.0.100:5555 bash scripts/setup-tv-urtv.sh
```

This script applies:
- `0.5x` animation scales and `wm density 320`
- Single-row 2-card `UrTV` home layout (`home_panel: prayers,verse`, `clocksize: large`)
- Full Adhan playback (`adhan_short=off`, `adhan_takbir=off`)
- Safe, reversible `pm disable-user --user 0` bloatware cleanup and `UrTV` dock ordering (`Jellyfin`, `SmartTube`, `Netflix`, `Prime Video`, `Play Store`)

---

## Useful Diagnostics & API Endpoints

- **Live status & UrTV sync state:** `GET http://<container-ip>:8080/api/status`
- **Trigger manual Mawaqit → UrTV sync:** `POST http://<container-ip>:8080/api/urtv/sync`
- **Check UrTV player state directly:**
  ```bash
  adb -s 192.168.0.100:5555 shell am broadcast -f 0x01000000 -n sa.urtv.home/.tilawah.MusicReceiver -a sa.urtv.home.GET_PLAYER
  ```
- **Check service logs:**
  ```bash
  journalctl -u adhan-tv -n 80 --no-pager
  ```
