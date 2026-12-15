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

from app import groqkeys

logger = logging.getLogger("gold-ai-lab.gkeys")
router = APIRouter()

# Railway Variables: GEMINI_API_KEY, GEMINI_API_KEY_2, ... GEMINI_API_KEY_15.
# Rules: every key stays in use until Google answers 429. Then only that key+model rests (the time Google
# asks for, or until the daily reset if the per-day quota is gone) and comes back by itself.
# There is no own daily cap and no fail-streak ban. Only a key Google rejects is set aside for the day.
ENV_NAMES = ("GEMINI_API_KEY",) + tuple(f"GEMINI_API_KEY_{i}" for i in range(2, 16))  # 15 keys
MAX_ERRORS = 12        # most timeouts / 5xx one call may sit through
MAX_SECONDS = 90       # most time one call may spend on Gemini
RESTS = {}             # (slot, model, grounded) -> unix time until which it is skipped

STATE = {"current": 1}
SEED = {"day": ""}
USAGE = {
    slot: {"calls": 0, "last_status": None, "last_at": None, "last_error": "",
           "bench_until": 0.0, "bench_reason": "", "rest_until": 0.0, "ok_today": 0, "day": ""}
    for slot in range(1, len(ENV_NAMES) + 1)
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


def any_configured():
    return bool(_keys())


def _roll_day():
    """New Google quota day: every key starts fresh."""
    day = _quota_day()
    for use in USAGE.values():
        if use["day"] != day:
            use.update(day=day, ok_today=0, rest_until=0.0, bench_until=0.0, bench_reason="")
            RESTS.clear()


async def _seed():
    """After a restart, pick up today's successful-call counts from the database once."""
    day = _quota_day()
    if SEED["day"] == day:
        return
    SEED["day"] = day
    try:
        rows = await asyncio.to_thread(_usage_today)
    except Exception:
        logger.warning("Could not load today's Gemini usage")
        return
    for slot, row in rows.items():
        if slot in USAGE:
            USAGE[slot]["ok_today"] = max(USAGE[slot]["ok_today"], int(row.get("ok") or 0))


def _available(now=None):
    """Keys that are not set aside today, starting from the one currently in use."""
    now = now or time.time()
    keys = [(s, k) for s, k in _keys() if USAGE[s]["bench_until"] <= now]
    keys.sort(key=lambda item: (item[0] < STATE["current"], item[0]))
    return keys


def _bench(slot, reason, seconds=None):
    """Set a key aside until the daily reset."""
    USAGE[slot]["bench_until"] = time.time() + (seconds if seconds is not None else _until_reset())
    USAGE[slot]["bench_reason"] = reason
    logger.warning("Gemini key %s set aside for today: %s", slot, reason)


def _rest_seconds(response):
    if _is_daily(response):
        return _until_reset()
    found = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', response.text)
    return max(5.0, float(found.group(1))) if found else 60.0


def record(slot, status_code, reason=""):
    USAGE[slot]["calls"] += 1
    USAGE[slot]["last_status"] = status_code
    USAGE[slot]["last_at"] = int(time.time())
    USAGE[slot]["last_error"] = reason.strip()[:520] if status_code != 200 else ""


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
    """Google's own reason for an error (which quota, which model, the limit value), shortened."""
    try:
        err = response.json().get("error", {})
        text = " ".join(str(err.get("message", "")).split())
        extra = []
        for d in err.get("details", []):
            if not isinstance(d, dict):
                continue
            for v in d.get("violations", []):
                if not isinstance(v, dict):
                    continue
                dims = v.get("quotaDimensions") if isinstance(v.get("quotaDimensions"), dict) else {}
                parts = [str(v.get("quotaMetric") or v.get("quotaId") or "").split("/")[-1][:70],
                         "model " + str(dims["model"]) if dims.get("model") else "",
                         "limit " + str(v["quotaValue"]) if v.get("quotaValue") is not None else ""]
                extra.append(" ".join(p for p in parts if p))
        return " [" + text[:260] + (" | " + "; ".join(dict.fromkeys(extra))[:200] if extra else "") + "]"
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




async def generate(body, models, url_template, timeout=60, role="main", max_seconds=None):
    """Gemini first; if it fails, Groq (only for requests without Google Search)."""
    data, model, error = await _gemini_generate(body, models, url_template, timeout, role, max_seconds)
    if data or body.get("tools"):
        return data, model, error
    backup, backup_model, backup_error = await groqkeys.generate(body, timeout)
    if backup:
        return backup, backup_model, None
    return None, None, error


async def _gemini_generate(body, models, url_template, timeout=60, role="main", max_seconds=None):
    """Call Gemini with key rotation (role is kept only for old callers).

    Returns (data, model, error). See the rules at the top of this file.
    """
    if not _keys():
        return None, None, "GEMINI_API_KEY সেট করা নেই"
    _roll_day()
    await _seed()
    pool = _available()
    if not pool:
        return None, None, "সব Gemini কী-র লিমিট শেষ বা আজকের জন্য বাদ (Google কী গ্রহণ করছে না, অ্যাডমিন প্যানেল দেখুন)"

    # Google Search grounding has its own quota, so its rests are kept apart from normal calls.
    grounded = bool(body.get("tools"))
    notes, errors, last_error = [], 0, "সব Gemini কী বিশ্রামে (429), সময় হলে নিজে থেকে ফিরবে"
    missing, deadline = set(), time.time() + (max_seconds or MAX_SECONDS)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for slot, key in pool:
                headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
                for model in list(models):
                    if errors >= (3 if grounded else MAX_ERRORS) or time.time() > deadline:
                        return None, None, "; ".join(dict.fromkeys(notes)) or last_error
                    if model in missing or RESTS.get((slot, model, grounded), 0) > time.time():
                        continue
                    try:
                        response = await client.post(url_template.format(model=model), headers=headers, json=body)
                    except httpx.HTTPError as error:
                        errors += 1
                        notes.append(f"{model}: সংযোগ/টাইমআউট ({type(error).__name__})")
                        continue
                    code = response.status_code
                    record(slot, code, _why(response) if code != 200 else "")
                    await asyncio.to_thread(_save_usage, slot, code)
                    if code == 200:
                        USAGE[slot]["ok_today"] += 1
                        USAGE[slot]["rest_until"] = 0.0
                        STATE["current"] = slot
                        return response.json(), model, None
                    if code == 404:
                        missing.add(model)
                        notes.append(f"{model}: মডেল নেই (404)")
                    elif _bad_key(response):
                        _bench(slot, "Google কী গ্রহণ করছে না (" + str(code) + ")")
                        notes.append(f"Gemini কী {slot} কাজ করছে না ({code})")
                        break
                    elif code == 429:
                        seconds = _rest_seconds(response)
                        RESTS[(slot, model, grounded)] = time.time() + seconds
                        if not grounded:
                            USAGE[slot]["rest_until"] = time.time() + seconds
                        notes.append(f"{model}: লিমিট শেষ (429)" + _why(response))
                    elif code >= 500:
                        errors += 1
                        notes.append(f"{model}: Gemini ব্যস্ত ({code})")
                    else:
                        return None, None, f"Gemini ত্রুটি {code} ({model})"
        return None, None, "; ".join(dict.fromkeys(notes[-4:])) or last_error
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
                "slot": slot, "configured": any(s == slot for s, _ in _keys()),
                "calls": USAGE[slot]["calls"], "last_status": USAGE[slot]["last_status"],
                "last_at": USAGE[slot]["last_at"],
                "paused_for_seconds": max(0, int(max(USAGE[slot]["bench_until"], USAGE[slot]["rest_until"]) - now)),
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
    keys = []
    for slot, key in slots:
        row = used.get(slot) or {}
        keys.append({
            "slot": slot, "hint": key[-4:],
            "active": slot == STATE["current"],
            "calls": row.get("calls", 0), "ok": row.get("ok", 0), "failed": row.get("failed", 0),
            "last_status": row.get("last_status"), "last_at": row.get("last_at"),
            "paused_for_seconds": max(0, int(max(USAGE[slot]["bench_until"], USAGE[slot]["rest_until"]) - now)),
            "benched": max(USAGE[slot]["bench_until"], USAGE[slot]["rest_until"]) > now,
            "bench_reason": USAGE[slot]["bench_reason"] or ("429, বিশ্রামে" if USAGE[slot]["rest_until"] > now else ""),
            "ok_today": max(USAGE[slot]["ok_today"], row.get("ok", 0)),
            "last_error": USAGE[slot].get("last_error", ""),
        })
    return {
        "groq": groqkeys.status(),
        "day": _quota_day(), "total": len(keys),
        "used": sum(1 for k in keys if k["calls"]),
        "paused": sum(1 for k in keys if k["benched"]),
        "calls": sum(k["calls"] for k in keys), "ok": sum(k["ok"] for k in keys),
        "failed": sum(k["failed"] for k in keys), "keys": keys,
    }


@router.post("/api/admin/gemini-reset")
async def admin_gemini_reset(request: Request):
    """Bring back every key that was set aside for today (the daily call count is kept)."""
    _check_admin(await _payload(request))
    n = 0
    for use in USAGE.values():
        if use["bench_until"] or use["rest_until"]:
            n += 1
        use.update(bench_until=0.0, bench_reason="", rest_until=0.0)
    RESTS.clear()
    return {"reset": n}
