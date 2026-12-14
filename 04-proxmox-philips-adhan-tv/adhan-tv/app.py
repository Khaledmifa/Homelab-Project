import json
import logging
import shutil
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from artwork import ensure_adhan_cover
from prayers import PRAYER_AR, PRAYER_ORDER, get_today_prayers, normalize_mawaqit_slug, search_mawaqit
from tv_controller import (
    MEDIA_DIR,
    ensure_adb_connected,
    get_container_ip,
    get_tv_ip,
    get_urtv_player_state,
    play_adhan_on_tv,
    run_prayer_sequence,
    sleep_tv_if_still_idle,
    stop_adhan_on_tv,
    sync_urtv_to_prayers,
    wake_tv,
)

APP_DIR = Path("/opt/adhan-tv")
CONFIG_PATH = APP_DIR / "config.json"

DEFAULT_CONFIG: Dict[str, Any] = {
    "tv_ip": "192.168.0.100",
    "tv_fallback_ip": "192.168.0.101",
    "tv_mac": "AA:BB:CC:DD:EE:01",
    "tv_wifi_mac": "AA:BB:CC:DD:EE:02",
    "tv_adb_port": 5555,
    "scheduler_enabled": False,
    "wake_before_seconds": 60,
    "post_adhan_wait_seconds": 30,
    "sleep_after_if_was_off": True,
    "play_if_tv_already_on": True,
    "play_adhan_audio": True,
    "source": "mawaqit",
    "mawaqit_slug": "",
    "latitude": "",
    "longitude": "",
    "aladhan_city": "Berlin",
    "aladhan_country": "Germany",
    "aladhan_method": 13,
    "enabled_prayers": ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"],
    "timezone": "Europe/Berlin",
}

log_buffer: deque[str] = deque(maxlen=120)


class BufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        log_buffer.append(f"[{ts}] {record.levelname}: {record.getMessage()}")


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("adhan-tv")
logger.addHandler(BufferHandler())

_triggered_today: set[tuple[str, str]] = set()
_config_lock = threading.Lock()
_urtv_lock = threading.Lock()
_urtv_cache: Dict[str, Any] = {"fetched_at": 0.0, "next": {}}
_urtv_sync_lock = threading.Lock()
_urtv_sync_state: Dict[str, Any] = {"synced_date": "", "last_attempt": 0.0, "last_result": None}


def _maybe_sync_urtv(cfg: Dict[str, Any], force: bool = False) -> Optional[Dict[str, Any]]:
    tz_name = cfg.get("timezone") or "Europe/Berlin"
    today_str = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    with _urtv_sync_lock:
        if not force:
            if _urtv_sync_state.get("synced_date") == today_str:
                return _urtv_sync_state.get("last_result")
            if time.time() - float(_urtv_sync_state.get("last_attempt") or 0.0) < 600:
                return _urtv_sync_state.get("last_result")

        prayers_data: Dict[str, Any] = {}
        try:
            prayers_data = get_today_prayers(cfg, force_refresh=force)
            res = sync_urtv_to_prayers(cfg, prayers_data)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}

        _urtv_sync_state["last_attempt"] = time.time()
        _urtv_sync_state["last_result"] = res
        if res.get("ok"):
            _urtv_sync_state["synced_date"] = prayers_data.get("date") or today_str
            with _urtv_lock:
                _urtv_cache["fetched_at"] = 0.0
            logger.info(
                "UrTV synced (method=%s, changed=%s, adj=%s, next=%s)",
                res.get("method"),
                res.get("changed"),
                res.get("applied_adj"),
                res.get("urtv_next_clock"),
            )
        else:
            logger.warning("UrTV sync deferred/failed: %s", res.get("error"))
        return res


def _get_cached_urtv_next(cfg: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
    now_mono = time.time()
    with _urtv_lock:
        if not force and (now_mono - float(_urtv_cache.get("fetched_at") or 0.0) < 60):
            cached = dict(_urtv_cache.get("next") or {})
            epoch_ms = cached.get("epoch_ms") or 0
            if cached.get("adhan_on") and epoch_ms >= int(now_mono * 1000) - 90000:
                return cached
            if not cached.get("adhan_on"):
                return cached

    state = get_urtv_player_state(cfg)
    tz_name = cfg.get("timezone") or "Europe/Berlin"
    tz = ZoneInfo(tz_name)
    parsed: Dict[str, Any] = {}
    if state:
        adhan_on = state.get("adhan") == "on"
        epoch_raw = state.get("adhan_next") or "0"
        try:
            epoch_ms = int(epoch_raw)
        except ValueError:
            epoch_ms = 0
        next_time = ""
        if adhan_on and epoch_ms > 0:
            next_dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=tz)
            next_time = next_dt.strftime("%H:%M")
        parsed = {
            "adhan_on": adhan_on,
            "name_ar": state.get("adhan_next_name") or "الصلاة",
            "time": next_time,
            "epoch_ms": epoch_ms if adhan_on else 0,
            "clock_str": state.get("adhan_next_clock") or "",
        }
    with _urtv_lock:
        _urtv_cache["fetched_at"] = time.time()
        if parsed:
            _urtv_cache["next"] = parsed
        else:
            prev = dict(_urtv_cache.get("next") or {})
            if prev.get("adhan_on") and (prev.get("epoch_ms") or 0) >= int(time.time() * 1000) - 90000:
                return prev
        return dict(_urtv_cache.get("next") or {})


