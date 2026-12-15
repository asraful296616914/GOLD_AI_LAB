"""Admin AI agent: Groq chats about today's market using only what the site stored (Gemini gathers the news in the background)."""
import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, HTTPException, Request

from app import gkeys, groqkeys

logger = logging.getLogger("gold-ai-lab.agent")
router = APIRouter()

MAX_MESSAGE = 2000
MAX_HISTORY = 12
MAX_TURN_CHARS = 3000
GROQ_HISTORY = 6
GROQ_TURN_CHARS = 900
GROQ_MAX_TOKENS = 1500
# chat uses the fast models only (the thinking-heavy Qwen model is for background work)
CHAT_MODELS = [m.strip() for m in os.getenv("GROQ_CHAT_MODELS", "openai/gpt-oss-120b,openai/gpt-oss-20b").split(",") if m.strip()]

# (label, internal GET path, max characters kept). All data comes from the site's own endpoints.
SOURCES = (
    ("সেশন, AI নিউজ ব্রিফ, তেল/ডলার/ইল্ড (Gemini এনে রেখেছে)", "/api/ai/context", 2600),
    ("বাজারের বর্তমান অবস্থা ও ইন্ডিকেটর (XAU/USD)", "/api/market/analysis", 1800),
    ("অর্থনৈতিক ক্যালেন্ডার", "/api/ai/calendar", 1200),
    ("সাম্প্রতিক সিগন্যাল", "/api/ai/signals?limit=6&track=ALL", 1200),
    ("স্ট্র্যাটেজি পরিসংখ্যান (MAIN)", "/api/ai/stats?track=MAIN", 700),
    ("পেপার ট্রেডিং ফলাফল (MAIN)", "/api/ai/paper?track=MAIN", 700),
    ("সর্বশেষ গবেষণা (Gemini)", "/api/ai/research/latest", 900),
    ("পুরোনো নিউজ ব্রিফ (Gemini)", "/api/ai/news/history?limit=2", 1200),
    ("সাম্প্রতিক AI রিভিউ", "/api/ai/reviews?limit=4", 700),
    ("বটের স্ট্যাটাস", "/api/ai/status", 500),
)

TIME_KEYS = {"generated_at", "created_at", "time", "closed_at", "last_candle", "updated_at"}


