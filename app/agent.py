"""Admin AI agent: chat with Gemini about today's market and everything the bot/website knows."""
import asyncio
import json
import logging
import time
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, HTTPException, Request

from app import gkeys

logger = logging.getLogger("gold-ai-lab.agent")
router = APIRouter()

MAX_MESSAGE = 2000
MAX_HISTORY = 12
MAX_TURN_CHARS = 3000

# (label, internal GET path, max characters kept). All data comes from the site's own endpoints.
SOURCES = (
    ("বাজারের বর্তমান অবস্থা ও ইন্ডিকেটর (XAU/USD)", "/api/market/analysis", 5000),
    ("সেশন ও AI নিউজ ব্রিফ", "/api/ai/context", 6000),
    ("অর্থনৈতিক ক্যালেন্ডার", "/api/ai/calendar", 4000),
    ("সাম্প্রতিক সিগন্যাল", "/api/ai/signals?limit=12&track=ALL", 5000),
    ("স্ট্র্যাটেজি পরিসংখ্যান (MAIN)", "/api/ai/stats?track=MAIN", 3000),
    ("স্ট্র্যাটেজি ল্যাব", "/api/ai/lab/strategies", 5000),
    ("পেপার ট্রেডিং ফলাফল (MAIN)", "/api/ai/paper?track=MAIN", 3500),
    ("সাম্প্রতিক AI রিভিউ", "/api/ai/reviews?limit=10", 3000),
    ("সর্বশেষ গবেষণা", "/api/ai/research/latest", 3000),
    ("পুরোনো নিউজ ব্রিফ", "/api/ai/news/history?limit=4", 3500),
    ("বটের স্ট্যাটাস", "/api/ai/status", 2500),
)

SYSTEM = (
    "তুমি GOLD AI LAB ওয়েবসাইট ও ট্রেডিং বটের অ্যাডমিন-সহকারী এআই এজেন্ট। "
    "ব্যবহারকারী এই সাইটের মালিক। সবসময় সহজ বাংলায় উত্তর দাও (ইন্ডিকেটর, সিগন্যাল ও টেকনিক্যাল শব্দ ইংরেজিতে রাখতে পারো)। "
    "বটের সিগন্যাল, স্ট্র্যাটেজি, উইন রেট, পেপার ট্রেড, নিউজ ব্রিফ, ক্যালেন্ডার বা বাজারের ইন্ডিকেটর নিয়ে প্রশ্ন হলে নিচের SITE DATA থেকে উত্তর দাও; "
    "ডেটায় যা নেই তা বানিয়ে বলবে না, বলবে 'এই তথ্য ডেটায় নেই'। "
    "আজকের বাজার, সোনার (XAU/USD) দাম বা সাম্প্রতিক খবর নিয়ে প্রশ্ন হলে প্রয়োজনে গুগল সার্চ ব্যবহার করে সর্বশেষ তথ্য আনো এবং সাইটের ডেটার সাথে মিলিয়ে বলো। "
    "উত্তর সংক্ষিপ্ত ও কাজের হবে। নির্দিষ্ট অর্থ বিনিয়োগের নিশ্চিত নির্দেশ দেবে না; এটা শিক্ষামূলক বিশ্লেষণ, আর ট্রেডে ঝুঁকি আছে এটা প্রাসঙ্গিক হলে মনে করিয়ে দেবে। "
    "কোনো API কী, পাসওয়ার্ড বা গোপন তথ্য প্রকাশ করবে না।"
)


def _clip(text, limit):
    return text if len(text) <= limit else text[:limit] + "…(কাটা হয়েছে)"


async def _fetch(client, label, path, limit):
    try:
        response = await client.get(path, timeout=25)
        if response.status_code != 200:
            return label, f"পাওয়া যায়নি (HTTP {response.status_code})"
        return label, _clip(json.dumps(response.json(), ensure_ascii=False, separators=(",", ":")), limit)
    except Exception as error:
        logger.warning("agent context %s failed: %s", path, type(error).__name__)
        return label, "পাওয়া যায়নি"


async def site_context(request: Request):
    transport = httpx.ASGITransport(app=request.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://internal") as client:
        parts = await asyncio.gather(*(_fetch(client, *item) for item in SOURCES))
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"এখনকার সময়: {now}"]
    for label, text in parts:
        lines.append(f"\n## {label}\n{text}")
    return "\n".join(lines)


def _contents(history, message):
    out = []
    for turn in (history or [])[-MAX_HISTORY:]:
        if not isinstance(turn, dict):
            continue
        role = "model" if turn.get("role") in ("model", "assistant", "ai") else "user"
        text = str(turn.get("text", "")).strip()[:MAX_TURN_CHARS]
        if not text:
            continue
        if out and out[-1]["role"] == role:
            out[-1]["parts"][0]["text"] += "\n" + text
        else:
            out.append({"role": role, "parts": [{"text": text}]})
    while out and out[0]["role"] != "user":
        out.pop(0)
    if out and out[-1]["role"] == "user":
        out[-1]["parts"][0]["text"] += "\n" + message
    else:
        out.append({"role": "user", "parts": [{"text": message}]})
    return out


def _reply_text(data):
    candidate = data["candidates"][0]
    parts = candidate["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip(), bool(candidate.get("groundingMetadata"))


@router.post("/api/admin/chat")
async def admin_chat(request: Request):
    payload = await gkeys._payload(request)
    gkeys._check_admin(payload)
    message = str(payload.get("message", "")).strip()[:MAX_MESSAGE]
    if not message:
        raise HTTPException(status_code=400, detail="প্রশ্ন লিখুন")

    from app import signals as sg

    context = await site_context(request)
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM + "\n\nSITE DATA:\n" + context}]},
        "contents": _contents(payload.get("history"), message),
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 2048},
        "tools": [{"google_search": {}}],
    }
    started = time.time()
    data, model, error = await gkeys.generate(body, sg.gemini_candidates(), sg.GEMINI_URL, timeout=80)
    if not data and "সব Gemini কী" not in (error or ""):
        # Search grounding may be unavailable for a model/key: answer from the site data alone.
        body.pop("tools", None)
        data, model, error = await gkeys.generate(body, sg.gemini_candidates(), sg.GEMINI_URL, timeout=80)
    if not data:
        raise HTTPException(status_code=502, detail=error or "Gemini উত্তর দেয়নি")
    try:
        text, grounded = _reply_text(data)
    except (KeyError, IndexError, TypeError):
        raise HTTPException(status_code=502, detail="Gemini উত্তর পড়া যায়নি")
    if not text:
        raise HTTPException(status_code=502, detail="Gemini ফাঁকা উত্তর দিয়েছে, আবার চেষ্টা করুন")
    sg.STATE["gemini_model"] = model
    return {"reply": text, "model": model, "searched": grounded, "seconds": round(time.time() - started, 1)}
