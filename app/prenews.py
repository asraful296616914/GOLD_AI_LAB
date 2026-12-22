"""Demo pre-news signal for gold, for every high-impact USD release (CPI, PPI, NFP, Core PCE, GDP, FOMC ...). A guess, not a proven edge."""
import asyncio
import html
import json
import logging
import os
import re
import time

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from app import analyst, ffcal, gkeys, notify

logger = logging.getLogger("gold-ai-lab.prenews")
router = APIRouter()
KEY = "prenews_signals"


def upcoming(now):
    """All high-impact USD releases (CPI, PPI, NFP, Core PCE, GDP, FOMC ...), grouped by release time."""
    groups = {}
    for e in ffcal.STATE["events"]:
        if e["currency"] == "USD" and e["impact"] == "HIGH" and e["time"] > now:
            groups.setdefault(e["time"], []).append(e)
    return groups


# ---------------------------------------------------------------- own Gemini key (news signals only)
# Saved from the admin panel. When set, the news signal uses ONLY this key: no other part of the app reads it,
# and the news signal never touches the shared GEMINI_API_KEY pool. When not set, the shared pool is used as before.
KEY_NAME = "prenews_gemini_key"
KEY_RE = re.compile(r"^[\x21-\x7e]{20,200}$")  # printable, no spaces; real validity is checked by the test button
SETTINGS_DDL = "CREATE TABLE IF NOT EXISTS ai_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
KEY_STATS = {"calls": 0, "ok": 0, "failed": 0, "last_status": None, "last_at": None, "last_error": ""}
KEY_TEST = {"at": 0.0}


def _sg():
    from app import signals as sg

    return sg


async def get_key():
    sg = _sg()
    try:
        await asyncio.to_thread(sg.db_exec, SETTINGS_DDL)
        rows = await asyncio.to_thread(sg.db_rows, "SELECT value FROM ai_settings WHERE key = :k", {"k": KEY_NAME})
        return (rows[0]["value"] or "").strip() if rows else ""
    except Exception:
        logger.warning("Could not load the news-signal API key")
        return ""


async def set_key(value):
    sg = _sg()
    await asyncio.to_thread(sg.db_exec, SETTINGS_DDL)
    await asyncio.to_thread(
        sg.db_exec,
        "INSERT INTO ai_settings (key, value) VALUES (:k, :v) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        {"k": KEY_NAME, "v": value},
    )


def _note(status, reason=""):
    KEY_STATS["calls"] += 1
    KEY_STATS["last_status"] = status
    KEY_STATS["last_at"] = int(time.time())
    if status == 200:
        KEY_STATS["ok"] += 1
        KEY_STATS["last_error"] = ""
    else:
        KEY_STATS["failed"] += 1
        KEY_STATS["last_error"] = str(reason)[:300]


async def gemini_with_key(body, key):
    """One Gemini call with ONLY the news-signal key. Returns (result, error) like analyst.gemini_post."""
    sg = _sg()
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    error = "Gemini উত্তর দেয়নি"
    try:
        async with httpx.AsyncClient(timeout=70) as client:
            for model in sg.gemini_candidates():
                response = await client.post(sg.GEMINI_URL.format(model=model), headers=headers, json=body)
                code = response.status_code
                _note(code, "" if code == 200 else f"{model}: " + " ".join(response.text.split())[:240])
                if code == 200:
                    try:
                        candidate = response.json()["candidates"][0]
                        text = "".join(p.get("text", "") for p in candidate["content"]["parts"] if not p.get("thought"))
                    except (KeyError, IndexError, TypeError, ValueError):
                        error = "Gemini উত্তর পড়া যায়নি"
                        continue
                    return {"text": text, "model": model, "grounded": bool(candidate.get("groundingMetadata"))}, None
                if code in (401, 403) or (code == 400 and "API_KEY_INVALID" in response.text):
                    return None, f"নিউজ সিগন্যালের এপিআই কী গ্রহণ করছে না ({code})"
                error = f"{model}: HTTP {code}"
                if code not in (404, 429) and code < 500:
                    break
    except httpx.HTTPError as exc:
        error = f"সংযোগ/টাইমআউট ({type(exc).__name__})"
        _note(None, error)
    return None, error


