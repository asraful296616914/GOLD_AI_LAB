import asyncio
import hmac
import os
import re
import time
import logging
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

logger = logging.getLogger("gold-ai-lab.gkeys")
router = APIRouter()

# Railway Variables: GEMINI_API_KEY, GEMINI_API_KEY_2, GEMINI_API_KEY_3 (in this order).
# One key is used until its limit ends, then the next key takes over automatically.
ENV_NAMES = ("GEMINI_API_KEY",) + tuple(f"GEMINI_API_KEY_{i}" for i in range(2, 16))  # 15 keys
COOLDOWN = max(1, int(os.getenv("GEMINI_KEY_COOLDOWN_MINUTES", "15"))) * 60
BAD_KEY_COOLDOWN = 6 * 3600

STATE = {"current": 1}
# Slot 4 is the separate news key (saved from the News page). It is never part of _keys(),
# so only the news brief can use it, and the news brief uses nothing else once it is set.
NEWS_SLOT = len(ENV_NAMES) + 1
NEWS = {"key": "", "loaded": False}
NEWS_DDL = "CREATE TABLE IF NOT EXISTS ai_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
# Old keys start with AIza, new AI Studio keys with AQ. ; Google itself checks the key below.
NEWS_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~+=-]{19,299}$")
MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
USAGE = {
    slot: {"calls": 0, "last_status": None, "last_at": None, "cooldown_until": 0.0}
    for slot in range(1, NEWS_SLOT + 1)
}


def _keys():
    """[(slot, key)] for every key set in Railway Variables (duplicates ignored)."""
    out, seen = [], set()
    for slot, name in enumerate(ENV_NAMES, start=1):
        key = os.getenv(name, "").strip()
        if key and key not in seen:
            seen.add(key)
            out.append((slot, key))
    return out


async def load_news_key(force=False):
    """The news-only key: saved on the News page (database) or GEMINI_NEWS_API_KEY."""
    if NEWS["loaded"] and not force:
        return NEWS["key"]
    saved = ""
    try:
        from app import signals as sg

        await asyncio.to_thread(sg.db_exec, NEWS_DDL)
        rows = await asyncio.to_thread(sg.db_rows, "SELECT value FROM ai_settings WHERE key = 'gemini_news_key'")
        saved = (rows[0]["value"] if rows else "").strip()
        NEWS["loaded"] = True
    except Exception:
        logger.warning("Could not load the news Gemini key")
    NEWS["key"] = saved or os.getenv("GEMINI_NEWS_API_KEY", "").strip()
    return NEWS["key"]


def any_configured():
    return bool(_keys())


def _available(now=None):
    """Keys not cooling down, starting from the one currently in use."""
    now = now or time.time()
    keys = [(s, k) for s, k in _keys() if USAGE[s]["cooldown_until"] <= now]
    keys.sort(key=lambda item: (item[0] < STATE["current"], item[0]))
    return keys


def _cooldown(slot, seconds):
    USAGE[slot]["cooldown_until"] = time.time() + seconds


def record(slot, status_code):
    USAGE[slot]["calls"] += 1
    USAGE[slot]["last_status"] = status_code
    USAGE[slot]["last_at"] = int(time.time())


USAGE_DDL = (
    "CREATE TABLE IF NOT EXISTS gemini_usage (day TEXT NOT NULL, slot INTEGER NOT NULL, "
    "calls INTEGER NOT NULL DEFAULT 0, ok INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0, "
    "last_status INTEGER, last_at BIGINT, PRIMARY KEY (day, slot))"
)


def _quota_day():
    """Google counts the daily quota by Pacific time."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")


def _save_usage(slot, status_code):
    """Keep today's counts in the database so a redeploy does not reset them. Never breaks an AI call."""
    try:
        from app import signals as sg

        sg.db_exec(USAGE_DDL)
        ok = 1 if status_code == 200 else 0
        sg.db_exec(
            "INSERT INTO gemini_usage (day, slot, calls, ok, failed, last_status, last_at) "
            "VALUES (:day, :slot, 1, :ok, :failed, :status, :at) ON CONFLICT (day, slot) DO UPDATE SET "
            "calls = gemini_usage.calls + 1, ok = gemini_usage.ok + excluded.ok, "
            "failed = gemini_usage.failed + excluded.failed, last_status = excluded.last_status, "
            "last_at = excluded.last_at",
            {"day": _quota_day(), "slot": slot, "ok": ok, "failed": 1 - ok, "status": status_code,
             "at": int(time.time())},
        )
    except Exception:
        logger.warning("Could not save Gemini usage")


def _usage_today():
    from app import signals as sg

    sg.db_exec(USAGE_DDL)
    rows = sg.db_rows("SELECT * FROM gemini_usage WHERE day = :day", {"day": _quota_day()})
    return {row["slot"]: row for row in rows}