def load_config() -> Dict[str, Any]:
    with _config_lock:
        cfg = dict(DEFAULT_CONFIG)
        if CONFIG_PATH.exists():
            try:
                loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except Exception as exc:
                logger.warning("Failed reading config.json: %s", exc)
        return cfg


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    with _config_lock:
        merged = dict(DEFAULT_CONFIG)
        merged.update(cfg)
        merged["mawaqit_slug"] = normalize_mawaqit_slug(merged.get("mawaqit_slug") or "")
        CONFIG_PATH.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        return merged


def _compute_next_prayer(times: Dict[str, str], tz_name: str) -> Dict[str, Any]:
    tz = ZoneInfo(tz_name or "Europe/Berlin")
    now = datetime.now(tz)
    candidates = []
    for p in PRAYER_ORDER:
        tstr = times.get(p)
        if not tstr:
            continue
        hh, mm = map(int, tstr.split(":"))
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt > now:
            candidates.append((p, dt, tstr))
    if candidates:
        p, dt, tstr = candidates[0]
        secs = int((dt - now).total_seconds())
    else:
        p = "Fajr"
        tstr = times.get("Fajr", "05:00")
        hh, mm = map(int, tstr.split(":"))
        dt = (now + timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        secs = int((dt - now).total_seconds())
    return {
        "name_en": p,
        "name_ar": PRAYER_AR.get(p, p),
        "time": tstr,
        "seconds_remaining": max(0, secs),
    }


def _scheduler_loop() -> None:
    logger.info("Adhan scheduler thread started")
    while True:
        try:
            cfg = load_config()
            if cfg.get("scheduler_enabled"):
                tz = ZoneInfo(cfg.get("timezone") or "Europe/Berlin")
                now = datetime.now(tz)
                wake_sec = int(cfg.get("wake_before_seconds") or 60)

                if not cfg.get("play_adhan_audio", True):
                    _maybe_sync_urtv(cfg, force=False)
                    urtv_next = _get_cached_urtv_next(cfg)
                    epoch_ms = int(urtv_next.get("epoch_ms") or 0)
                    if urtv_next.get("adhan_on") and epoch_ms > 0:
                        prayer_dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=tz)
                        prayer_time_str = prayer_dt.strftime("%H:%M")
                        key = (prayer_dt.strftime("%Y-%m-%d"), f"urtv_{prayer_time_str}")
                        trigger_dt = prayer_dt - timedelta(seconds=wake_sec)
                        if key not in _triggered_today and trigger_dt <= now <= prayer_dt + timedelta(seconds=60):
                            _triggered_today.add(key)
                            threading.Thread(
                                target=run_prayer_sequence,
                                args=(cfg, "UrTV", urtv_next.get("name_ar") or "الصلاة", prayer_time_str, False),
                                daemon=True,
                            ).start()
                    else:
                        today_str = now.strftime("%Y-%m-%d")
                        prayers_data = get_today_prayers(cfg)
                        times = prayers_data.get("times", {})
                        enabled = set(cfg.get("enabled_prayers") or PRAYER_ORDER)
                        for p in PRAYER_ORDER:
                            if p not in enabled or p not in times:
                                continue
                            key = (today_str, p)
                            if key in _triggered_today:
                                continue
                            hh, mm = map(int, times[p].split(":"))
                            prayer_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                            trigger_dt = prayer_dt - timedelta(seconds=wake_sec)
                            if trigger_dt <= now <= prayer_dt + timedelta(seconds=90):
                                _triggered_today.add(key)
                                threading.Thread(
                                    target=run_prayer_sequence,
                                    args=(cfg, p, PRAYER_AR.get(p, p), times[p], False),
                                    daemon=True,
                                ).start()
                else:
                    today_str = now.strftime("%Y-%m-%d")
                    prayers_data = get_today_prayers(cfg)
                    times = prayers_data.get("times", {})
                    enabled = set(cfg.get("enabled_prayers") or PRAYER_ORDER)

                    for p in PRAYER_ORDER:
                        if p not in enabled or p not in times:
                            continue
                        key = (today_str, p)
                        if key in _triggered_today:
                            continue
                        hh, mm = map(int, times[p].split(":"))
                        prayer_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                        trigger_dt = prayer_dt - timedelta(seconds=wake_sec)
                        if trigger_dt <= now <= prayer_dt + timedelta(seconds=90):
                            _triggered_today.add(key)
                            threading.Thread(
                                target=run_prayer_sequence,
                                args=(cfg, p, PRAYER_AR.get(p, p), times[p], False),
                                daemon=True,
                            ).start()
        except Exception as exc:
            logger.error("Scheduler error: %s", exc)
        time.sleep(15)


