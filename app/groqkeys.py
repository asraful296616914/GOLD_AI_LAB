"""Groq fallback: used only when Gemini fails on a request that needs no Google Search.

Railway Variables: GROQ_API_KEY, GROQ_API_KEY_2 ... GROQ_API_KEY_9. Optional GROQ_MODELS (comma separated).
Keys of the same Groq organization share one limit.
"""
import logging
import os
import re
import time

import httpx

logger = logging.getLogger("gold-ai-lab.groq")

URL = "https://api.groq.com/openai/v1/chat/completions"
ENV_NAMES = ("GROQ_API_KEY", "GROQ_API_KEY_1") + tuple(f"GROQ_API_KEY_{i}" for i in range(2, 10))  # up to 9 keys
MODELS = [m.strip() for m in os.getenv(
    "GROQ_MODELS", "openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b").split(",") if m.strip()]
MAX_TRIES = 14  # enough to go through all 9 keys, even when some are refused
BLOCKED = ("restrict", "suspend", "disabled", "deactivat")  # Groq words for a blocked account
BENCH = {}  # slot or (slot, model) -> unix time until which it is skipped
USAGE = {}  # slot -> counts since the last restart
PLAIN = set()  # models that answered only when sent without the optional settings


def _record(slot, code, ok, detail=""):
    use = USAGE.setdefault(slot, {"calls": 0, "ok": 0, "failed": 0, "last_status": None, "last_at": None})
    use["calls"] += 1
    use["ok" if ok else "failed"] += 1
    use["last_status"], use["last_at"], use["last_error"] = code, int(time.time()), "" if ok else detail


def _detail(response):
    """Groq's own error message, so the admin panel can show why a call failed."""
    try:
        return str(response.json()["error"]["message"])[:200]
    except (ValueError, KeyError, TypeError):
        return response.text[:200]


def status():
    """For the admin panel; only the last 4 characters of a key are shown."""
    now, rows = time.time(), []
    for slot, key in _keys():
        use = USAGE.get(slot, {})
        rows.append({
            "slot": slot, "hint": key[-4:], "calls": use.get("calls", 0), "ok": use.get("ok", 0),
            "failed": use.get("failed", 0), "last_status": use.get("last_status"), "last_at": use.get("last_at"),
            "last_error": use.get("last_error", ""),
            "rejected": BENCH.get(slot, 0) > now,
            "resting_models": [m for m in MODELS if BENCH.get((slot, m), 0) > now],
        })
    return {"models": len(MODELS), "keys": rows}


def _keys():
    out, seen = [], set()
    for slot, name in enumerate(ENV_NAMES, start=1):
        key = os.getenv(name, "").strip()
        if key and key not in seen:
            seen.add(key)
            out.append((slot, key))
    return out


def _messages(body):
    """Gemini request body -> OpenAI style messages."""
    def text(item):
        return "".join(p.get("text", "") for p in item.get("parts", []))

    out = []
    if body.get("systemInstruction"):
        out.append({"role": "system", "content": text(body["systemInstruction"])})
    for item in body.get("contents", []):
        role = "assistant" if item.get("role") == "model" else "user"
        out.append({"role": role, "content": text(item)})
    return out


def _wait(response):
    try:
        return max(1.0, float(response.headers.get("retry-after", 60)))
    except ValueError:
        return 60.0


async def generate(body, timeout=45, max_tokens=None, models=None):
    """Returns (data shaped like a Gemini reply, model, error)."""
    keys = _keys()
    if not keys or body.get("tools"):
        return None, None, "Groq কী পাওয়া যায়নি (Railway-তে GROQ_API_KEY সেট আছে কিনা দেখুন)" if not keys else "Groq ব্যবহার করা যায়নি"
    config = body.get("generationConfig", {})
    tries, last = 0, "সব Groq কী বিরতিতে আছে"
    async with httpx.AsyncClient(timeout=timeout) as client:
        for model in (models or MODELS):
            for slot, key in keys:
                now = time.time()
                if BENCH.get(slot, 0) > now or BENCH.get((slot, model), 0) > now:
                    continue
                if tries >= MAX_TRIES:
                    return None, None, last
                tries += 1
                payload = {"model": model, "messages": _messages(body),
                           "temperature": config.get("temperature", 0.3)}
                if config.get("responseMimeType") == "application/json":
                    payload["response_format"] = {"type": "json_object"}
                if max_tokens:
                    payload["max_completion_tokens"] = max_tokens
                if "gpt-oss" in model:
                    payload["reasoning_effort"] = "low"
                if model in PLAIN:
                    payload = {"model": model, "messages": payload["messages"]}
                headers = {"Authorization": f"Bearer {key}"}
                try:
                    response = await client.post(URL, headers=headers, json=payload)
                    code = response.status_code
                    detail = _detail(response) if code != 200 else ""
                    blocked = code in (400, 401, 403) and any(w in detail.lower() for w in BLOCKED)
                    if code == 400 and model not in PLAIN and not blocked:
                        # an optional setting may be refused: try once with only the model and the messages
                        retry = await client.post(URL, headers=headers, json={"model": model, "messages": payload["messages"]})
                        if retry.status_code == 200:
                            logger.warning("Groq %s refused its settings (%s); using plain requests", model, detail)
                            PLAIN.add(model)
                            response, code, detail = retry, 200, ""
                    _record(slot, code, code == 200, detail)
                    if code == 200:
                        answer = response.json()["choices"][0]["message"]["content"] or ""
                        answer = re.sub(r"<think>.*?</think>", "", answer, flags=re.S).strip()
                        if answer:
                            return {"candidates": [{"content": {"parts": [{"text": answer}]}}]}, model, None
                        last = f"{model}: খালি উত্তর"
                        break
                except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as error:
                    last = f"{model}: {type(error).__name__}"
                    continue
                last = f"Groq {model}: ত্রুটি {code} {detail}".strip()
                if code in (401, 403) or blocked:
                    BENCH[slot] = now + 86400  # this key/account is refused: skip it today, go on with the next key
                elif code == 429:
                    BENCH[(slot, model)] = now + _wait(response)
                elif code < 500:
                    break  # request or model problem: another key will not help
    logger.warning(last)
    return None, None, last
