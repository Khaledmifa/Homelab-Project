import logging
import re
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

import pychromecast
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger("adhan-tv")

MEDIA_DIR = Path("/opt/adhan-tv/media")
_sequence_lock = threading.Lock()
_wake_lock = threading.Lock()
_cast_lock = threading.Lock()
_active_cast: Optional[Any] = None
_active_cast_stop: Optional[threading.Event] = None
_urtv_ui_needs_reload = False

IGNORE_ACTIVE_PACKAGES = (
    "com.google.android.tvlauncher",
    "com.google.android.leanbacklauncher",
    "sa.urtv.home",
    "sa.urtv.screensaver",
    "com.google.android.apps.mediashell",
    "com.android.dreams.basic",
    "com.android.systemui",
    "org.droidtv.leanbackcustomizer",
    "org.droidtv.zapster",
    "org.droidtv.DummyWakeUpActivity",
    "org.droidtv.playtv",
    "org.droidtv.screensaver",
    "org.droidtv.tvserver",
    "org.droidtv.smarttvhome",
)


def get_container_ip(peer_ip: str = "192.168.0.1") -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((peer_ip, 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def is_tcp_open(host: str, port: int, timeout: float = 1.5) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, int(port)))
        return True
    except Exception:
        return False
    finally:
        sock.close()