app = FastAPI(title="Adhan TV Controller")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


@app.on_event("startup")
def on_startup() -> None:
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    ensure_adhan_cover()
    if not CONFIG_PATH.exists():
        save_config(DEFAULT_CONFIG)
    threading.Thread(target=_scheduler_loop, daemon=True).start()


class ConfigPayload(BaseModel):
    tv_ip: str = "192.168.0.100"
    tv_fallback_ip: str = "192.168.0.101"
    tv_mac: str = "AA:BB:CC:DD:EE:01"
    tv_wifi_mac: str = "AA:BB:CC:DD:EE:02"
    tv_adb_port: int = 5555
    scheduler_enabled: bool = False
    wake_before_seconds: int = 60
    post_adhan_wait_seconds: int = 30
    sleep_after_if_was_off: bool = True
    play_if_tv_already_on: bool = True
    play_adhan_audio: bool = True
    source: str = "mawaqit"
    mawaqit_slug: str = ""
    latitude: str = ""
    longitude: str = ""
    aladhan_city: str = "Berlin"
    aladhan_country: str = "Germany"
    aladhan_method: int = 13
    enabled_prayers: List[str] = ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"]
    timezone: str = "Europe/Berlin"


@app.get("/api/status")
def api_status(refresh: bool = False) -> Dict[str, Any]:
    cfg = load_config()
    prayers_error = ""
    try:
        prayers_data = get_today_prayers(cfg, force_refresh=refresh)
    except Exception as exc:
        prayers_data = {"source": "error", "mosque_name": "-", "date": "", "times": {}}
        prayers_error = str(exc)

    times = prayers_data.get("times", {})
    next_p = _compute_next_prayer(times, cfg.get("timezone") or "Europe/Berlin") if times else None
    mp3_ok = (MEDIA_DIR / "adhan.mp3").exists()
    mp4_ok = (MEDIA_DIR / "adhan.mp4").exists()
    fajr_mp3_ok = (MEDIA_DIR / "adhan_fajr.mp3").exists()
    fajr_mp4_ok = (MEDIA_DIR / "adhan_fajr.mp4").exists()

    return {
        "config": cfg,
        "container_ip": get_container_ip(cfg.get("tv_ip", "192.168.0.1")),
        "prayers": prayers_data,
        "prayers_error": prayers_error,
        "next_prayer": next_p,
        "urtv_next": _get_cached_urtv_next(cfg, force=refresh) if not cfg.get("play_adhan_audio", True) else None,
        "urtv_sync": _urtv_sync_state.get("last_result"),
        "media": {
            "has_mp3": mp3_ok,
            "has_mp4": mp4_ok,
            "has_audio": mp3_ok or mp4_ok,
            "has_fajr_mp3": fajr_mp3_ok,
            "has_fajr_mp4": fajr_mp4_ok,
            "has_fajr_audio": fajr_mp3_ok or fajr_mp4_ok,
            "has_cover": (MEDIA_DIR / "adhan-cover.png").exists(),
        },
        "logs": list(log_buffer)[-40:],
    }


@app.post("/api/config")
def api_save_config(payload: ConfigPayload) -> Dict[str, Any]:
    cfg = save_config(payload.model_dump())
    logger.info("Saved configuration (scheduler_enabled=%s, source=%s)", cfg["scheduler_enabled"], cfg["source"])
    try:
        prayers_data = get_today_prayers(cfg, force_refresh=True)
    except Exception as exc:
        prayers_data = {"error": str(exc)}
    urtv_sync = None
    try:
        urtv_sync = _maybe_sync_urtv(cfg, force=True)
    except Exception as exc:
        urtv_sync = {"ok": False, "error": str(exc)}
    return {"ok": True, "config": cfg, "prayers": prayers_data, "urtv_sync": urtv_sync}


