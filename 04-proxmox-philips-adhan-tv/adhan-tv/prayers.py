import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

APP_DIR = Path("/opt/adhan-tv")
CACHE_PATH = APP_DIR / "cache.json"

PRAYER_ORDER = ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"]
PRAYER_AR = {
    "Fajr": "الفجر",
    "Dhuhr": "الظهر",
    "Asr": "العصر",
    "Maghrib": "المغرب",
    "Isha": "العشاء",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ar,en;q=0.9",
}


def normalize_mawaqit_slug(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urlparse(raw)
        parts = [p for p in parsed.path.split("/") if p]
        if not parts:
            return ""
        return parts[-1].strip()
    return raw.strip("/").split("/")[-1].strip()


def _clean_hhmm(raw: str) -> str:
    match = re.search(r"(\d{1,2}):(\d{2})", str(raw or ""))
    if not match:
        raise ValueError(f"Invalid time format: {raw!r}")
    hour = int(match.group(1))
    minute = int(match.group(2))
    return f"{hour:02d}:{minute:02d}"


def _extract_conf_data(html: str) -> Dict[str, Any]:
    decoder = json.JSONDecoder()
    for match in re.finditer(r"confData\s*=\s*\{", html):
        start = match.end() - 1
        try:
            obj, _ = decoder.raw_decode(html, start)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue

    raise ValueError("Could not find confData JSON in Mawaqit page")


def _map_mawaqit_day_times(day_list: List[str]) -> Dict[str, str]:
    cleaned = [_clean_hhmm(x) for x in day_list]
    if len(cleaned) >= 6:
        # Mawaqit calendar rows typically store [Fajr, Sunrise/Shuruq, Dhuhr, Asr, Maghrib, Isha]
        return {
            "Fajr": cleaned[0],
            "Dhuhr": cleaned[2],
            "Asr": cleaned[3],
            "Maghrib": cleaned[4],
            "Isha": cleaned[5],
        }
    if len(cleaned) == 5:
        return {
            "Fajr": cleaned[0],
            "Dhuhr": cleaned[1],
            "Asr": cleaned[2],
            "Maghrib": cleaned[3],
            "Isha": cleaned[4],
        }
    raise ValueError(f"Unexpected Mawaqit times list length: {len(cleaned)}")


def fetch_mawaqit(slug_or_url: str, tz_name: str = "Europe/Berlin") -> Dict[str, Any]:
    slug = normalize_mawaqit_slug(slug_or_url)
    if not slug:
        raise ValueError("Mawaqit mosque slug is empty")

    last_err: Optional[Exception] = None
    html = ""
    candidates = [
        f"https://mawaqit.net/de/m/{slug}",
        f"https://mawaqit.net/ar/m/{slug}",
        f"https://mawaqit.net/en/m/{slug}",
        f"https://mawaqit.net/fr/m/{slug}",
        f"https://mawaqit.net/de/{slug}",
        f"https://mawaqit.net/ar/{slug}",
        f"https://mawaqit.net/en/{slug}",
    ]
    for url in candidates:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=15)
            if resp.status_code == 200 and "confData" in resp.text:
                html = resp.text
                break
            last_err = RuntimeError(f"HTTP {resp.status_code} from {url}")
        except Exception as exc:
            last_err = exc

    if not html:
        raise RuntimeError(f"Unable to fetch Mawaqit page for '{slug}': {last_err}")

    conf = _extract_conf_data(html)
    tz = ZoneInfo(tz_name or "Europe/Berlin")
    now = datetime.now(tz)
    today_str = now.strftime("%Y-%m-%d")

    times_map: Optional[Dict[str, str]] = None
    calendar = conf.get("calendar")
    if isinstance(calendar, list) and len(calendar) >= now.month:
        month_data = calendar[now.month - 1]
        if isinstance(month_data, dict):
            day_row = month_data.get(str(now.day)) or month_data.get(f"{now.day:02d}")
            if isinstance(day_row, list) and len(day_row) >= 5:
                times_map = _map_mawaqit_day_times(day_row)

    if times_map is None and isinstance(conf.get("times"), list):
        times_map = _map_mawaqit_day_times(conf["times"])

    if times_map is None:
        raise ValueError("No prayer times found in Mawaqit confData")

    mosque_name = (
        conf.get("name")
        or conf.get("label")
        or conf.get("slug")
        or slug
    )
    return {
        "source": "mawaqit",
        "mosque_name": str(mosque_name),
        "slug": slug,
        "date": today_str,
        "times": times_map,
        "fetched_at": now.isoformat(),
    }


def search_mawaqit(query: str) -> Dict[str, Any]:
    term = (query or "").strip()
    if len(term) < 2:
        return {"ok": False, "error": "أدخل حرفين على الأقل للبحث", "results": []}

    url = "https://mawaqit.net/api/2.0/mosque/search"
    try:
        resp = requests.get(
            url,
            params={"word": term},
            headers={**HEADERS, "Accept": "application/json"},
            timeout=12,
        )
        if resp.status_code != 200:
            return {
                "ok": False,
                "error": f"تعذر البحث المباشر من مواقيت (HTTP {resp.status_code}). انسخ رابط أو معرف المسجد من mawaqit.net مباشرة.",
                "results": [],
            }
        data = resp.json()
        items = data if isinstance(data, list) else data.get("mosques", [])
        results = []
        for item in items[:15]:
            if not isinstance(item, dict):
                continue
            slug = item.get("slug") or ""
            if not slug:
                continue
            results.append(
                {
                    "name": item.get("name") or item.get("label") or slug,
                    "slug": slug,
                    "city": item.get("city") or "",
                    "country": item.get("countryCode") or item.get("country") or "",
                    "address": item.get("localisation") or item.get("address") or "",
                }
            )
        return {"ok": True, "results": results}
    except Exception as exc:
        return {
            "ok": False,
            "error": f"تعذر الوصول إلى خدمة بحث مواقيت ({exc}). يمكنك لصق رابط المسجد من mawaqit.net مباشرة.",
            "results": [],
        }