def _run_adb(args: list[str], timeout: int = 10) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["adb", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        logger.warning("ADB command timed out after %ss: %s", timeout, " ".join(args))
        return subprocess.CompletedProcess(
            args=["adb", *args],
            returncode=124,
            stdout="",
            stderr="ADB timeout",
        )


def _reconnect_adb(target: str) -> bool:
    _run_adb(["disconnect", target], timeout=3)
    _run_adb(["connect", target], timeout=4)
    devs = _run_adb(["devices"], timeout=3)
    for line in devs.stdout.splitlines():
        if line.startswith(target):
            parts = line.split()
            return len(parts) > 1 and parts[1] == "device"
    return False


def _run_adb_shell(target: str, shell_args: list[str], timeout: int = 4) -> subprocess.CompletedProcess:
    res = _run_adb(["-s", target, "shell", *shell_args], timeout=timeout)
    err_lower = (res.stderr or "").lower()
    if res.returncode == 124 or any(tok in err_lower for tok in ("device offline", "closed", "not found")):
        logger.info("Refreshing stale ADB socket for %s before retrying %s", target, " ".join(shell_args[:2]))
        if _reconnect_adb(target):
            res = _run_adb(["-s", target, "shell", *shell_args], timeout=timeout)
    return res


def ensure_adb_connected(tv_ip: str, adb_port: int = 5555) -> Dict[str, Any]:
    target = f"{tv_ip}:{adb_port}"
    if not is_tcp_open(tv_ip, adb_port, timeout=2.0):
        return {"reachable": False, "authorized": False, "output": "ADB port closed/unreachable"}

    conn = _run_adb(["connect", target], timeout=8)
    devs = _run_adb(["devices"], timeout=6)
    authorized = False
    state = "unknown"
    for line in devs.stdout.splitlines():
        if line.startswith(target):
            parts = line.split()
            state = parts[1] if len(parts) > 1 else "unknown"
            authorized = state == "device"
            break
    return {
        "reachable": True,
        "authorized": authorized,
        "state": state,
        "output": (conn.stdout + " " + conn.stderr).strip(),
    }


def _check_jointspace_power(tv_ip: str) -> Optional[bool]:
    for scheme, port, path in (
        ("http", 1925, "/1/powerstate"),
        ("https", 1926, "/6/powerstate"),
    ):
        try:
            r = requests.get(
                f"{scheme}://{tv_ip}:{port}{path}",
                timeout=2.0,
                verify=False,
            )
            if r.status_code == 200:
                data = r.json()
                return str(data.get("powerstate", "")).lower() == "on"
        except Exception:
            continue
    return None


def _sleep_jointspace(tv_ip: str) -> bool:
    for scheme, port, path in (
        ("http", 1925, "/1/powerstate"),
        ("https", 1926, "/6/powerstate"),
    ):
        try:
            r = requests.post(
                f"{scheme}://{tv_ip}:{port}{path}",
                json={"powerstate": "Standby"},
                timeout=3.0,
                verify=False,
            )
            if r.status_code in (200, 204):
                return True
        except Exception:
            continue
    return False


def get_tv_ip(cfg: Dict[str, Any]) -> str:
    adb_port = int(cfg.get("tv_adb_port") or 5555)
    candidates = []
    for key in ("tv_ip", "tv_fallback_ip"):
        val = (cfg.get(key) or "").strip()
        if val and val not in candidates:
            candidates.append(val)
    for ip in candidates:
        if is_tcp_open(ip, 8009, timeout=1.0) or is_tcp_open(ip, adb_port, timeout=1.0):
            return ip
    return candidates[0] if candidates else "192.168.0.100"


def check_tv_in_use(cfg: Dict[str, Any]) -> Dict[str, Any]:
    tv_ip = get_tv_ip(cfg)
    adb_port = int(cfg.get("tv_adb_port") or 5555)
    target = f"{tv_ip}:{adb_port}"

    adb_info = ensure_adb_connected(tv_ip, adb_port)
    if adb_info["authorized"]:
        pwr = _run_adb(["-s", target, "shell", "dumpsys", "power"], timeout=8)
        win = _run_adb(["-s", target, "shell", "dumpsys", "window", "windows"], timeout=8)
        awake = "mWakefulness=Awake" in pwr.stdout
        display_on = "Display Power: state=ON" in pwr.stdout
        focus = ""
        for line in win.stdout.splitlines():
            if "mCurrentFocus=" in line:
                focus = line.strip()
                break
        return {
            "reachable": True,
            "in_use": bool(awake and display_on),
            "method": "adb",
            "adb_authorized": True,
            "current_focus": focus,
        }

    js_on = _check_jointspace_power(tv_ip)
    if js_on is not None:
        return {
            "reachable": True,
            "in_use": js_on,
            "method": "jointspace",
            "adb_authorized": False,
            "current_focus": "",
        }

    cast_open = is_tcp_open(tv_ip, 8009, timeout=1.5)
    return {
        "reachable": cast_open or adb_info["reachable"],
        "in_use": False,
        "method": "tcp-fallback",
        "adb_authorized": False,
        "current_focus": "",
    }


def _get_power_state(target: str) -> Dict[str, Any]:
    pwr = _run_adb_shell(target, ["dumpsys", "power"], timeout=4)
    wakefulness = ""
    for line in pwr.stdout.splitlines():
        if "mWakefulness=" in line:
            wakefulness = line.strip()
            break
    ua_match = re.search(r"mLastUserActivityTime=(\d+)", pwr.stdout)
    last_user_activity = int(ua_match.group(1)) if ua_match else None
    awake = "mWakefulness=Awake" in pwr.stdout
    display_on = "Display Power: state=ON" in pwr.stdout
    return {
        "awake": awake,
        "display_on": display_on,
        "wakefulness": wakefulness,
        "last_user_activity": last_user_activity,
    }


def _get_current_focus(target: str) -> str:
    win = _run_adb_shell(target, ["dumpsys", "window", "windows"], timeout=4)
    for line in win.stdout.splitlines():
        if "mCurrentFocus=" in line:
            return line.strip()
    return ""


def _reschedule_urtv_adhan(target: str) -> None:
    _run_adb_shell(
        target,
        [
            "am",
            "broadcast",
            "-f",
            "0x01000000",
            "-n",
            "sa.urtv.home/.tilawah.MusicReceiver",
            "-a",
            "sa.urtv.home.ADHAN_RESCHEDULE",
        ],
        timeout=6,
    )


def _restart_urtv_home(target: str, sleep_after_start: float = 2.5) -> None:
    """Restart sa.urtv.home so MainActivity WebView reloads updated ConfigProvider prayerAdj."""
    global _urtv_ui_needs_reload
    logger.info("Reloading UrTV home screen WebView via clean restart")
    _run_adb_shell(target, ["am", "force-stop", "sa.urtv.home"], timeout=5)
    time.sleep(1.0)
    _run_adb_shell(target, ["am", "start", "-n", "sa.urtv.home/.MainActivity"], timeout=5)
    time.sleep(sleep_after_start)
    _reschedule_urtv_adhan(target)
    _urtv_ui_needs_reload = False


def _reload_urtv_home_if_safe(target: str) -> bool:
    """Reload UrTV MainActivity only when TV is awake and UrTV Home is in foreground."""
    global _urtv_ui_needs_reload
    pwr = _get_power_state(target)
    focus = _get_current_focus(target)
    if pwr.get("display_on") and pwr.get("awake") and "sa.urtv.home/sa.urtv.home.MainActivity" in focus:
        _restart_urtv_home(target)
        return True
    _urtv_ui_needs_reload = True
    logger.info(
        "Deferred UrTV home UI reload (awake=%s, display_on=%s, focus=%s)",
        pwr.get("awake"),
        pwr.get("display_on"),
        focus or "unknown",
    )
    return False


def bring_urtv_to_foreground(target: str, attempts: int = 4) -> Dict[str, Any]:
    focus = _get_current_focus(target)
    for idx in range(attempts):
        if "sa.urtv.home" not in focus:
            logger.info(
                "Bringing UrTV to foreground (attempt %d/%d, current=%s)",
                idx + 1,
                attempts,
                focus or "unknown",
            )
            _run_adb_shell(target, ["input", "keyevent", "KEYCODE_HOME"], timeout=4)
            time.sleep(0.6)
            _run_adb_shell(
                target,
                [
                    "am",
                    "start",
                    "-a",
                    "android.intent.action.MAIN",
                    "-c",
                    "android.intent.category.HOME",
                    "-n",
                    "sa.urtv.home/.MainActivity",
                    "-f",
                    "0x10200000",
                ],
                timeout=4,
            )
            time.sleep(1.5)
            focus = _get_current_focus(target)
        if "sa.urtv.home" in focus:
            # Verify briefly that Philips zapster / HDMI does not reclaim focus right after wake
            time.sleep(2.0)
            focus = _get_current_focus(target)
            if "sa.urtv.home" in focus:
                if _urtv_ui_needs_reload:
                    _restart_urtv_home(target)
                    focus = _get_current_focus(target)
                logger.info("UrTV confirmed in foreground: %s", focus)
                return {"on_urtv": True, "focus": focus}
    logger.warning("UrTV foreground not confirmed after %d attempts (focus=%s)", attempts, focus)
    return {"on_urtv": "sa.urtv.home" in focus, "focus": focus}


def send_wol(macs: Any, subnet_broadcast: str = "192.168.0.255", rounds: int = 1) -> list[str]:
    if isinstance(macs, str):
        raw_list = [macs]
    else:
        raw_list = list(macs or [])

    unique_macs: list[str] = []
    seen: set[str] = set()
    packets: list[bytes] = []
    for m in raw_list:
        val = (m or "").strip()
        if not val:
            continue
        clean = val.replace(":", "").replace("-", "").replace(".", "")
        if len(clean) != 12:
            raise ValueError(f"Invalid MAC address: {m}")
        norm = clean.lower()
        if norm in seen:
            continue
        seen.add(norm)
        unique_macs.append(val)
        packets.append(b"\xff" * 6 + bytes.fromhex(clean) * 16)

    num_rounds = max(1, int(rounds))
    for idx in range(num_rounds):
        for packet in packets:
            for target_bcast in ("255.255.255.255", subnet_broadcast):
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    sock.sendto(packet, (target_bcast, 9))
                    sock.sendto(packet, (target_bcast, 7))
                finally:
                    sock.close()
        if idx < num_rounds - 1:
            time.sleep(0.4)
    return unique_macs


def wake_tv(cfg: Dict[str, Any], wait_seconds: int = 25) -> Dict[str, Any]:
    if not _wake_lock.acquire(blocking=False):
        return {"ok": False, "busy": True, "reason": "عملية إيقاظ أخرى قيد التنفيذ حالياً"}

    try:
        adb_port = int(cfg.get("tv_adb_port") or 5555)
        candidates = []
        for key in ("tv_ip", "tv_fallback_ip"):
            val = (cfg.get(key) or "").strip()
            if val and val not in candidates:
                candidates.append(val)

        macs = [m for m in (cfg.get("tv_wifi_mac"), cfg.get("tv_mac")) if (m or "").strip()]
        logger.info("Sending instant WoL burst to %s (MACs=%s)", candidates, macs)
        sent_macs = send_wol(macs, rounds=1)

        deadline = time.time() + wait_seconds
        active_ip = candidates[0] if candidates else "192.168.0.100"
        cast_open = False
        adb_open = False
        last_wol = time.time()
        while time.time() < deadline:
            found = False
            for ip in candidates:
                a_open = is_tcp_open(ip, adb_port, timeout=0.8)
                c_open = is_tcp_open(ip, 8009, timeout=0.8)
                if a_open or c_open:
                    active_ip = ip
                    adb_open = a_open
                    cast_open = c_open
                    found = True
                    break
            if found:
                break
            now_ts = time.time()
            if now_ts - last_wol >= 2.0:
                send_wol(macs, rounds=1)
                last_wol = now_ts
            time.sleep(0.6)

        target = f"{active_ip}:{adb_port}"
        adb_info = ensure_adb_connected(active_ip, adb_port)
        adb_auth = bool(adb_info.get("authorized"))
        pwr_state = {"awake": False, "display_on": False, "wakefulness": ""}

        if adb_auth:
            # Send idempotent KEYCODE_WAKEUP directly without wasting a slow prior dumpsys power call
            _run_adb_shell(target, ["input", "keyevent", "KEYCODE_WAKEUP"], timeout=4)
            time.sleep(1.2)
            pwr_state = _get_power_state(target)
            if not pwr_state["display_on"]:
                _run_adb_shell(target, ["input", "keyevent", "KEYCODE_POWER"], timeout=4)
                time.sleep(1.5)
                pwr_state = _get_power_state(target)

        if not pwr_state["display_on"] and is_tcp_open(active_ip, 8009, timeout=1.2):
            cast_open = True
            try:
                cast = pychromecast.get_chromecast_from_host((active_ip, 8009, None, None, "Living Room TV"))
                cast.wait(timeout=8)
                cast.start_app("CC1AD845")
                time.sleep(1.8)
                cast.disconnect()
            except Exception as exc:
                logger.warning("Cast wake launch warning: %s", exc)
            if not adb_auth:
                adb_info = ensure_adb_connected(active_ip, adb_port)
                adb_auth = bool(adb_info.get("authorized"))
            if adb_auth:
                pwr_state = _get_power_state(target)

        urtv_res: Dict[str, Any] = {"on_urtv": False, "focus": ""}
        if adb_auth and pwr_state.get("display_on"):
            time.sleep(1.0)
            urtv_res = bring_urtv_to_foreground(target)
            time.sleep(0.5)

        ok = bool(pwr_state["display_on"] or (cast_open and not adb_auth))
        res = {
            "ok": ok,
            "active_ip": active_ip,
            "display_on": bool(pwr_state["display_on"]),
            "wakefulness": pwr_state["wakefulness"],
            "wol_macs": sent_macs,
            "adb_authorized": adb_auth,
            "cast_open": cast_open,
            "urtv_home": urtv_res,
        }
        logger.info("Wake sequence finished: %s", res)
        return res
    finally:
        _wake_lock.release()


def get_adhan_media_info(prayer_en: str = "Dhuhr") -> Dict[str, Any]:
    if (prayer_en or "").strip().lower() == "fajr":
        fajr_mp4 = MEDIA_DIR / "adhan_fajr.mp4"
        fajr_mp3 = MEDIA_DIR / "adhan_fajr.mp3"
        if fajr_mp4.exists() and fajr_mp4.stat().st_size > 10000:
            return {"filename": "adhan_fajr.mp4", "mime": "video/mp4", "size": fajr_mp4.stat().st_size}
        if fajr_mp3.exists() and fajr_mp3.stat().st_size > 10000:
            return {"filename": "adhan_fajr.mp3", "mime": "audio/mpeg", "size": fajr_mp3.stat().st_size}

    mp4_path = MEDIA_DIR / "adhan.mp4"
    mp3_path = MEDIA_DIR / "adhan.mp3"
    if mp4_path.exists() and mp4_path.stat().st_size > 10000:
        return {"filename": "adhan.mp4", "mime": "video/mp4", "size": mp4_path.stat().st_size}
    if mp3_path.exists() and mp3_path.stat().st_size > 10000:
        return {"filename": "adhan.mp3", "mime": "audio/mpeg", "size": mp3_path.stat().st_size}
    raise FileNotFoundError("لا يوجد ملف أذان (adhan.mp3 أو adhan.mp4) في /opt/adhan-tv/media/")


def _poll_cast_started(mc: Any, timeout_sec: int = 12) -> tuple[bool, str, str]:
    deadline = time.time() + timeout_sec
    last_state = ""
    last_reason = ""
    while time.time() < deadline:
        try:
            mc.update_status()
        except Exception:
            pass
        last_state = str(getattr(mc.status, "player_state", "") or "").upper()
        last_reason = str(getattr(mc.status, "idle_reason", "") or "")
        if last_state in ("PLAYING", "BUFFERING"):
            return True, last_state, last_reason
        if last_reason == "ERROR":
            return False, last_state, last_reason
        time.sleep(1.0)
    return False, last_state, last_reason


def _release_active_cast(quit_app: bool = False) -> bool:
    global _active_cast, _active_cast_stop
    with _cast_lock:
        cast = _active_cast
        stop_ev = _active_cast_stop
        _active_cast = None
        _active_cast_stop = None
    if stop_ev is not None:
        stop_ev.set()
    if cast is None:
        return False
    try:
        if quit_app:
            cast.quit_app()
            time.sleep(0.5)
    except Exception:
        pass
    try:
        cast.disconnect()
    except Exception:
        pass
    return True


def _keep_cast_alive_until_finished(
    cast: Any, mc: Any, stop_event: threading.Event
) -> None:
    global _active_cast, _active_cast_stop
    try:
        started_at = time.time()
        while not stop_event.is_set() and (time.time() - started_at < 360):
            if stop_event.wait(3.0):
                break
            try:
                mc.update_status()
            except Exception:
                pass
            cur_st = str(getattr(mc.status, "player_state", "") or "").upper()
            if cur_st == "IDLE":
                logger.info("Adhan Cast playback reached IDLE naturally; releasing sender.")
                break
    finally:
        with _cast_lock:
            is_owner = _active_cast is cast
            if is_owner:
                _active_cast = None
                _active_cast_stop = None
        if is_owner:
            try:
                cast.disconnect()
            except Exception:
                pass


def stop_adhan_on_tv(cfg: Dict[str, Any]) -> Dict[str, Any]:
    had_active = _release_active_cast(quit_app=True)
    tv_ip = get_tv_ip(cfg)
    if had_active:
        logger.info("Stopped active Adhan Cast playback on %s", tv_ip)
        return {"ok": True}
    if not is_tcp_open(tv_ip, 8009, timeout=1.5):
        return {"ok": False, "reason": "منفذ Cast (8009) غير متاح"}
    cast = pychromecast.get_chromecast_from_host((tv_ip, 8009, None, None, "Living Room TV"))
    try:
        cast.wait(timeout=10)
        cast.quit_app()
        logger.info("Stopped Adhan Cast playback on %s", tv_ip)
        return {"ok": True}
    finally:
        try:
            cast.disconnect()
        except Exception:
            pass


def play_adhan_on_tv(
    cfg: Dict[str, Any],
    prayer_en: str,
    prayer_ar: str,
    prayer_time: str,
    wait_finish: bool = True,
) -> Dict[str, Any]:
    global _active_cast, _active_cast_stop
    _release_active_cast(quit_app=False)

    tv_ip = get_tv_ip(cfg)
    media_info = get_adhan_media_info(prayer_en)
    container_ip = get_container_ip(tv_ip)
    media_url = f"http://{container_ip}:8080/media/{media_info['filename']}"
    cover_url = f"http://{container_ip}:8080/media/adhan-cover.png"

    logger.info("Casting %s to %s (%s)", media_url, tv_ip, prayer_en)
    cast = pychromecast.get_chromecast_from_host((tv_ip, 8009, None, None, "Living Room TV"))
    keep_connected = False
    stop_event = threading.Event()
    try:
        cast.wait(timeout=15)
        mc = cast.media_controller
        mc.play_media(
            media_url,
            media_info["mime"],
            title=f"أذان {prayer_ar} ({prayer_time})",
            thumb=cover_url,
            stream_type="BUFFERED",
        )
        mc.block_until_active(timeout=20)
        started, st, idle_reason = _poll_cast_started(mc, timeout_sec=12)
        logger.info("Cast initial poll: started=%s state=%s idle_reason=%s", started, st, idle_reason)

        if not started:
            logger.warning("Retrying Cast play_media without thumb (state=%s reason=%s)", st, idle_reason)
            mc.play_media(media_url, media_info["mime"], stream_type="BUFFERED")
            mc.block_until_active(timeout=15)
            started, st, idle_reason = _poll_cast_started(mc, timeout_sec=10)
            logger.info("Cast fallback poll: started=%s state=%s idle_reason=%s", started, st, idle_reason)

        if started:
            with _cast_lock:
                _active_cast = cast
                _active_cast_stop = stop_event
            if wait_finish:
                _keep_cast_alive_until_finished(cast, mc, stop_event)
            else:
                keep_connected = True
                threading.Thread(
                    target=_keep_cast_alive_until_finished,
                    args=(cast, mc, stop_event),
                    daemon=True,
                ).start()

        return {
            "ok": started,
            "player_state": st,
            "idle_reason": idle_reason,
            "filename": media_info["filename"],
            "media_url": media_url,
        }
    finally:
        if not keep_connected:
            with _cast_lock:
                if _active_cast is cast:
                    _active_cast = None
                    _active_cast_stop = None
            try:
                cast.disconnect()
            except Exception:
                pass


def _is_urtv_adhan_playing(state: Dict[str, str]) -> bool:
    return (
        state.get("playing") == "1" and state.get("source") == "adhan"
    ) or state.get("adhan_live") == "1"


def get_urtv_player_state(cfg: Dict[str, Any]) -> Dict[str, str]:
    tv_ip = get_tv_ip(cfg)
    adb_port = int(cfg.get("tv_adb_port") or 5555)
    if not is_tcp_open(tv_ip, adb_port, timeout=1.2):
        return {}
    adb_info = ensure_adb_connected(tv_ip, adb_port)
    if not adb_info.get("authorized"):
        return {}
    target = f"{tv_ip}:{adb_port}"
    res = _run_adb(
        [
            "-s",
            target,
            "shell",
            "am",
            "broadcast",
            "-f",
            "0x01000000",
            "-n",
            "sa.urtv.home/.tilawah.MusicReceiver",
            "-a",
            "sa.urtv.home.GET_PLAYER",
        ],
        timeout=6,
    )
    if res.returncode != 0:
        return {}
    m = re.search(r'data="([^"]*)"', res.stdout or "")
    if not m:
        return {}
    out: Dict[str, str] = {}
    for item in m.group(1).split("|"):
        if "=" in item:
            k, v = item.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def wait_for_urtv_adhan_to_finish(
    cfg: Dict[str, Any],
    target_dt: Optional[datetime] = None,
    max_wait_seconds: int = 360,
) -> Dict[str, Any]:
    if target_dt is not None:
        now = datetime.now(target_dt.tzinfo)
        diff = (target_dt - now).total_seconds()
        max_pre_wait = max(180, min(1800, int(cfg.get("wake_before_seconds") or 60) + 120))
        if 0 < diff <= max_pre_wait:
            logger.info("TV awake for UrTV Adhan; waiting %.1fs until %s", diff, target_dt.strftime("%H:%M"))
            time.sleep(diff)

    deadline = time.time() + max_wait_seconds
    wait_start_deadline = time.time() + 50
    started = False
    while time.time() < deadline:
        st = get_urtv_player_state(cfg)
        active = _is_urtv_adhan_playing(st)
        if active:
            if not started:
                logger.info("Detected active UrTV Adhan playback on TV.")
            started = True
        elif started:
            logger.info("UrTV Adhan playback finished on TV.")
            break
        elif time.time() >= wait_start_deadline:
            logger.info("No active UrTV Adhan detected within 50s; proceeding.")
            break
        time.sleep(4.0)

    return {"ok": True, "mode": "urtv_wake_only", "urtv_started": started}


URTV_PRAYER_ORDER = ("Fajr", "Dhuhr", "Asr", "Maghrib", "Isha")


def _hhmm_to_min(raw: str) -> int:
    hh, mm = map(int, str(raw).strip()[:5].split(":"))
    return hh * 60 + mm


def _fmt_adj(val: int) -> str:
    return f"+{val}" if val > 0 else str(val)


def _fetch_aladhan_base(
    date_dmy: str,
    lat: str,
    lon: str,
    tz_name: str,
    method_id: int,
) -> Dict[str, str]:
    resp = requests.get(
        f"https://api.aladhan.com/v1/timings/{date_dmy}",
        params={
            "latitude": lat,
            "longitude": lon,
            "method": method_id,
            "latitudeAdjustmentMethod": 3,
            "timezonestring": tz_name,
        },
        timeout=10,
    )
    resp.raise_for_status()
    timings = (resp.json().get("data") or {}).get("timings") or {}
    out: Dict[str, str] = {}
    for p in URTV_PRAYER_ORDER:
        val = str(timings.get(p) or "").strip()
        m = re.match(r"^(\d{1,2}:\d{2})", val)
        if not m:
            raise ValueError(f"Missing {p} in AlAdhan response: {val!r}")
        hh, mm = map(int, m.group(1).split(":"))
        out[p] = f"{hh:02d}:{mm:02d}"
    return out


def get_urtv_saver_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Read current UrTV SaverReceiver prayer config via ADB without waking a sleeping TV."""
    tv_ip = get_tv_ip(cfg)
    adb_port = int(cfg.get("tv_adb_port") or 5555)
    if not is_tcp_open(tv_ip, adb_port, timeout=1.5):
        return {"ok": False, "error": "TV unreachable via ADB"}
    adb_info = ensure_adb_connected(tv_ip, adb_port)
    if not adb_info.get("authorized"):
        return {"ok": False, "error": "TV ADB not authorized"}

    target = f"{tv_ip}:{adb_port}"
    res = _run_adb_shell(
        target,
        [
            "am",
            "broadcast",
            "-f",
            "0x01000000",
            "-n",
            "sa.urtv.screensaver/.SaverReceiver",
            "-a",
            "sa.urtv.screensaver.GET",
        ],
        timeout=6,
    )
    m = re.search(r'data="(.*)"\s*$', res.stdout or "", re.DOTALL)
    if not m:
        return {"ok": False, "error": f"No SaverReceiver GET data: {(res.stdout or res.stderr).strip()}"}

    raw_data = m.group(1)
    kv: Dict[str, str] = {}
    for line in raw_data.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip().lower()] = v.strip()

    city_val = kv.get("city", "")
    coords_m = re.search(r"\(([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\)", city_val)
    lat = coords_m.group(1) if coords_m else "49.23262"
    lon = coords_m.group(2) if coords_m else "7.00982"
    tz_name = kv.get("timezone") or cfg.get("timezone") or "Europe/Berlin"

    pm_raw = kv.get("prayermethod", "auto").strip()
    pm_m = re.match(r"^([A-Za-z0-9_-]+)", pm_raw)
    prayermethod = pm_m.group(1).lower() if pm_m else "auto"

    adj_raw = kv.get("prayeradj", "")
    prayeradj_on = adj_raw.lower().startswith("on")
    adj_map: Dict[str, int] = {}
    for p in URTV_PRAYER_ORDER:
        pm = re.search(rf"\b{p.lower()}=([+-]?\d+)", adj_raw, re.IGNORECASE)
        adj_map[p] = int(pm.group(1)) if pm else 0

    return {
        "ok": True,
        "tv_ip": tv_ip,
        "city": city_val,
        "lat": lat,
        "lon": lon,
        "timezone": tz_name,
        "prayermethod": prayermethod,
        "prayeradj_on": prayeradj_on,
        "prayeradj": adj_map,
    }


def _send_urtv_saver_adj(
    target: str,
    applied_adj: Dict[str, int],
    target_method: Optional[str] = None,
) -> tuple[bool, str]:
    cmd = [
        "am",
        "broadcast",
        "-f",
        "0x01000000",
        "-n",
        "sa.urtv.screensaver/.SaverReceiver",
        "-a",
        "sa.urtv.screensaver.SET",
        "--es",
        "prayeradj",
        "on",
        "--es",
        "adj_fajr",
        _fmt_adj(applied_adj["Fajr"]),
        "--es",
        "adj_dhuhr",
        _fmt_adj(applied_adj["Dhuhr"]),
        "--es",
        "adj_asr",
        _fmt_adj(applied_adj["Asr"]),
        "--es",
        "adj_maghrib",
        _fmt_adj(applied_adj["Maghrib"]),
        "--es",
        "adj_isha",
        _fmt_adj(applied_adj["Isha"]),
    ]
    if target_method:
        cmd.extend(["--es", "prayermethod", target_method])
    res = _run_adb_shell(target, cmd, timeout=8)
    out = (res.stdout or "") + " " + (res.stderr or "")
    has_err = (res.returncode != 0) or ("error:" in out.lower())
    return (not has_err), out.strip()


def sync_urtv_to_prayers(cfg: Dict[str, Any], prayers_data: Dict[str, Any]) -> Dict[str, Any]:
    """Align UrTV prayeradj offsets (without waking a sleeping TV) to match target mosque times."""
    target_times = prayers_data.get("times") or {}
    if not all(p in target_times for p in URTV_PRAYER_ORDER):
        return {"ok": False, "error": "Incomplete target prayer times"}

    tz_name = cfg.get("timezone") or "Europe/Berlin"
    date_str = str(prayers_data.get("date") or "").strip()
    try:
        dt_obj = datetime.strptime(date_str, "%Y-%m-%d") if date_str else datetime.now(ZoneInfo(tz_name))
    except ValueError:
        dt_obj = datetime.now(ZoneInfo(tz_name))
    date_str = dt_obj.strftime("%Y-%m-%d")
    date_dmy = dt_obj.strftime("%d-%m-%Y")

    saver_cfg = get_urtv_saver_config(cfg)
    if not saver_cfg.get("ok"):
        return {"ok": False, "error": saver_cfg.get("error") or "TV unreachable via ADB"}

    lat = saver_cfg["lat"]
    lon = saver_cfg["lon"]
    urtv_tz = saver_cfg["timezone"]
    current_method = saver_cfg["prayermethod"]

    try:
        base_3 = _fetch_aladhan_base(date_dmy, lat, lon, urtv_tz, method_id=3)
    except Exception as exc:
        return {"ok": False, "error": f"Failed fetching AlAdhan base timings: {exc}"}

    diffs_3 = {p: _hhmm_to_min(target_times[p]) - _hhmm_to_min(base_3[p]) for p in URTV_PRAYER_ORDER}
    target_method = "auto"
    chosen_base = base_3
    raw_diffs = diffs_3

    if not all(-20 <= d <= 20 for d in diffs_3.values()):
        try:
            base_10 = _fetch_aladhan_base(date_dmy, lat, lon, urtv_tz, method_id=10)
            diffs_10 = {p: _hhmm_to_min(target_times[p]) - _hhmm_to_min(base_10[p]) for p in URTV_PRAYER_ORDER}
            max_3 = max(abs(d) for d in diffs_3.values())
            max_10 = max(abs(d) for d in diffs_10.values())
            if max_10 < max_3:
                target_method = "10"
                chosen_base = base_10
                raw_diffs = diffs_10
        except Exception as exc:
            logger.warning("Fallback method 10 lookup failed: %s", exc)

    applied_adj = {p: max(-20, min(20, raw_diffs[p])) for p in URTV_PRAYER_ORDER}
    clamped = any(abs(raw_diffs[p]) > 20 for p in URTV_PRAYER_ORDER)
    current_adj = saver_cfg.get("prayeradj") or {}

    if (
        current_method == target_method
        and saver_cfg.get("prayeradj_on") is True
        and all(current_adj.get(p) == applied_adj[p] for p in URTV_PRAYER_ORDER)
    ):
        player_state = get_urtv_player_state(cfg)
        return {
            "ok": True,
            "changed": False,
            "synced_date": date_str,
            "method": target_method,
            "base_times": chosen_base,
            "target_times": {p: target_times[p] for p in URTV_PRAYER_ORDER},
            "raw_diffs": raw_diffs,
            "applied_adj": applied_adj,
            "clamped": clamped,
            "ui_reloaded": False,
            "urtv_next_name": player_state.get("adhan_next_name", ""),
            "urtv_next_clock": player_state.get("adhan_next_clock", ""),
        }

    target = f"{saver_cfg['tv_ip']}:{int(cfg.get('tv_adb_port') or 5555)}"
    method_arg = target_method if target_method != current_method else None
    ok, out = _send_urtv_saver_adj(target, applied_adj, target_method=method_arg)
    if not ok and target_method == "10":
        logger.warning("UrTV rejected prayermethod=10 (%s); falling back to auto (method=3)", out)
        target_method = "auto"
        chosen_base = base_3
        raw_diffs = diffs_3
        applied_adj = {p: max(-20, min(20, raw_diffs[p])) for p in URTV_PRAYER_ORDER}
        clamped = any(abs(raw_diffs[p]) > 20 for p in URTV_PRAYER_ORDER)
        method_arg = "auto" if current_method != "auto" else None
        ok, out = _send_urtv_saver_adj(target, applied_adj, target_method=method_arg)

    if not ok:
        return {"ok": False, "error": f"SaverReceiver SET failed: {out}"}

    ui_reloaded = _reload_urtv_home_if_safe(target)
    _reschedule_urtv_adhan(target)
    time.sleep(1.0)
    player_state = get_urtv_player_state(cfg)
    return {
        "ok": True,
        "changed": True,
        "synced_date": date_str,
        "method": target_method,
        "base_times": chosen_base,
        "target_times": {p: target_times[p] for p in URTV_PRAYER_ORDER},
        "raw_diffs": raw_diffs,
        "applied_adj": applied_adj,
        "clamped": clamped,
        "ui_reloaded": ui_reloaded,
        "urtv_next_name": player_state.get("adhan_next_name", ""),
        "urtv_next_clock": player_state.get("adhan_next_clock", ""),
    }


def sleep_tv_if_still_idle(
    cfg: Dict[str, Any],
    force: bool = False,
    baseline_user_activity: Optional[int] = None,
    quit_cast: bool = True,
) -> Dict[str, Any]:
    tv_ip = get_tv_ip(cfg)
    adb_port = int(cfg.get("tv_adb_port") or 5555)
    target = f"{tv_ip}:{adb_port}"

    if quit_cast:
        _release_active_cast(quit_app=True)

    adb_info = ensure_adb_connected(tv_ip, adb_port)
    if not force and adb_info["authorized"]:
        win = _run_adb_shell(target, ["dumpsys", "window", "windows"], timeout=4)
        focus_line = ""
        for line in win.stdout.splitlines():
            if "mCurrentFocus=" in line:
                focus_line = line.strip()
                break
        if focus_line and not any(pkg in focus_line for pkg in IGNORE_ACTIVE_PACKAGES):
            logger.info("User appears active (%s); skipping sleep.", focus_line)
            return {"slept": False, "reason": f"المستخدم فتح تطبيقاً ({focus_line})"}

        if baseline_user_activity is not None:
            cur_ua = _get_power_state(target).get("last_user_activity")
            if cur_ua is not None and cur_ua > baseline_user_activity + 3000:
                logger.info("User interacted via remote (%s > %s); skipping sleep.", cur_ua, baseline_user_activity)
                return {"slept": False, "reason": "المستخدم تفاعل بالريموت أثناء الأذان"}

    if adb_info["authorized"]:
        _run_adb_shell(target, ["input", "keyevent", "KEYCODE_SLEEP"], timeout=4)
        logger.info("Sent KEYCODE_SLEEP to TV via ADB (force=%s)", force)
        return {"slept": True, "method": "adb", "tv_ip": tv_ip}

    if _sleep_jointspace(tv_ip):
        logger.info("Sent Standby to TV via JointSpace")
        return {"slept": True, "method": "jointspace", "tv_ip": tv_ip}

    return {"slept": False, "reason": "ADB غير مفوض ولا يوجد رد JointSpace"}


def run_prayer_sequence(
    cfg: Dict[str, Any],
    prayer_en: str,
    prayer_ar: str,
    prayer_time: str,
    is_test: bool = False,
) -> Dict[str, Any]:
    if not _sequence_lock.acquire(blocking=False):
        return {"ok": False, "reason": "عملية أذان أخرى قيد التنفيذ حالياً"}

    try:
        logger.info("=== Starting prayer sequence for %s (%s) test=%s ===", prayer_en, prayer_time, is_test)
        status = check_tv_in_use(cfg)
        was_in_use = bool(status.get("in_use"))
        logger.info("Initial TV state: %s", status)

        play_audio = bool(cfg.get("play_adhan_audio", True))
        if not play_audio and not is_test:
            if was_in_use:
                logger.info("Wake-only mode: TV already in use; nothing to wake or cast.")
                return {"ok": True, "mode": "wake_only", "was_in_use": True, "skipped_audio": True}

            wake_tv(cfg, wait_seconds=35)
            active_ip = get_tv_ip(cfg)
            adb_port = int(cfg.get("tv_adb_port") or 5555)
            baseline_ua = None
            adb_check = ensure_adb_connected(active_ip, adb_port)
            if adb_check.get("authorized"):
                baseline_ua = _get_power_state(f"{active_ip}:{adb_port}").get("last_user_activity")

            tz = ZoneInfo(cfg.get("timezone") or "Europe/Berlin")
            now = datetime.now(tz)
            hh, mm = map(int, prayer_time.split(":"))
            target_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if (target_dt - now).total_seconds() < -43200:
                target_dt = target_dt + timedelta(days=1)

            play_res = wait_for_urtv_adhan_to_finish(cfg, target_dt=target_dt)

            sleep_res = {"slept": False, "reason": "الإطفاء الذكي معطل"}
            if cfg.get("sleep_after_if_was_off", True):
                wait_sec = int(cfg.get("post_adhan_wait_seconds") or 30)
                logger.info("Wake-only mode: waiting %ss before smart sleep check", wait_sec)
                time.sleep(max(5, wait_sec))
                sleep_res = sleep_tv_if_still_idle(
                    cfg,
                    force=False,
                    baseline_user_activity=baseline_ua,
                    quit_cast=False,
                )

            return {
                "ok": True,
                "mode": "wake_only",
                "was_in_use": False,
                "play": play_res,
                "sleep": sleep_res,
            }

        if was_in_use and not cfg.get("play_if_tv_already_on", True):
            logger.info("TV already in use and play_if_tv_already_on=False; skipping.")
            return {"ok": True, "skipped": True, "reason": "التلفاز قيد الاستخدام"}

        if not was_in_use:
            wake_tv(cfg, wait_seconds=35)

        active_ip = get_tv_ip(cfg)
        adb_port = int(cfg.get("tv_adb_port") or 5555)
        baseline_ua = None
        if not was_in_use:
            adb_check = ensure_adb_connected(active_ip, adb_port)
            if adb_check.get("authorized"):
                baseline_ua = _get_power_state(f"{active_ip}:{adb_port}").get("last_user_activity")

        if not is_test:
            tz = ZoneInfo(cfg.get("timezone") or "Europe/Berlin")
            now = datetime.now(tz)
            hh, mm = map(int, prayer_time.split(":"))
            target_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            diff = (target_dt - now).total_seconds()
            max_pre_wait = max(180, min(1800, int(cfg.get("wake_before_seconds") or 60) + 120))
            if 0 < diff <= max_pre_wait:
                logger.info("TV ready; waiting %.1fs for exact prayer time %s", diff, prayer_time)
                time.sleep(diff)

        play_res = play_adhan_on_tv(cfg, prayer_en, prayer_ar, prayer_time, wait_finish=True)

        sleep_res = {"slept": False, "reason": "التلفاز كان قيد الاستخدام أصلاً"}
        if not was_in_use and cfg.get("sleep_after_if_was_off", True):
            wait_sec = int(cfg.get("post_adhan_wait_seconds") or 30)
            logger.info("Waiting %ss before smart sleep check", wait_sec)
            time.sleep(max(5, wait_sec))
            sleep_res = sleep_tv_if_still_idle(cfg, force=False, baseline_user_activity=baseline_ua)

        return {
            "ok": True,
            "was_in_use": was_in_use,
            "play": play_res,
            "sleep": sleep_res,
        }
    finally:
        _sequence_lock.release()