@app.post("/api/urtv/sync")
def api_urtv_sync() -> Dict[str, Any]:
    cfg = load_config()
    return _maybe_sync_urtv(cfg, force=True) or {"ok": False, "error": "Sync failed"}


@app.get("/api/mawaqit/search")
def api_mawaqit_search(q: str = Query(..., min_length=1)) -> Dict[str, Any]:
    return search_mawaqit(q)


@app.post("/api/upload-adhan")
async def api_upload_adhan(
    file: UploadFile = File(...),
    kind: str = Query("regular"),
) -> Dict[str, Any]:
    kind_norm = (kind or "regular").strip().lower()
    prefix = "adhan_fajr" if kind_norm == "fajr" else "adhan"
    fname = (file.filename or "").lower()
    if fname.endswith(".mp4"):
        dest = MEDIA_DIR / f"{prefix}.mp4"
    elif fname.endswith(".mp3"):
        dest = MEDIA_DIR / f"{prefix}.mp3"
        mp4 = MEDIA_DIR / f"{prefix}.mp4"
        if mp4.exists():
            mp4.unlink()
    else:
        raise HTTPException(status_code=400, detail="يرجى رفع ملف MP3 أو MP4 فقط")

    with dest.open("wb") as out:
        shutil.copyfileobj(file.file, out)
    logger.info("Uploaded custom Adhan (%s): %s (%d bytes)", kind_norm, dest.name, dest.stat().st_size)
    return {"ok": True, "kind": kind_norm, "filename": dest.name, "size": dest.stat().st_size}


@app.post("/api/test/adb-pair")
def api_test_adb() -> Dict[str, Any]:
    cfg = load_config()
    tv_ip = get_tv_ip(cfg)
    res = ensure_adb_connected(tv_ip, int(cfg.get("tv_adb_port") or 5555))
    res["tv_ip"] = tv_ip
    logger.info("Manual ADB connect check: %s", res)
    return res


@app.post("/api/test/wake")
def api_test_wake() -> Dict[str, Any]:
    cfg = load_config()
    return wake_tv(cfg, wait_seconds=25)


@app.post("/api/test/adhan")
def api_test_adhan(prayer: str = Query("regular")) -> Dict[str, Any]:
    cfg = load_config()
    if (prayer or "").strip().lower() == "fajr":
        return play_adhan_on_tv(cfg, "Fajr", "الفجر (اختبار)", datetime.now().strftime("%H:%M"), wait_finish=False)
    return play_adhan_on_tv(cfg, "Dhuhr", "باقي الصلوات (اختبار)", datetime.now().strftime("%H:%M"), wait_finish=False)


@app.post("/api/test/stop-adhan")
def api_test_stop_adhan() -> Dict[str, Any]:
    cfg = load_config()
    return stop_adhan_on_tv(cfg)


@app.post("/api/test/sleep")
def api_test_sleep() -> Dict[str, Any]:
    cfg = load_config()
    return sleep_tv_if_still_idle(cfg, force=True)


@app.api_route("/media/{filename}", methods=["GET", "HEAD"])
def get_media(filename: str):
    safe = Path(filename).name
    target = MEDIA_DIR / safe
    if not target.exists():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(target)