def _why(response):
    """Google's own reason for a 429 (which quota, per minute or per day, limit 0), shortened."""
    try:
        err = response.json().get("error", {})
        text = " ".join(str(err.get("message", "")).split())
        quota = [str(v.get("quotaMetric") or v.get("quotaId") or "") for d in err.get("details", []) if isinstance(d, dict)
                 for v in d.get("violations", []) if isinstance(v, dict)]
        return " [" + (text[:110] + (" | " + quota[0].split("/")[-1][:70] if quota and quota[0] else "")) + "]"
    except Exception:
        return ""



def _is_daily(response):
    """True when Google says the per-DAY quota of this key is used up."""
    try:
        return "PerDay" in response.text
    except Exception:
        return False


def _until_reset():
    """Seconds until the Gemini daily quota resets (midnight Pacific time)."""
    try:
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
        return max(60, int((nxt - now).total_seconds()))
    except Exception:
        return 6 * 3600


def _bad_key(response):
    if response.status_code in (401, 403):
        return True
    return response.status_code == 400 and "API_KEY_INVALID" in response.text


MAX_SERVER_ERRORS = 8      # stop after this many 5xx / timeouts in one call


async def generate(body, models, url_template, timeout=60, role="main"):
    """Call Gemini with automatic key rotation.

    Returns (data, model, error). Tries the current key on every model; when it is
    rate-limited (429) or invalid, it is paused and the next key is used.
    """
    news_key = await load_news_key() if role == "news" else ""
    if news_key:
        # news analysis with its own key: nothing else is used, and no other task uses this key
        if USAGE[NEWS_SLOT]["cooldown_until"] > time.time():
            return None, None, "নিউজ Gemini কী-র লিমিট শেষ, কিছুক্ষণ পরে আবার চেষ্টা হবে (429)"
        pool = [(NEWS_SLOT, news_key)]
    else:
        keys = _keys()
        if not keys:
            return None, None, "GEMINI_API_KEY সেট করা নেই"
        pool = _available()
        if not pool:
            return None, None, "সব Gemini কী-র লিমিট শেষ, কিছুক্ষণ পরে আবার চেষ্টা হবে (429)"

    last_error = "কোনো Gemini মডেল পাওয়া যায়নি"
    notes = []
    server_errors = 0
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for slot, key in pool:
                headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
                limited = False
                daily_hit, other_429 = False, False
                for model in models:
                    try:
                        response = await client.post(url_template.format(model=model), headers=headers, json=body)
                    except httpx.HTTPError as error:
                        server_errors += 1
                        last_error = f"{model}: সংযোগ/টাইমআউট ({type(error).__name__})"
                        notes.append(last_error)
                        if server_errors >= MAX_SERVER_ERRORS:
                            break
                        continue
                    record(slot, response.status_code)
                    await asyncio.to_thread(_save_usage, slot, response.status_code)
                    if response.status_code == 404:
                        last_error = f"{model}: মডেল নেই (404)"
                        notes.append(last_error)
                        continue
                    if response.status_code >= 500:
                        # Google-side overload (503 etc.): try the next model / key instead of giving up
                        server_errors += 1
                        last_error = f"{model}: Gemini ব্যস্ত ({response.status_code})"
                        notes.append(last_error)
                        if server_errors >= MAX_SERVER_ERRORS:
                            break
                        continue
                    if response.status_code == 429:
                        limited = True
                        if _is_daily(response):
                            daily_hit = True
                        else:
                            other_429 = True
                        last_error = f"{model}: লিমিট শেষ (429)" + _why(response)
                        notes.append(last_error)
                        continue
                    if _bad_key(response):
                        _cooldown(slot, BAD_KEY_COOLDOWN)
                        last_error = f"Gemini কী {slot} কাজ করছে না ({response.status_code})"
                        logger.warning("Gemini key %s rejected (%s), switching", slot, response.status_code)
                        limited = False
                        break
                    if response.status_code != 200:
                        return None, None, f"Gemini ত্রুটি {response.status_code} ({model})"
                    if slot != NEWS_SLOT:
                        if STATE["current"] != slot:
                            logger.info("Gemini key switched to %s", slot)
                        STATE["current"] = slot
                    return response.json(), model, None
                if limited:
                    _cooldown(slot, _until_reset() if (daily_hit and not other_429) else COOLDOWN)
                    logger.warning("Gemini key %s limit reached, switching to next key", slot)
                if server_errors >= MAX_SERVER_ERRORS:
                    break
        return None, None, "; ".join(dict.fromkeys(notes)) or last_error
    except Exception as error:
        logger.exception("Gemini call failed")
        return None, None, f"Gemini কল ব্যর্থ: {type(error).__name__}"