def _readable(value):
    """Unix times in the data become readable UTC times, so the model can tell how fresh a fact is."""
    if isinstance(value, dict):
        return {k: (datetime.fromtimestamp(v, timezone.utc).strftime("%m-%d %H:%M")
                    if k in TIME_KEYS and isinstance(v, int) and 1_500_000_000 < v < 2_500_000_000 else _readable(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_readable(v) for v in value]
    return value


SYSTEM = (
    "তুমি GOLD AI LAB ওয়েবসাইট ও ট্রেডিং বটের অ্যাডমিন-সহকারী এআই এজেন্ট। "
    "ব্যবহারকারী এই সাইটের মালিক। সবসময় সহজ বাংলায় উত্তর দাও (ইন্ডিকেটর, সিগন্যাল ও টেকনিক্যাল শব্দ ইংরেজিতে রাখতে পারো)। "
    "তোমার নিজের ইন্টারনেট সার্চ নেই। বটের সিগন্যাল, স্ট্র্যাটেজি, উইন রেট, পেপার ট্রেড, নিউজ ব্রিফ, ক্যালেন্ডার, তেল/ডলার/ইল্ড বা বাজারের ইন্ডিকেটর নিয়ে প্রশ্ন হলে শুধু নিচের SITE DATA থেকে উত্তর দাও। "
    "খবর ও বাজারের তথ্য Gemini ব্যাকগ্রাউন্ডে এনে সাইটে রেখেছে; উত্তরে তার তৈরির সময় (ডেটায় দেওয়া আছে) উল্লেখ করো, পুরোনো হলে সেটাও বলো। "
    "ডেটায় যা নেই তা বানিয়ে বলবে না, বলবে 'এই তথ্য সাইটের ডেটায় নেই'; সংখ্যা ও দাম নিজে থেকে অনুমান করবে না। "
    "উত্তর সংক্ষিপ্ত ও কাজের হবে। নির্দিষ্ট অর্থ বিনিয়োগের নিশ্চিত নির্দেশ দেবে না; এটা শিক্ষামূলক বিশ্লেষণ, আর ট্রেডে ঝুঁকি আছে এটা প্রাসঙ্গিক হলে মনে করিয়ে দেবে। "
    "কোনো API কী, পাসওয়ার্ড বা গোপন তথ্য প্রকাশ করবে না।"
)


def _clip(text, limit):
    return text if len(text) <= limit else text[:limit] + "…(কাটা হয়েছে)"


async def _fetch(client, label, path, limit, scale=1.0):
    limit = int(limit * scale)
    try:
        response = await client.get(path, timeout=25)
        if response.status_code != 200:
            return label, f"পাওয়া যায়নি (HTTP {response.status_code})"
        return label, _clip(json.dumps(_readable(response.json()), ensure_ascii=False, separators=(",", ":")), limit)
    except Exception as error:
        logger.warning("agent context %s failed: %s", path, type(error).__name__)
        return label, "পাওয়া যায়নি"


async def site_context(request: Request, scale=1.0):
    transport = httpx.ASGITransport(app=request.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://internal") as client:
        parts = await asyncio.gather(*(_fetch(client, *item, scale) for item in SOURCES))
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"এখনকার সময়: {now}"]
    for label, text in parts:
        lines.append(f"\n## {label}\n{text}")
    return "\n".join(lines)


def _contents(history, message, keep=MAX_HISTORY, chars=MAX_TURN_CHARS):
    out = []
    for turn in (history or [])[-keep:]:
        if not isinstance(turn, dict):
            continue
        role = "model" if turn.get("role") in ("model", "assistant", "ai") else "user"
        text = str(turn.get("text", "")).strip()[:chars]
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

    started = time.time()
    history = payload.get("history")
    data, model, error, fallback = None, None, None, None
    # 1) Groq answers from the stored site data. Bigger data can pass the Groq per-minute token cap: retry smaller.
    timing = {}
    for scale in (0.7, 0.35):
        t0 = time.time()
        context = await site_context(request, scale)
        timing["data"] = round(time.time() - t0, 1)
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM + "\n\nSITE DATA:\n" + context}]},
            "contents": _contents(history, message, GROQ_HISTORY, GROQ_TURN_CHARS),
            "generationConfig": {"temperature": 0.4},
        }
        t0 = time.time()
        data, model, error = await groqkeys.generate(body, timeout=40, max_tokens=GROQ_MAX_TOKENS, models=CHAT_MODELS)
        timing["ai"] = round(time.time() - t0, 1)
        if data:
            break
    # 2) Backup: Gemini without search, from the same stored data (only when Groq could not answer).
    if not data:
        context = await site_context(request, 2.0)
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM + "\n\nSITE DATA:\n" + context}]},
            "contents": _contents(history, message),
            "generationConfig": {"temperature": 0.4, "maxOutputTokens": 2048},
        }
        data, model, gemini_error = await gkeys._gemini_generate(body, sg.gemini_candidates(), sg.GEMINI_URL, timeout=25, max_seconds=25)
        fallback = f"Groq ব্যর্থ: {error}"[:240]
        error = f"Groq: {error} | Gemini: {gemini_error}"
        if data:
            sg.STATE["gemini_model"] = model
    if not data:
        raise HTTPException(status_code=502, detail=error or "AI উত্তর দেয়নি")
    try:
        text, _ = _reply_text(data)
    except (KeyError, IndexError, TypeError):
        raise HTTPException(status_code=502, detail="AI উত্তর পড়া যায়নি")
    if not text:
        raise HTTPException(status_code=502, detail="AI ফাঁকা উত্তর দিয়েছে, আবার চেষ্টা করুন")
    seconds = round(time.time() - started, 1)
    logger.info("admin chat: %s total %ss (data %ss, ai %ss)", model, seconds, timing.get("data"), timing.get("ai"))
    return {"reply": text, "model": model, "searched": False, "seconds": seconds, "timing": timing, "fallback": fallback}