@app.api_route("/tv", methods=["GET", "HEAD"], response_class=HTMLResponse)
def tv_dashboard() -> str:
    return """<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>مواقيت الصلاة</title>
<style>
  body { margin:0; font-family: Tahoma, Arial, sans-serif; background: radial-gradient(circle at top, #0d4b3e, #051c17); color:#f4f7f5; min-height:100vh; display:flex; flex-direction:column; align-items:center; justify-content:center; }
  .wrap { width:min(1000px, 92vw); text-align:center; }
  h1 { color:#e2be53; font-size:2.6rem; margin:0 0 8px; }
  .clock { font-size:5rem; font-weight:bold; letter-spacing:2px; margin:8px 0; }
  .next { font-size:1.7rem; color:#a9dfd0; margin-bottom:30px; }
  .grid { display:grid; grid-template-columns:repeat(5, 1fr); gap:16px; }
  .card { background:rgba(255,255,255,0.08); border:1px solid rgba(226,190,83,0.35); border-radius:16px; padding:22px 12px; }
  .card.active { background:rgba(226,190,83,0.2); border-color:#e2be53; }
  .pname { font-size:1.5rem; color:#e2be53; margin-bottom:8px; }
  .ptime { font-size:2.1rem; font-weight:bold; }
</style>
</head>
<body>
<div class="wrap">
  <h1 id="mosque">مواقيت الصلاة</h1>
  <div class="clock" id="clock">--:--:--</div>
  <div class="next" id="next">جاري التحميل...</div>
  <div class="grid" id="grid"></div>
</div>
<script>
const AR={Fajr:'الفجر',Dhuhr:'الظهر',Asr:'العصر',Maghrib:'المغرب',Isha:'العشاء'};
function fmtRem(s){const h=Math.floor(s/3600),m=Math.floor((s%3600)/60),sec=s%60;return `${String(h).padStart(2,'0')}:${String(m).padStart(2,'0')}:${String(sec).padStart(2,'0')}`;}
async function load(){
  const r=await fetch('/api/status'); const d=await r.json();
  document.getElementById('mosque').textContent=d.prayers.mosque_name||'مواقيت الصلاة';
  const np=d.next_prayer;
  document.getElementById('next').textContent=np?`الصلاة القادمة: ${np.name_ar} (${np.time}) — متبقي ${fmtRem(np.seconds_remaining)}`:'';
  const t=d.prayers.times||{};
  document.getElementById('grid').innerHTML=Object.keys(AR).map(k=>`<div class="card ${np&&np.name_en===k?'active':''}"><div class="pname">${AR[k]}</div><div class="ptime">${t[k]||'-'}</div></div>`).join('');
}
setInterval(()=>{document.getElementById('clock').textContent=new Date().toLocaleTimeString('en-GB');},1000);
load(); setInterval(load, 20000);
</script>
</body></html>"""


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def control_panel() -> str:
    return """<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>أتمتة الأذان للتلفاز — Proxmox</title>
<style>
  :root { --bg:#0b1715; --card:#122522; --accent:#d4af37; --text:#eef5f3; --muted:#9ab7b0; --ok:#22c55e; --warn:#f59e0b; }
  body { margin:0; padding:24px; background:var(--bg); color:var(--text); font-family:Tahoma, Arial, sans-serif; line-height:1.6; }
  .container { max-width:980px; margin:auto; display:grid; gap:18px; }
  .card { background:var(--card); border:1px solid rgba(212,175,55,0.25); border-radius:14px; padding:18px; }
  h1,h2 { margin:0 0 12px; color:var(--accent); }
  .row { display:grid; grid-template-columns:repeat(auto-fit, minmax(210px, 1fr)); gap:12px; margin-bottom:12px; }
  label { display:block; font-size:0.9rem; color:var(--muted); margin-bottom:4px; }
  input, select { width:100%; box-sizing:border-box; padding:9px 11px; border-radius:8px; border:1px solid #2b4a43; background:#081210; color:var(--text); }
  button { padding:10px 16px; border-radius:8px; border:none; background:var(--accent); color:#111; font-weight:bold; cursor:pointer; }
  button.sec { background:#1f3e37; color:var(--text); border:1px solid #37645a; }
  button.danger { background:#991b1b; color:#fff; }
  .prayers { display:grid; grid-template-columns:repeat(auto-fit, minmax(120px,1fr)); gap:10px; }
  .pbox { background:#081210; border-radius:10px; padding:12px; text-align:center; border:1px solid #23413a; }
  .badge { display:inline-block; padding:4px 10px; border-radius:20px; font-size:0.85rem; font-weight:bold; }
  .on { background:rgba(34,197,94,0.2); color:#4ade80; }
  .off { background:rgba(245,158,11,0.2); color:#fbbf24; }
  pre { background:#060e0d; padding:12px; border-radius:8px; max-height:220px; overflow:auto; font-size:0.82rem; direction:ltr; text-align:left; }
  .checks { display:flex; flex-wrap:wrap; gap:14px; margin:8px 0; }
  .checks label { display:flex; align-items:center; gap:6px; color:var(--text); cursor:pointer; }
  .checks input { width:auto; }
</style>
</head>
<body>
<div class="container">
  <div class="card">
    <h1>أتمتة الأذان لتلفاز Philips Android TV</h1>
    <div id="banner">جاري التحميل...</div>
    <p style="margin:8px 0 0;color:var(--muted)">شاشة عرض المواقيت: <a href="/tv" target="_blank" style="color:var(--accent)">/tv</a></p>
  </div>

  <div class="card">
    <h2>مواقيت اليوم (<span id="mosqueName">-</span>)</h2>
    <div class="prayers" id="prayersGrid"></div>
    <p id="prayerWarn" style="color:var(--warn);margin:8px 0 0"></p>
  </div>

  <div class="card">
    <h2>ربط تطبيق مواقيت (Mawaqit) والإعدادات</h2>
    <div class="row">
      <div>
        <label>مصدر المواقيت</label>
        <select id="source">
          <option value="mawaqit">مواقيت عبر رابط/معرّف المسجد (Mawaqit)</option>
          <option value="coords">إحداثيات دقيقة (خط العرض والطول — Latitude/Longitude)</option>
          <option value="aladhan">حسب المدينة والدولة (Aladhan)</option>
        </select>
      </div>
      <div>
        <label>حالة الأتمتة التلقائية</label>
        <select id="scheduler_enabled">
          <option value="false">متوقفة مؤقتاً (آمن أثناء التحديث)</option>
          <option value="true">مفعّلة (تشغيل تلقائي عند كل صلاة)</option>
        </select>
      </div>
    </div>

    <div class="row">
      <div>
        <label>رابط المسجد أو معرّفه في Mawaqit (Slug)</label>
        <input id="mawaqit_slug" placeholder="مثال: igsaarland أو https://mawaqit.net/de/igsaarland">
      </div>
      <div>
        <label>خريطة مواقيت</label>
        <div style="padding:8px 0;font-size:0.9rem;color:var(--muted)">
          افتح <a href="https://mawaqit.net/ar/map" target="_blank" style="color:var(--accent)">خريطة Mawaqit</a> واختر مسجدك ثم انسخ رابط الصفحة أو الجزء الأخير (بعد <code>/m/</code> أو اللغة) والصقه هنا.
        </div>
      </div>
    </div>

    <div class="row">
      <div><label>خط العرض (Latitude)</label><input id="latitude" placeholder="مثال: 52.520000"></div>
      <div><label>خط الطول (Longitude)</label><input id="longitude" placeholder="مثال: 13.405000"></div>
    </div>

    <div class="row">
      <div><label>المدينة (Aladhan)</label><input id="aladhan_city"></div>
      <div><label>الدولة (Aladhan)</label><input id="aladhan_country"></div>
      <div>
        <label>طريقة الحساب</label>
        <select id="aladhan_method">
          <option value="13">13 — Diyanet (تركيا وألمانيا)</option>
          <option value="3">3 — رابطة العالم الإسلامي (MWL)</option>
          <option value="4">4 — أم القرى (مكة)</option>
          <option value="5">5 — الهيئة المصرية العامة للمساحة</option>
          <option value="2">2 — الجمعية الإسلامية لأمريكا الشمالية (ISNA)</option>
          <option value="12">12 — اتحاد المنظمات الإسلامية في فرنسا (UOIF)</option>
          <option value="15">15 — لجنة رؤية الهلال (Moonsighting)</option>
        </select>
      </div>
      <div><label>المنطقة الزمنية</label><input id="timezone"></div>
    </div>

    <div class="row">
      <div><label>IP التلفاز (الأساسي Wi-Fi)</label><input id="tv_ip"></div>
      <div><label>IP التلفاز (الاحتياطي LAN)</label><input id="tv_fallback_ip"></div>
      <div><label>MAC التلفاز LAN (لـ Wake-on-LAN)</label><input id="tv_mac"></div>
      <div><label>MAC التلفاز Wi-Fi (لـ WoWLAN)</label><input id="tv_wifi_mac"></div>
      <div><label>الإيقاظ قبل الأذان (بالثواني)</label><input id="wake_before_seconds" type="number"></div>
      <div><label>الانتظار بعد الأذان قبل الإطفاء (بالثواني)</label><input id="post_adhan_wait_seconds" type="number"></div>
    </div>

    <div class="checks">
      <label><input type="checkbox" id="sleep_after_if_was_off"> إطفاء التلفاز بعد الأذان إذا كان مطفأً أصلاً</label>
      <label><input type="checkbox" id="play_if_tv_already_on"> تشغيل الأذان حتى لو كان التلفاز قيد الاستخدام</label>
      <label><input type="checkbox" id="play_adhan_audio"> بث صوت الأذان من Proxmox عبر Chromecast (أزل التحديد للاكتفاء بالإيقاظ والإطفاء الذكي مع أذان UrTV)</label>
    </div>

    <div class="checks" id="prayerChecks">
      <label><input type="checkbox" value="Fajr"> الفجر</label>
      <label><input type="checkbox" value="Dhuhr"> الظهر</label>
      <label><input type="checkbox" value="Asr"> العصر</label>
      <label><input type="checkbox" value="Maghrib"> المغرب</label>
      <label><input type="checkbox" value="Isha"> العشاء</label>
    </div>

    <button onclick="saveConfig()">حفظ الإعدادات وتحديث المواقيت</button>
    <span id="saveMsg" style="margin-right:10px"></span>
  </div>

  <div class="card">
    <h2>ملفات الأذان وأزرار الاختبار اليدوية</h2>
    <div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:10px">
      <strong style="min-width:190px">أذان الفجر (Fajr):</strong>
      <input type="file" id="adhanFajrFile" accept=".mp3,.mp4" style="max-width:260px">
      <button class="sec" onclick="uploadAdhan('fajr')">رفع أذان الفجر (MP3/MP4)</button>
      <span id="mediaFajrStatus"></span>
    </div>
    <div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:14px">
      <strong style="min-width:190px">أذان باقي الصلوات (الظهر..العشاء):</strong>
      <input type="file" id="adhanFile" accept=".mp3,.mp4" style="max-width:260px">
      <button class="sec" onclick="uploadAdhan('regular')">رفع أذان باقي الصلوات (MP3/MP4)</button>
      <span id="mediaStatus"></span>
    </div>
    <div style="display:flex;flex-wrap:wrap;gap:10px">
      <button class="sec" onclick="runTest('/api/test/adb-pair')">1. تفويض/فحص ADB</button>
      <button class="sec" onclick="runTest('/api/test/wake')">2. اختبار الإيقاظ (WoL/Cast/ADB)</button>
      <button class="sec" onclick="runTest('/api/test/adhan?prayer=fajr')">3. اختبار أذان الفجر</button>
      <button class="sec" onclick="runTest('/api/test/adhan?prayer=regular')">4. اختبار أذان باقي الصلوات</button>
      <button class="sec" onclick="runTest('/api/test/stop-adhan')">إيقاف الأذان</button>
      <button class="danger" onclick="runTest('/api/test/sleep')">5. اختبار الإطفاء الذكي</button>
      <button class="sec" onclick="runTest('/api/urtv/sync')">مزامنة مواقيت UrTV الآن</button>
    </div>
    <div id="testOut" style="margin-top:10px;color:var(--accent)"></div>
  </div>

  <div class="card">
    <h2>السجل</h2>
    <pre id="logs"></pre>
  </div>
</div>

<script>
const AR={Fajr:'الفجر',Dhuhr:'الظهر',Asr:'العصر',Maghrib:'المغرب',Isha:'العشاء'};
async function load(refresh=false){
  const r=await fetch('/api/status'+(refresh?'?refresh=true':'')); const d=await r.json();
  const c=d.config;
  const stBadge=c.scheduler_enabled?(c.play_adhan_audio===false?'<span class="badge on">الإيقاظ والإطفاء الذكي فقط (الأذان من UrTV)</span>':'<span class="badge on">الأتمتة مفعّلة</span>'):'<span class="badge off">الأتمتة متوقفة مؤقتاً</span>';
  const np=d.urtv_next&&d.urtv_next.adhan_on&&d.urtv_next.time?` — أذان UrTV القادم: <b>${d.urtv_next.name_ar} (${d.urtv_next.time})</b>`:(d.next_prayer?` — الصلاة القادمة: <b>${d.next_prayer.name_ar} (${d.next_prayer.time})</b>`:'');
  const sy=d.urtv_sync&&d.urtv_sync.ok&&d.urtv_sync.applied_adj?` | فروق UrTV: <b>${Object.keys(AR).map(k=>{const v=d.urtv_sync.applied_adj[k];return v>0?'+'+v:v;}).join(' / ')}</b>`:'';
  document.getElementById('banner').innerHTML=`${stBadge} | IP الحاوية: <b>${d.container_ip}</b>${np}${sy}`;
  document.getElementById('mosqueName').textContent=d.prayers.mosque_name||'-';
  const t=d.prayers.times||{};
  document.getElementById('prayersGrid').innerHTML=Object.keys(AR).map(k=>`<div class="pbox"><div>${AR[k]}</div><b style="font-size:1.3rem">${t[k]||'-'}</b></div>`).join('');
  document.getElementById('prayerWarn').textContent=d.prayers.warning||d.prayers_error||'';

  ['source','mawaqit_slug','latitude','longitude','aladhan_city','aladhan_country','aladhan_method','timezone','tv_ip','tv_fallback_ip','tv_mac','tv_wifi_mac','wake_before_seconds','post_adhan_wait_seconds'].forEach(k=>{
    document.getElementById(k).value=c[k]??'';
  });
  document.getElementById('scheduler_enabled').value=String(Boolean(c.scheduler_enabled));
  document.getElementById('sleep_after_if_was_off').checked=Boolean(c.sleep_after_if_was_off);
  document.getElementById('play_if_tv_already_on').checked=Boolean(c.play_if_tv_already_on);
  document.getElementById('play_adhan_audio').checked=(c.play_adhan_audio!==false);
  const en=new Set(c.enabled_prayers||[]);
  document.querySelectorAll('#prayerChecks input').forEach(el=>{el.checked=en.has(el.value);});
  document.getElementById('mediaFajrStatus').textContent=d.media.has_fajr_mp4?'الملف النشط: adhan_fajr.mp4':(d.media.has_fajr_mp3?'الملف النشط: adhan_fajr.mp3':'غير مرفوع (سيستخدم ملف باقي الصلوات)');
  document.getElementById('mediaStatus').textContent=d.media.has_mp4?'الملف النشط: adhan.mp4':(d.media.has_mp3?'الملف النشط: adhan.mp3':'لا يوجد ملف أذان بعد');
  document.getElementById('logs').textContent=(d.logs||[]).join('\\n');
}

async function saveConfig(){
  const enabled=[]; document.querySelectorAll('#prayerChecks input:checked').forEach(el=>enabled.push(el.value));
  const payload={
    tv_ip: document.getElementById('tv_ip').value.trim(),
    tv_fallback_ip: document.getElementById('tv_fallback_ip').value.trim(),
    tv_mac: document.getElementById('tv_mac').value.trim(),
    tv_wifi_mac: document.getElementById('tv_wifi_mac').value.trim(),
    tv_adb_port: 5555,
    scheduler_enabled: document.getElementById('scheduler_enabled').value==='true',
    wake_before_seconds: Number(document.getElementById('wake_before_seconds').value||60),
    post_adhan_wait_seconds: Number(document.getElementById('post_adhan_wait_seconds').value||30),
    sleep_after_if_was_off: document.getElementById('sleep_after_if_was_off').checked,
    play_if_tv_already_on: document.getElementById('play_if_tv_already_on').checked,
    play_adhan_audio: document.getElementById('play_adhan_audio').checked,
    source: document.getElementById('source').value,
    mawaqit_slug: document.getElementById('mawaqit_slug').value.trim(),
    latitude: document.getElementById('latitude').value.trim(),
    longitude: document.getElementById('longitude').value.trim(),
    aladhan_city: document.getElementById('aladhan_city').value.trim(),
    aladhan_country: document.getElementById('aladhan_country').value.trim(),
    aladhan_method: Number(document.getElementById('aladhan_method').value||13),
    enabled_prayers: enabled,
    timezone: document.getElementById('timezone').value.trim()||'Europe/Berlin'
  };
  const r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const d=await r.json();
  document.getElementById('saveMsg').textContent=d.ok?'تم الحفظ بنجاح':'حدث خطأ';
  load();
}

async function searchMosque(){
  const q=document.getElementById('searchQ').value.trim();
  const box=document.getElementById('searchResults');
  box.textContent='جاري البحث...';
  const r=await fetch('/api/mawaqit/search?q='+encodeURIComponent(q));
  const d=await r.json();
  box.innerHTML='';
  if(!d.ok){
    const sp=document.createElement('span');
    sp.style.color='var(--warn)';
    sp.textContent=d.error||'حدث خطأ';
    box.appendChild(sp);
    return;
  }
  if(!d.results.length){ box.textContent='لا توجد نتائج'; return; }
  d.results.forEach(m=>{
    const row=document.createElement('div');
    row.style.margin='6px 0';
    const btn=document.createElement('button');
    btn.className='sec';
    btn.textContent='اختيار';
    btn.onclick=()=>pickSlug(m.slug);
    row.appendChild(btn);
    row.appendChild(document.createTextNode(` ${m.name} (${m.city} ${m.country}) — ${m.slug}`));
    box.appendChild(row);
  });
}
function pickSlug(s){ document.getElementById('mawaqit_slug').value=s; document.getElementById('source').value='mawaqit'; }

async function uploadAdhan(kind='regular'){
  const elId=kind==='fajr'?'adhanFajrFile':'adhanFile';
  const f=document.getElementById(elId).files[0];
  if(!f) return;
  const fd=new FormData(); fd.append('file', f);
  const r=await fetch('/api/upload-adhan?kind='+encodeURIComponent(kind),{method:'POST',body:fd});
  const d=await r.json();
  document.getElementById('testOut').textContent=JSON.stringify(d);
  load();
}

async function runTest(ep){
  document.getElementById('testOut').textContent='جاري التنفيذ...';
  const r=await fetch(ep,{method:'POST'});
  const d=await r.json();
  document.getElementById('testOut').textContent=JSON.stringify(d);
  load();
}
load();
</script>
</body></html>"""