async def make_signal(ts, events):
    from app import main as m

    h1 = await m.fetch_analysis_history(m.GOLD_SYMBOL, "60", bars=160)
    data = {
        "events": [{k: e[k] for k in ("title", "forecast", "previous")} for e in events],
        "gold_h1_closes": [round(c["close"], 2) for c in h1[-48:]],
    }
    prompt = (
        "Search the web for relevant leading indicators, analyst previews and written podcast summaries about this "
        "US release (for example ADP, jobless claims, ISM, oil, Fed commentary). With the gold price trend, guess gold's direction "
        "in the 15 minutes after release. Say NO_TRADE if evidence is mixed. Never invent facts. "
        'Return ONLY JSON: {"direction":"UP|DOWN|NO_TRADE","confidence":0-100,"reason_bn":"2 short Bengali sentences"}\n'
        + json.dumps(data)
    )
    body = {"contents": [{"parts": [{"text": prompt}]}], "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.2}}
    key = await get_key()
    if key:
        result, error = await gemini_with_key(body, key)
    else:
        result, error = await analyst.gemini_post(body)
    if not result or not result["grounded"]:
        logger.warning("pre-news signal skipped: %s", error or "no web search")
        return None
    p = analyst.parse_json(result["text"]) or {}
    if p.get("direction") not in ("UP", "DOWN", "NO_TRADE"):
        return None
    return {"time": ts, "title": ", ".join(e["title"] for e in events), "direction": p["direction"],
            "confidence": p.get("confidence"), "reason": str(p.get("reason_bn", ""))[:400],
            "locked_at": int(time.time()), "result": None}


async def score(sig):
    """Compare gold at release with gold 15 minutes later."""
    from app import main as m

    candles = await m.fetch_analysis_history(m.GOLD_SYMBOL, "5", bars=600)
    window = [c for c in candles if sig["time"] <= c["time"] < sig["time"] + 900]
    if len(window) < 3:
        return
    move = window[-1]["close"] - window[0]["open"]
    sig["move"] = round(move, 2)
    if sig["direction"] == "NO_TRADE":
        sig["result"] = "SKIP"
    else:
        sig["result"] = "WIN" if (move > 0) == (sig["direction"] == "UP") and move != 0 else "LOSS"


def message(sig, result=False):
    """Telegram card (HTML parse mode)."""
    side = {"UP": "🟢 <b>GOLD ⬆️ UP</b>", "DOWN": "🔴 <b>GOLD ⬇️ DOWN</b>"}.get(sig["direction"], "⚪ <b>NO TRADE</b>")
    when = time.strftime("%d-%m-%Y · %I:%M %p", time.gmtime(sig["time"] + 6 * 3600))
    lines = ["⚡ <b>GOLD AI LAB</b> | " + ("নিউজ রেজাল্ট" if result else "নিউজ সিগন্যাল"),
             "━━━━━━━━━━━━━━",
             f"📰 <b>{html.escape(sig['title'])}</b>", f"🕒 {when} (BD)", "", side]
    if result:
        badge = {"WIN": "✅ <b>WIN</b>", "LOSS": "❌ <b>LOSS</b>"}.get(sig["result"], "⏸ <b>SKIP</b>")
        lines += [f"{badge}  |  ১৫ মিনিটে মুভ: <code>{sig['move']:+.2f}$</code>"]
    else:
        try:
            pct = max(0, min(100, int(sig["confidence"])))
        except (TypeError, ValueError):
            pct = 0
        filled = round(pct / 10)
        lines += [f"📊 কনফিডেন্স: <code>{'▰' * filled}{'▱' * (10 - filled)}</code> {pct}%",
                  "", f"<blockquote>{html.escape(sig['reason'])}</blockquote>",
                  "<i>AI অনুমান · নিউজে ঝুঁকি বেশি</i>"]
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "")
    if domain:
        lines += ["", f'🔗 <a href="https://{domain}/prenews">ড্যাশবোর্ডে দেখুন</a>']
    return "\n".join(lines)


