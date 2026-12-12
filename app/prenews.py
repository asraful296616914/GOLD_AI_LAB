"""Demo pre-news signal (CPI / PPI / NFP) for gold. A guess, not a proven edge."""
import asyncio
import json
import logging
import time

from fastapi import APIRouter
from fastapi.responses import FileResponse

from app import analyst, ffcal

logger = logging.getLogger("gold-ai-lab.prenews")
router = APIRouter()
KEY = "prenews_signals"


def upcoming(now):
    """USD CPI/PPI/NFP releases, grouped by release time."""
    groups = {}
    for e in ffcal.STATE["events"]:
        t = e["title"]
        wanted = ("CPI" in t or "PPI" in t or "Non-Farm Employment" in t) and "ADP" not in t
        if e["currency"] == "USD" and wanted and e["time"] > now:
            groups.setdefault(e["time"], []).append(e)
    return groups


async def make_signal(ts, events):
    from app import main as m

    h1 = await m.fetch_analysis_history(m.GOLD_SYMBOL, "60", bars=160)
    data = {
        "events": [{k: e[k] for k in ("title", "forecast", "previous")} for e in events],
        "gold_h1_closes": [round(c["close"], 2) for c in h1[-48:]],
    }
    prompt = (
        "Search the web for leading indicators (ADP, jobless claims, ISM prices, oil), analyst previews "
        "and written podcast summaries about this US release. With the gold price trend, guess gold's direction "
        "in the 15 minutes after release. Say NO_TRADE if evidence is mixed. Never invent facts. "
        'Return ONLY JSON: {"direction":"UP|DOWN|NO_TRADE","confidence":0-100,"reason_bn":"2 short Bengali sentences"}\n'
        + json.dumps(data)
    )
    body = {"contents": [{"parts": [{"text": prompt}]}], "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.2}}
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
    for s in saved:
        if s["result"] is None and now > s["time"] + 1200:
            await score(s)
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
