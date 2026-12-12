"""Push notifications for the Gold AI Signal Android app (Firebase Cloud Messaging, topic "signals").

Turned on by one Railway variable: FIREBASE_SERVICE_ACCOUNT_JSON (the whole service-account JSON).
Without it every function here does nothing, so the rest of the site is unaffected.
"""
import os
import re
import json
import time
import asyncio
import logging
import html as htmllib

import httpx
from fastapi import APIRouter, Request

logger = logging.getLogger("gold-ai-lab.push")
router = APIRouter()

TOPIC = os.getenv("FCM_TOPIC", "signals")
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_cred = {"obj": None, "email": None}
_recent = {}
_last_test = {"at": 0.0}


def _info():
    raw = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) and data.get("project_id") else None
    except Exception:
        logger.warning("FIREBASE_SERVICE_ACCOUNT_JSON is not valid JSON")
        return None


def enabled():
    return _info() is not None


def _access_token(info):
    from google.oauth2 import service_account
    from google.auth.transport.requests import Request as GoogleRequest

    cred = _cred["obj"]
    if cred is None or _cred["email"] != info.get("client_email"):
        cred = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
        _cred.update(obj=cred, email=info.get("client_email"))
    if not cred.valid:
        cred.refresh(GoogleRequest())
    return cred.token


async def send(title, body, data=None):
    info = _info()
    if not info:
        return False, "FIREBASE_SERVICE_ACCOUNT_JSON is not set"
    try:
        token = await asyncio.to_thread(_access_token, info)
        message = {
            "topic": TOPIC,
            "notification": {"title": title[:120], "body": body[:1500]},
            "android": {"priority": "HIGH", "notification": {"channel_id": "signals", "sound": "default"}},
            "data": {str(k): str(v) for k, v in (data or {"type": "signal"}).items()},
        }
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"https://fcm.googleapis.com/v1/projects/{info['project_id']}/messages:send",
                headers={"Authorization": f"Bearer {token}"},
                json={"message": message},
            )
        if response.status_code == 200:
            return True, None
        return False, f"FCM {response.status_code}: {response.text[:200]}"
    except Exception as error:
        logger.warning("FCM send failed (%s)", type(error).__name__)
        return False, f"FCM error: {type(error).__name__}"


def _plain(text):
    return htmllib.unescape(re.sub(r"<[^>]+>", "", str(text))).strip()


async def push_text(text):
    """Send a Telegram-style message (first line = title, rest = body) as an app notification."""
    plain = _plain(text)
    if not plain:
        return False, "empty"
    now = time.time()
    for key in [k for k, v in _recent.items() if now - v > 180]:
        _recent.pop(key, None)
    if plain in _recent:
        return True, "duplicate skipped"
    _recent[plain] = now
    lines = [line for line in plain.split("\n") if line.strip()]
    title = lines[0]
    body = "\n".join(lines[1:]) or title
    return await send(title, body)


@router.get("/api/push/status")
async def push_status():
    return {"configured": enabled(), "topic": TOPIC}


@router.post("/api/push/test")
async def push_test(request: Request):
    from app import notify

    notify._check_admin(await notify._payload(request))
    if time.time() - _last_test["at"] < 10:
        return {"ok": False, "error": "wait a few seconds"}
    _last_test["at"] = time.time()
    ok, error = await send("Gold AI Signal", "Test notification: push is working.", {"type": "test"})
    return {"ok": ok, "error": error}