async def push(sig, result=False):
    cfg = await notify.load_settings()
    if cfg.get("notify_result" if result else "notify_new", True):
        ok, error = await notify.send(message(sig, result), cfg)
        if not ok:
            logger.warning("pre-news telegram failed: %s", error)


async def tick():
    await ffcal.refresh()
    saved = await ffcal.kv_get(KEY) or []
    now = int(time.time())
    done = {s["time"] for s in saved}
    for ts, events in upcoming(now).items():
        # locked once, 30-60 minutes before release
        if ts not in done and 1800 <= ts - now <= 3600:
            sig = await make_signal(ts, events)
            if sig and sig["locked_at"] <= ts - 1500:
                saved.append(sig)
                await ffcal.kv_set(KEY, saved[-200:])
                await push(sig)
    for s in saved:
        if s["result"] is None and now > s["time"] + 1200:
            await score(s)
            if s["result"]:
                await ffcal.kv_set(KEY, saved[-200:])
                await push(s, result=True)
    await ffcal.kv_set(KEY, saved[-200:])


async def loop():
    while True:
        try:
            await tick()
        except Exception:
            logger.exception("pre-news tick failed")
        await asyncio.sleep(300)


@router.get("/api/ai/prenews")
async def prenews():
    saved = await ffcal.kv_get(KEY) or []
    wins = sum(s["result"] == "WIN" for s in saved)
    total = wins + sum(s["result"] == "LOSS" for s in saved)
    nxt = [{"time": t, "title": ", ".join(e["title"] for e in ev)}
           for t, ev in sorted(upcoming(int(time.time())).items())]
    return {"signals": saved[::-1][:30], "next": nxt, "wins": wins, "total": total}


@router.get("/prenews", include_in_schema=False)
async def page():
    from app import main as m

    return FileResponse(m.FRONTEND_DIR / "prenews.html")


# ---------------------------------------------------------------- admin: news-signal API key
async def _key_status():
    key = await get_key()
    return {"configured": bool(key), "hint": key[-4:] if key else "", **KEY_STATS}


@router.post("/api/admin/prenews-key")
async def prenews_key_status(request: Request):
    gkeys._check_admin(await gkeys._payload(request))
    return await _key_status()


@router.post("/api/admin/prenews-key/save")
async def prenews_key_save(request: Request):
    payload = await gkeys._payload(request)
    gkeys._check_admin(payload)
    key = str(payload.get("api_key", "")).strip()
    if not KEY_RE.match(key):
        raise HTTPException(status_code=400, detail="এপিআই কী-তে স্পেস/নতুন লাইন বা অদ্ভুত অক্ষর আছে, অথবা খুব ছোট। শুধু কী-টা কপি করে বসান")
    await set_key(key)
    KEY_STATS.update(calls=0, ok=0, failed=0, last_status=None, last_at=None, last_error="")
    return await _key_status()


@router.post("/api/admin/prenews-key/clear")
async def prenews_key_clear(request: Request):
    gkeys._check_admin(await gkeys._payload(request))
    await set_key("")
    return await _key_status()


@router.post("/api/admin/prenews-key/test")
async def prenews_key_test(request: Request):
    gkeys._check_admin(await gkeys._payload(request))
    key = await get_key()
    if not key:
        raise HTTPException(status_code=400, detail="আগে এপিআই কী সেভ করুন")
    if time.time() - KEY_TEST["at"] < 10:
        raise HTTPException(status_code=429, detail="কয়েক সেকেন্ড পরে আবার চেষ্টা করুন")
    KEY_TEST["at"] = time.time()
    body = {"contents": [{"parts": [{"text": "Reply with the single word OK."}]}], "generationConfig": {"temperature": 0}}
    result, error = await gemini_with_key(body, key)
    return {"ok": bool(result), "error": error, "model": (result or {}).get("model")}