def fetch_aladhan_coords(
    lat: float, lon: float, method: int = 13, tz_name: str = "Europe/Berlin"
) -> Dict[str, Any]:
    tz = ZoneInfo(tz_name or "Europe/Berlin")
    now = datetime.now(tz)
    resp = requests.get(
        "https://api.aladhan.com/v1/timings",
        params={"latitude": float(lat), "longitude": float(lon), "method": int(method)},
        headers=HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    payload = resp.json()
    timings = payload["data"]["timings"]
    times_map = {name: _clean_hhmm(timings[name]) for name in PRAYER_ORDER}
    return {
        "source": "coords",
        "mosque_name": f"إحداثيات ({lat}, {lon}) - Method {method}",
        "slug": "",
        "latitude": str(lat),
        "longitude": str(lon),
        "method": int(method),
        "date": now.strftime("%Y-%m-%d"),
        "times": times_map,
        "fetched_at": now.isoformat(),
    }


def fetch_aladhan(
    city: str, country: str, method: int = 13, tz_name: str = "Europe/Berlin"
) -> Dict[str, Any]:
    tz = ZoneInfo(tz_name or "Europe/Berlin")
    now = datetime.now(tz)
    resp = requests.get(
        "https://api.aladhan.com/v1/timingsByCity",
        params={"city": city, "country": country, "method": int(method)},
        headers=HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    payload = resp.json()
    timings = payload["data"]["timings"]
    times_map = {name: _clean_hhmm(timings[name]) for name in PRAYER_ORDER}
    return {
        "source": "aladhan",
        "mosque_name": f"{city}, {country} (Method {method})",
        "slug": "",
        "date": now.strftime("%Y-%m-%d"),
        "times": times_map,
        "fetched_at": now.isoformat(),
    }


def _load_cache() -> Optional[Dict[str, Any]]:
    try:
        if CACHE_PATH.exists():
            return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _save_cache(data: Dict[str, Any]) -> None:
    try:
        CACHE_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def get_today_prayers(cfg: Dict[str, Any], force_refresh: bool = False) -> Dict[str, Any]:
    tz_name = cfg.get("timezone") or "Europe/Berlin"
    tz = ZoneInfo(tz_name)
    today_str = datetime.now(tz).strftime("%Y-%m-%d")

    source = cfg.get("source") or "mawaqit"
    slug = normalize_mawaqit_slug(cfg.get("mawaqit_slug") or "")
    lat_str = str(cfg.get("latitude") or "").strip()
    lon_str = str(cfg.get("longitude") or "").strip()
    city = cfg.get("aladhan_city") or "Berlin"
    country = cfg.get("aladhan_country") or "Germany"
    method = int(cfg.get("aladhan_method") or 13)

    if source == "mawaqit" and slug:
        effective_source = "mawaqit"
    elif source == "coords" and lat_str and lon_str:
        effective_source = "coords"
    else:
        effective_source = "aladhan"

    if not force_refresh:
        cached = _load_cache()
        if cached and cached.get("date") == today_str:
            if effective_source == "mawaqit" and cached.get("source") == "mawaqit" and cached.get("slug") == slug:
                return cached
            if (
                effective_source == "coords"
                and cached.get("source") == "coords"
                and str(cached.get("latitude") or "") == lat_str
                and str(cached.get("longitude") or "") == lon_str
                and cached.get("method") == method
            ):
                return cached
            if (
                effective_source == "aladhan"
                and cached.get("source") == "aladhan"
                and cached.get("city") == city
                and cached.get("country") == country
                and cached.get("method") == method
            ):
                return cached

    warning = ""
    if effective_source == "mawaqit":
        try:
            res = fetch_mawaqit(slug, tz_name=tz_name)
            _save_cache(res)
            return res
        except Exception as exc:
            warning = f"تعذر جلب مواقيت المسجد ({exc})؛ تم التحويل إلى Aladhan مؤقتاً."

    if effective_source == "coords":
        try:
            res = fetch_aladhan_coords(float(lat_str), float(lon_str), method=method, tz_name=tz_name)
            _save_cache(res)
            return res
        except Exception as exc:
            warning = f"تعذر جلب مواقيت الإحداثيات ({exc})؛ تم التحويل إلى المدينة مؤقتاً."

    try:
        res = fetch_aladhan(city, country, method=method, tz_name=tz_name)
        res["city"] = city
        res["country"] = country
        res["method"] = method
        if warning:
            res["warning"] = warning
        elif source == "mawaqit" and not slug:
            res["warning"] = "لم يُحدد مسجد على مواقيت بعد؛ تُعرض مواقيت Aladhan الافتراضية للمدينة."
        elif source == "coords" and (not lat_str or not lon_str):
            res["warning"] = "أدخل خط العرض والطول لاستخدام الإحداثيات؛ تُعرض مواقيت المدينة مؤقتاً."
        _save_cache(res)
        return res
    except Exception as exc:
        cached = _load_cache()
        if cached and cached.get("times"):
            cached["warning"] = f"تعذر الاتصال بالإنترنت ({exc})؛ تُعرض آخر مواقيت محفوظة."
            return cached
        raise
