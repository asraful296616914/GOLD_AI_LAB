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
# Rules: a failed call is retried on the SAME key up to TRIES_PER_KEY times, then the next key is used
# at once (no waiting time). A key that fails FAIL_STREAK_LIMIT rounds in a row, is rejected by Google,
# or has used DAILY_LIMIT successful calls today is set aside until the daily reset.
ENV_NAMES = ("GEMINI_API_KEY",) + tuple(f"GEMINI_API_KEY_{i}" for i in range(2, 16))  # 15 keys
DAILY_LIMIT = max(1, int(os.getenv("GEMINI_KEY_DAILY_LIMIT", "100")))
TRIES_PER_KEY = max(1, int(os.getenv("GEMINI_TRIES_PER_KEY", "3")))
FAIL_STREAK_LIMIT = max(1, int(os.getenv("GEMINI_KEY_FAIL_STREAK", "3")))
MAX_TOTAL_TRIES = 12  # most Gemini requests one call may make (keeps a call from running for minutes)

STATE = {"current": 1}
SEED = {"day": ""}
USAGE = {
    slot: {"calls": 0, "last_status": None, "last_at": None, "last_error": "",
           "bench_until": 0.0, "bench_reason": "", "streak": 0, "ok_today": 0, "day": ""}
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
            use.update(day=day, ok_today=0, streak=0, bench_until=0.0, bench_reason="")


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
            if USAGE[slot]["ok_today"] >= DAILY_LIMIT:
                _bench(slot, f"আজকের {DAILY_LIMIT}টা কল শেষ")


def _available(now=None):
    """Keys that are not set aside today, starting from the one currently in use."""
    now = now or time.time()
    keys = [(s, k) for s, k in _keys() if USAGE[s]["bench_until"] <= now and USAGE[s]["ok_today"] < DAILY_LIMIT]
    keys.sort(key=lambda item: (item[0] < STATE["current"], item[0]))
    return keys


def _bench(slot, reason, seconds=None):
    """Set a key aside until the daily reset."""
    USAGE[slot]["bench_until"] = time.time() + (seconds if seconds is not None else _until_reset())
    USAGE[slot]["bench_reason"] = reason
    logger.warning("Gemini key %s set aside for today: %s", slot, reason)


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




async def generate(body, models, url_template, timeout=60, role="main"):
    """Gemini first; if it fails, Groq (only for requests without Google Search)."""
    data, model, error = await _gemini_generate(body, models, url_template, timeout, role)
    if data or body.get("tools"):
        return data, model, error
    backup, backup_model, backup_error = await groqkeys.generate(body, timeout)
    if backup:
        return backup, backup_model, None
    return None, None, error


async def _gemini_generate(body, models, url_template, timeout=60, role="main"):
    """Call Gemini with key rotation (role is kept only for old callers; every task uses the same keys).

    Returns (data, model, error). A failed call is retried on the same key (TRIES_PER_KEY times),
    then the next key is used straight away. Keys that keep failing, are rejected, or reached
    DAILY_LIMIT successful calls are set aside for the rest of the day.
    """
    if not _keys():
        return None, None, "GEMINI_API_KEY সেট করা নেই"
    _roll_day()
    await _seed()
    pool = _available()
    if not pool:
        return None, None, "সব Gemini কী-র লিমিট শেষ বা আজকের জন্য বাদ (অ্যাডমিন প্যানেল থেকে রিসেট করা যাবে)"

    # Google Search grounding has its own, much smaller quota than normal calls, so a failure of such a
    # request says nothing about the key: it gets a small try budget and never counts against a key.
    grounded = bool(body.get("tools"))
    budget = TRIES_PER_KEY if grounded else MAX_TOTAL_TRIES
    notes, total, last_error = [], 0, "কোনো Gemini মডেল পাওয়া যায়নি"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for slot, key in pool:
                if total >= budget:
                    break
                headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
                usable, tries = list(models), 0
                while tries < TRIES_PER_KEY and usable and total < budget:
                    model = usable[tries % len(usable)]
                    try:
                        response = await client.post(url_template.format(model=model), headers=headers, json=body)
                    except httpx.HTTPError as error:
                        tries += 1
                        total += 1
                        last_error = f"{model}: সংযোগ/টাইমআউট ({type(error).__name__})"
                        notes.append(last_error)
                        await asyncio.sleep(0.4)
                        continue
                    record(slot, response.status_code, _why(response) if response.status_code != 200 else "")
                    await asyncio.to_thread(_save_usage, slot, response.status_code)
                    code = response.status_code
                    if code == 404:
                        # this model does not exist: not the key's fault, so it is not a try
                        usable.remove(model)
                        last_error = f"{model}: মডেল নেই (404)"
                        notes.append(last_error)
                        continue
                    if _bad_key(response):
                        _bench(slot, "Google কী গ্রহণ করছে না (" + str(code) + ")")
                        last_error = f"Gemini কী {slot} কাজ করছে না ({code})"
                        tries = -1
                        break
                    if code == 200:
                        use = USAGE[slot]
                        use["ok_today"] += 1
                        use["streak"] = 0
                        if use["ok_today"] >= DAILY_LIMIT:
                            _bench(slot, f"আজকের {DAILY_LIMIT}টা কল শেষ")
                        if STATE["current"] != slot:
                            logger.info("Gemini key switched to %s", slot)
                        STATE["current"] = slot
                        return response.json(), model, None
                    if code == 429 or code >= 500:
                        tries += 1
                        total += 1
                        last_error = f"{model}: " + ("লিমিট শেষ (429)" + _why(response) if code == 429 else f"Gemini ব্যস্ত ({code})")
                        notes.append(last_error)
                        await asyncio.sleep(0.4)
                        continue
                    return None, None, f"Gemini ত্রুটি {code} ({model})"
                if tries > 0 and not grounded:  # this key failed every try of this round
                    use = USAGE[slot]
                    use["streak"] += 1
                    if use["streak"] >= FAIL_STREAK_LIMIT:
                        _bench(slot, f"{FAIL_STREAK_LIMIT} বার টানা ব্যর্থ, আজকের জন্য বাদ")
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
                "slot": slot, "configured": any(s == slot for s, _ in _keys()),
                "calls": USAGE[slot]["calls"], "last_status": USAGE[slot]["last_status"],
                "last_at": USAGE[slot]["last_at"],
                "paused_for_seconds": max(0, int(USAGE[slot]["bench_until"] - now)),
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
            "paused_for_seconds": max(0, int(USAGE[slot]["bench_until"] - now)),
            "benched": USAGE[slot]["bench_until"] > now or max(USAGE[slot]["ok_today"], row.get("ok", 0)) >= DAILY_LIMIT,
            "bench_reason": USAGE[slot]["bench_reason"] or (f"আজকের {DAILY_LIMIT}টা কল শেষ" if row.get("ok", 0) >= DAILY_LIMIT else ""),
            "ok_today": max(USAGE[slot]["ok_today"], row.get("ok", 0)),
            "last_error": USAGE[slot].get("last_error", ""),
        })
    return {
        "day": _quota_day(), "daily_limit": DAILY_LIMIT, "total": len(keys),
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
        if use["bench_until"] or use["streak"]:
            n += 1
        use.update(bench_until=0.0, bench_reason="", streak=0)
    return {"reset": n}