@router.get("/api/ai/gemini-keys")
async def keys_status():
    now = time.time()
    return {
        "active_slot": STATE["current"],
        "slots": [
            {
                "slot": slot, "configured": bool(NEWS["key"]) if slot == NEWS_SLOT else any(s == slot for s, _ in _keys()),
                "calls": USAGE[slot]["calls"], "last_status": USAGE[slot]["last_status"],
                "last_at": USAGE[slot]["last_at"],
                "paused_for_seconds": max(0, int(USAGE[slot]["cooldown_until"] - now)),
            }
            for slot in USAGE
        ],
    }


def _check_admin(payload):
    required = os.getenv("ADMIN_KEY", "")
    if not required:
        raise HTTPException(status_code=403, detail="আগে Railway Variables-এ ADMIN_KEY দিন, তারপর কী সেভ করা যাবে")
    if not hmac.compare_digest(str(payload.get("admin_key", "")), required):
        raise HTTPException(status_code=403, detail="অ্যাডমিন কী ভুল")


async def _payload(request):
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        raise HTTPException(status_code=400, detail="অনুরোধ পড়া যায়নি")


async def _store(value):
    from app import signals as sg

    await asyncio.to_thread(sg.db_exec, NEWS_DDL)
    await asyncio.to_thread(
        sg.db_exec,
        "INSERT INTO ai_settings (key, value) VALUES (:key, :value) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        {"key": "gemini_news_key", "value": value},
    )
    NEWS["key"], NEWS["loaded"] = value or os.getenv("GEMINI_NEWS_API_KEY", "").strip(), True
    USAGE[NEWS_SLOT]["cooldown_until"] = 0.0
    from app import analyst

    analyst.STATE["brief_at"] = 0  # build a fresh brief with the new key on the next cycle
    analyst.STATE["brief_error"] = None


@router.get("/api/ai/news-key")
async def news_key_status():
    key = await load_news_key()
    use = USAGE[NEWS_SLOT]
    return {
        "configured": bool(key), "hint": ("…" + key[-4:]) if key else "",
        "admin_missing": not bool(os.getenv("ADMIN_KEY", "")),
        "calls": use["calls"], "last_status": use["last_status"],
        "paused_for_seconds": max(0, int(use["cooldown_until"] - time.time())),
    }


@router.post("/api/ai/news-key/save")
async def news_key_save(request: Request):
    payload = await _payload(request)
    _check_admin(payload)
    key = str(payload.get("key", "")).strip().strip("\"'")
    if not NEWS_KEY_RE.match(key):
        raise HTTPException(status_code=400, detail="কী-র ফরম্যাট ঠিক নয়: ফাঁকা জায়গা ছাড়া শুধু কী-টা পেস্ট করুন (AIza… বা AQ.… দিয়ে শুরু)")
    try:  # lists one model: checks the key without using any generation quota
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(MODELS_URL, headers={"x-goog-api-key": key})
        if _bad_key(response):
            raise HTTPException(status_code=400, detail="Google এই কী গ্রহণ করেনি, কী ঠিক আছে কিনা দেখুন")
    except HTTPException:
        raise
    except Exception:
        logger.warning("News key check skipped (network)")
    await _store(key)
    return await news_key_status()


@router.post("/api/ai/news-key/clear")
async def news_key_clear(request: Request):
    payload = await _payload(request)
    _check_admin(payload)
    await _store("")
    return await news_key_status()


# ---------------------------------------------------------------- admin panel
ADMIN_PAGE = Path(__file__).resolve().parent.parent / "frontend" / "admin.html"


@router.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(ADMIN_PAGE, headers={"Cache-Control": "no-store"})


@router.post("/api/admin/gemini")
async def admin_gemini(request: Request):
    """How many Gemini keys are used today. Needs ADMIN_KEY; only the last 4 characters of a key are shown."""
    _check_admin(await _payload(request))
    used = await asyncio.to_thread(_usage_today)
    now = time.time()
    slots = list(_keys())
    news_key = await load_news_key()
    if news_key:
        slots.append((NEWS_SLOT, news_key))
    keys = []
    for slot, key in slots:
        row = used.get(slot) or {}
        keys.append({
            "slot": slot, "news": slot == NEWS_SLOT, "hint": key[-4:],
            "active": slot == STATE["current"],
            "calls": row.get("calls", 0), "ok": row.get("ok", 0), "failed": row.get("failed", 0),
            "last_status": row.get("last_status"), "last_at": row.get("last_at"),
            "paused_for_seconds": max(0, int(USAGE[slot]["cooldown_until"] - now)),
        })
    return {
        "day": _quota_day(), "total": len(keys),
        "used": sum(1 for k in keys if k["calls"]),
        "paused": sum(1 for k in keys if k["paused_for_seconds"]),
        "calls": sum(k["calls"] for k in keys), "ok": sum(k["ok"] for k in keys),
        "failed": sum(k["failed"] for k in keys), "keys": keys,
    }
