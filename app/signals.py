import os
import re
import time
import json
import asyncio
import logging

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy import text

from app.database import engine
from app import smc
from app import classic
from app import classic2
from app import patterns
from app import levels
from app import notify
from app import gkeys
from app import filters
from app import analyst
from app import desk
from app import backtest

logger = logging.getLogger("gold-ai-lab.signals")
router = APIRouter()
router.include_router(backtest.router)
router.include_router(notify.router)
router.include_router(gkeys.router)
from app import agent  # noqa: E402
router.include_router(agent.router)

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "").strip()
GEMINI_FALLBACKS = [
    "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite", "gemini-3.5-flash",
]
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
AI_AUTO = os.getenv("AI_AUTO", "1") == "1"
AI_INTERVAL_MIN = max(5, int(os.getenv("AI_INTERVAL_MINUTES", "5")))
MANUAL_GAP_SECONDS = 120
EXPIRE_SECONDS = 3 * 3600
MAX_DAILY_SIGNALS = int(os.getenv("MAX_DAILY_SIGNALS", "0"))
MIN_GAP_SECONDS = int(os.getenv("MIN_SIGNAL_GAP_MINUTES", "5")) * 60
MARKET_STALE_SECONDS = 4 * 3600
SL_ATR = 1.5
STRICT_GATE = os.getenv("STRICT_GATE", "0") == "1"
TP_ATR = 3.0
TIMEFRAMES = ("15", "60", "240")
TF_LABEL = {"5": "M5", "15": "M15", "60": "H1", "240": "H4"}
LIVE_TFS = [
    tf for tf in os.getenv("STRAT_TFS", os.getenv("STRAT_TF", "15,5")).replace(" ", "").split(",")
    if tf in ("5", "15", "60")
] or ["15"]
STRAT_TF = LIVE_TFS[0]
STRAT_WINDOW = {"5": 400, "15": 200, "60": 160}
SCAN_SECONDS = max(60, int(os.getenv("SCAN_MINUTES", "1")) * 60)
PAPER_START_BALANCE = float(os.getenv("PAPER_START_BALANCE", "10000"))
PAPER_RISK_PCT = float(os.getenv("PAPER_RISK_PCT", "1"))
# Strategy Lab: every signal is paper-traded in the lab. A strategy is promoted to the MAIN list
# (and may be sent to Telegram after the AI says yes) only while it meets all of these:
LAB_LIVE_MIN = float(os.getenv("LAB_LIVE_MIN", "35"))          # live lab accuracy must be ABOVE this (%)
LAB_BACKTEST_MIN = float(os.getenv("LAB_BACKTEST_MIN", "40"))  # backtest accuracy must be ABOVE this (%)
LAB_MIN_TRADES = int(os.getenv("LAB_MIN_TRADES", "10"))        # minimum finished live lab trades
LAB_WINDOW = int(os.getenv("LAB_WINDOW", "20"))                # only the most recent N finished trades count
# Starter mode: a strategy with fewer than LAB_MIN_TRADES finished lab trades has no record yet, so its signals are
# not blocked (they still go through the AI check). Set STARTER_MODE=0 to require the full rules from day one.
STARTER_MODE = os.getenv("STARTER_MODE", "1") == "1"
# AI_REQUIRED (default 1): never send a signal when the AI could not review it (e.g. all Gemini keys are rate-limited).
# Set AI_REQUIRED=0 to send without AI in that case (never against an open trade).
AI_REQUIRED = os.getenv("AI_REQUIRED", "1") == "1"
# SEND_ALL (default 1): weak-record signals are reviewed too and sent on YES / MEDIUM (or no AI answer), never on NO.
# The verdict is only a label on the message. One signal per scan. Set SEND_ALL=0 for the old strict rules.
SEND_ALL = os.getenv("SEND_ALL", "1") == "1"
TRACKS = ("MAIN", "LAB", "ALL")

STATE = {"last_run": None, "last_error": None, "market_closed": False}
RUN_LOCK = asyncio.Lock()

DDL = [
    """CREATE TABLE IF NOT EXISTS ai_signals (
        id BIGSERIAL PRIMARY KEY,
        created_at BIGINT NOT NULL,
        strategy TEXT NOT NULL,
        symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        direction TEXT NOT NULL,
        entry DOUBLE PRECISION NOT NULL,
        stop_loss DOUBLE PRECISION NOT NULL,
        take_profit DOUBLE PRECISION NOT NULL,
        confidence INTEGER NOT NULL DEFAULT 0,
        reason TEXT,
        status TEXT NOT NULL DEFAULT 'OPEN',
        closed_at BIGINT
    )""",
    """CREATE TABLE IF NOT EXISTS ai_research (
        id BIGSERIAL PRIMARY KEY,
        created_at BIGINT NOT NULL,
        symbol TEXT NOT NULL,
        model TEXT NOT NULL,
        bias TEXT,
        confidence INTEGER,
        summary TEXT,
        risk_note TEXT
    )""",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS accuracy DOUBLE PRECISION",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS win_sample INTEGER",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS quality TEXT",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS accuracy_note TEXT",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS ai_verdict TEXT",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS track TEXT NOT NULL DEFAULT 'LAB'",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS lab_note TEXT",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS live_accuracy DOUBLE PRECISION",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS live_sample INTEGER",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS live_avg_r DOUBLE PRECISION",
    "CREATE INDEX IF NOT EXISTS ai_signals_track_idx ON ai_signals (track, id)",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS desk_closed_at BIGINT",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS desk_exit_price DOUBLE PRECISION",
    "ALTER TABLE ai_signals ADD COLUMN IF NOT EXISTS exit_price DOUBLE PRECISION",
    "CREATE TABLE IF NOT EXISTS ai_briefs (id BIGSERIAL PRIMARY KEY, created_at BIGINT NOT NULL, data TEXT NOT NULL)",
]


def db_rows(sql, params=None):
    with engine.connect() as connection:
        return [dict(row._mapping) for row in connection.execute(text(sql), params or {})]


def db_exec(sql, params=None):
    with engine.begin() as connection:
        connection.execute(text(sql), params or {})


def ensure_tables():
    with engine.begin() as connection:
        for statement in DDL:
            connection.execute(text(statement))


def insert_signal(row):
    with engine.begin() as connection:
        duplicate = connection.execute(
            text(
                "SELECT 1 FROM ai_signals WHERE strategy=:strategy AND direction=:direction AND timeframe=:timeframe "
                "AND status='OPEN' AND created_at > :since LIMIT 1"
            ),
            {"strategy": row["strategy"], "direction": row["direction"], "timeframe": row.get("timeframe", ""),
             "since": row["created_at"] - EXPIRE_SECONDS},
        ).first()
        if duplicate:
            return False
        connection.execute(
            text(
                "INSERT INTO ai_signals (created_at, strategy, symbol, timeframe, direction, entry, "
                "stop_loss, take_profit, confidence, reason, accuracy, win_sample, quality, accuracy_note, ai_verdict, "
                "track, lab_note, live_accuracy, live_sample, live_avg_r) "
                "VALUES (:created_at, :strategy, :symbol, :timeframe, :direction, :entry, :stop_loss, :take_profit, "
                ":confidence, :reason, :accuracy, :win_sample, :quality, :accuracy_note, :ai_verdict, "
                ":track, :lab_note, :live_accuracy, :live_sample, :live_avg_r)"
            ),
            {**{key: row.get(key) for key in (
                "created_at", "strategy", "symbol", "timeframe", "direction", "entry", "stop_loss", "take_profit",
                "confidence", "reason", "accuracy", "win_sample", "quality", "accuracy_note", "ai_verdict",
                "lab_note", "live_accuracy", "live_sample", "live_avg_r")},
             "track": row.get("track") or "LAB"},
        )
        return True


def build_levels(direction, price, atr):
    if direction == "BUY":
        return price - SL_ATR * atr, price + TP_ATR * atr
    return price + SL_ATR * atr, price - TP_ATR * atr


def rules_signal(m, candles):
    closes = [c["close"] for c in candles]
    ema20 = m.calculate_ema(closes, 20)
    ema50 = m.calculate_ema(closes, 50)
    rsi = m.calculate_rsi(closes)
    macd = m.calculate_macd(closes)
    atr = m.calculate_atr(candles)
    if None in (ema20, ema50, rsi, macd, atr):
        return None
    price = closes[-1]
    score = 0
    reasons = []

    if ema20 > ema50:
        score += 1
        reasons.append("EMA20 > EMA50 (আপট্রেন্ড)")
    else:
        score -= 1
        reasons.append("EMA20 < EMA50 (ডাউনট্রেন্ড)")

    if price > ema20:
        score += 1
        reasons.append("প্রাইস EMA20-এর ওপরে")
    else:
        score -= 1
        reasons.append("প্রাইস EMA20-এর নিচে")

    if macd["histogram"] > 0:
        score += 1
        reasons.append("MACD হিস্টোগ্রাম পজিটিভ")
    else:
        score -= 1
        reasons.append("MACD হিস্টোগ্রাম নেগেটিভ")

    if rsi >= 70:
        score -= 1
        reasons.append(f"RSI {rsi:.0f} (ওভারবট)")
    elif rsi <= 30:
        score += 1
        reasons.append(f"RSI {rsi:.0f} (ওভারসোল্ড)")
    elif rsi > 50:
        score += 1
        reasons.append(f"RSI {rsi:.0f} (বুলিশ জোন)")
    else:
        score -= 1
        reasons.append(f"RSI {rsi:.0f} (বেয়ারিশ জোন)")

    direction = "BUY" if score >= 3 else "SELL" if score <= -3 else "NEUTRAL"
    return {
        "direction": direction,
        "confidence": round(abs(score) / 4 * 100),
        "reasons": reasons,
        "price": price,
        "atr": atr,
    }


def gemini_candidates():
    names = []
    for name in (STATE.get("gemini_model"), GEMINI_MODEL, *GEMINI_FALLBACKS):
        if name and "/" not in name and name not in names:  # "/" = a Groq model
            names.append(name)
    return names


async def gemini_analyze(summary):
    prompt = (
        "You are a cautious market analyst for XAU/USD (gold). Use ONLY the indicator data below. "
        "Do not invent prices, news or numbers. Return ONLY a JSON object with keys: "
        "direction (BUY, SELL or NEUTRAL), confidence (integer 0-100), "
        "summary_bn (3-4 short sentences in Bengali explaining the multi-timeframe picture), "
        "risk_note_bn (1-2 sentences in Bengali about risks and uncertainty). "
        "Prefer NEUTRAL when timeframes disagree. This is educational analysis, not financial advice.\n\n"
        "DATA:\n" + json.dumps(summary, ensure_ascii=False)
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.3, "responseMimeType": "application/json"},
    }
    data, model, error = await gkeys.generate(body, gemini_candidates(), GEMINI_URL, timeout=45)
    if not data:
        return None, error
    try:
        parts = data["candidates"][0]["content"]["parts"]
        raw = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        raw = re.sub(r"^```(?:json)?|```$", "", raw).strip()
        parsed = json.loads(raw)
    except Exception:
        logger.exception("Gemini reply could not be read")
        return None, "Gemini উত্তর পড়া যায়নি"
    direction = str(parsed.get("direction", "NEUTRAL")).upper()
    if direction not in ("BUY", "SELL", "NEUTRAL"):
        direction = "NEUTRAL"
    try:
        confidence = max(0, min(100, int(parsed.get("confidence", 0))))
    except (TypeError, ValueError):
        confidence = 0
    STATE["gemini_model"] = model
    return {
        "direction": direction,
        "confidence": confidence,
        "summary": str(parsed.get("summary_bn", ""))[:1200],
        "risk_note": str(parsed.get("risk_note_bn", ""))[:600],
        "model": model,
    }, None


async def resolve_open(m, symbol):
    open_rows = await asyncio.to_thread(db_rows, "SELECT * FROM ai_signals WHERE status='OPEN'")
    if not open_rows:
        return
    try:
        candles = await m.fetch_analysis_history(symbol, "5", bars=288)
    except Exception:
        logger.exception("Could not load M5 candles to resolve signals")
        candles = []

    now = int(time.time())
    for signal in open_rows:
        outcome, exit_price = None, None
        for candle in candles:
            if candle["time"] <= signal["created_at"]:
                continue
            if signal["direction"] == "BUY":
                hit_sl = candle["low"] <= signal["stop_loss"]
                hit_tp = candle["high"] >= signal["take_profit"]
            else:
                hit_sl = candle["high"] >= signal["stop_loss"]
                hit_tp = candle["low"] <= signal["take_profit"]
            if hit_sl:
                outcome = "LOSS"
                break
            if hit_tp:
                outcome = "WIN"
                break
        if outcome is None and now - signal["created_at"] > EXPIRE_SECONDS:
            outcome = "EXPIRED"
            # price when the signal ran out: last M5 close inside its lifetime
            end = signal["created_at"] + EXPIRE_SECONDS
            inside = [c for c in candles if signal["created_at"] < c["time"] <= end - 300]
            if inside and end - inside[-1]["time"] <= 900:
                exit_price = inside[-1]["close"]
        if outcome:
            await asyncio.to_thread(
                db_exec,
                "UPDATE ai_signals SET status=:status, closed_at=:closed, exit_price=:exit WHERE id=:id",
                {"status": outcome, "closed": now, "exit": exit_price, "id": signal["id"]},
            )
            if signal.get("track") == "MAIN" and not signal.get("desk_closed_at"):
                asyncio.create_task(notify.notify_result(signal, outcome))


def signal_exists(row):
    with engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT 1 FROM ai_signals WHERE strategy=:strategy AND direction=:direction AND timeframe=:timeframe "
                "AND status='OPEN' AND created_at > :since LIMIT 1"
            ),
            {"strategy": row["strategy"], "direction": row["direction"], "timeframe": row.get("timeframe", ""),
             "since": row["created_at"] - EXPIRE_SECONDS},
        ).first() is not None


def signals_today(now):
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT COUNT(*) AS n, COALESCE(MAX(created_at), 0) AS last FROM ai_signals "
                "WHERE strategy <> 'GEMINI_V1' AND created_at >= :day"
            ),
            {"day": now - now % 86400},
        ).first()
        return int(row[0]), int(row[1])


def lab_record(rows):
    """Accuracy and average R of the most recent finished lab trades (rows = WIN/LOSS only)."""
    n = len(rows)
    wins = sum(1 for r in rows if r["status"] == "WIN")
    rs = []
    for r in rows:
        if r["status"] == "WIN":
            risk = abs(r["entry"] - r["stop_loss"])
            rs.append(abs(r["take_profit"] - r["entry"]) / risk if risk else 0.0)
        else:
            rs.append(-1.0)
    return {
        "n": n, "wins": wins,
        "accuracy": round(wins / n * 100, 1) if n else None,
        "avg_r": round(sum(rs) / n, 2) if n else None,
    }


def lab_rows(strategy, timeframe):
    return db_rows(
        "SELECT status, entry, stop_loss, take_profit FROM ai_signals "
        "WHERE strategy=:s AND timeframe=:tf AND status IN ('WIN','LOSS') "
        "ORDER BY COALESCE(closed_at, created_at) DESC, id DESC LIMIT :n",
        {"s": strategy, "tf": timeframe, "n": LAB_WINDOW},
    )


def backtest_accuracy(bt, strategy, rr_hint=2.0):
    """Win rate of the strategy in the latest backtest (approved variant, otherwise unfiltered). -> (win%, trades)."""
    variants = (bt.get("strategies") or {}).get(strategy)
    if not variants:
        return None, 0
    rule = (bt.get("approved") or {}).get(strategy)
    if rule:
        key = f"{rule['fid']}|{rule['rr']}"
    else:
        key = f"NONE|{min(backtest.RR_LIST, key=lambda x: abs(x - rr_hint))}"
    stats = (variants.get(key) or {}).get("all")
    if not stats or stats.get("win_rate") is None:
        return None, 0
    trades = stats.get("trades") or 0
    if not rule and trades < 20:
        return None, trades
    return stats["win_rate"], trades


def lab_problems(bt_accuracy, rec):
    """Empty list = the strategy qualifies for the MAIN list."""
    problems = []
    if bt_accuracy is None:
        problems.append("ব্যাকটেস্ট ডেটা নেই")
    elif bt_accuracy <= LAB_BACKTEST_MIN:
        problems.append(f"ব্যাকটেস্ট {bt_accuracy}% (দরকার >{LAB_BACKTEST_MIN:g}%)")
    if rec["n"] < LAB_MIN_TRADES:
        problems.append(f"লাইভ ল্যাব ট্রেড {rec['n']}/{LAB_MIN_TRADES}")
    else:
        if rec["accuracy"] <= LAB_LIVE_MIN:
            problems.append(f"লাইভ জয় {rec['accuracy']}% (দরকার >{LAB_LIVE_MIN:g}%)")
        if (rec["avg_r"] or 0) <= 0:
            problems.append(f"গড় R {rec['avg_r']:+.2f} (দরকার >0)")
    return problems


def recent_signals(now):
    return db_rows(
        "SELECT strategy, direction FROM ai_signals WHERE created_at > :since", {"since": now - desk.AGREE_WINDOW}
    )


def open_main_trades(now):
    """Trades already sent to the user that are still running."""
    return db_rows(
        "SELECT * FROM ai_signals WHERE track='MAIN' AND status='OPEN' AND desk_closed_at IS NULL "
        "AND created_at > :since ORDER BY id",
        {"since": now - EXPIRE_SECONDS},
    )


async def publish(row, context, diag=None):
    """One signal. Returns "MAIN", "LAB" or False (duplicate / limit)."""
    return (await publish_batch([row], context, diag))[0]


async def publish_batch(rows, context, diag=None):
    """Every signal is recorded in the lab. All qualified ones of this batch are reviewed by the AI together and at most
    one (the side the AI picks) reaches MAIN and Telegram. Returns "MAIN" / "LAB" / False for each row."""
    async with desk.LOCKS["gold"]:
        return await _publish_batch(rows, context, diag)


async def _publish_batch(rows, context, diag):
    def count(key):
        if diag is not None:
            diag[key] = diag.get(key, 0) + 1

    results = [False] * len(rows)
    event = (context or {}).get("blackout")
    session_text = ((context or {}).get("session") or {}).get("text")
    limited = False
    if MAX_DAILY_SIGNALS or MIN_GAP_SECONDS:
        today_count, last_at = await asyncio.to_thread(signals_today, int(time.time()))
        limited = bool((MAX_DAILY_SIGNALS and today_count >= MAX_DAILY_SIGNALS) or (
            MIN_GAP_SECONDS and last_at and time.time() - last_at < MIN_GAP_SECONDS
        ))

    seen, items = set(), []
    votes = [*rows, *await asyncio.to_thread(recent_signals, int(time.time()))]
    for index, row in enumerate(rows):
        key = (row["strategy"], row["direction"], row.get("timeframe", ""))
        if key in seen or await asyncio.to_thread(signal_exists, row):
            count("skipped_duplicate_open_signal")
            continue
        seen.add(key)

        own_ai = row.get("strategy") == "GEMINI_V1"    # cannot be backtested
        if own_ai:
            rec, problems, starter = lab_record([]), [], STARTER_MODE
            if not STARTER_MODE:
                problems = ["Gemini-র নিজস্ব সিগন্যাল ব্যাকটেস্ট করা যায় না"]
            live_note = row.get("accuracy_note") or ""
        else:
            rec = lab_record(await asyncio.to_thread(lab_rows, row["strategy"], row.get("timeframe", "")))
            problems = lab_problems(row.get("bt_accuracy"), rec)
            starter = STARTER_MODE and rec["n"] < LAB_MIN_TRADES
            live_note = (
                f"লাইভ ল্যাব রেকর্ড (শেষ {rec['n']} ট্রেড): জয় {rec['accuracy']}% · গড় R {rec['avg_r']:+.2f}"
                if rec["n"] else "লাইভ ল্যাব রেকর্ড: এখনো কোনো ট্রেড শেষ হয়নি"
            )
        note = row.get("reason", "")
        if event:
            note += " | ⚠ বড় ইভেন্টের কাছাকাছি: " + event["name"]
        row = {**row, "live_accuracy": rec["accuracy"], "live_sample": rec["n"], "live_avg_r": rec["avg_r"],
               "live_note": live_note, "reason": note, "track": "LAB", "ai_verdict": None,
               "session_text": session_text, "risk_event": event["name"] if event else None}
        item = {"index": index, "row": row, "eligible": SEND_ALL or not problems or starter, "starter": starter, "own_ai": own_ai}
        if problems and not starter:
            row["weak_note"] = "; ".join(problems)
        if not item["eligible"]:
            row["lab_note"] = "ল্যাবে আছে: " + "; ".join(problems)
            count("lab_not_qualified")
        else:
            row["lab_note"] = "AI রিভিউয়ের তালিকায় জায়গা হয়নি"
        if not desk.agrees(row["direction"], votes):
            item["eligible"], row["lab_note"] = False, "শুধু লগ: যথেষ্ট স্ট্র্যাটেজি একমত নয়"
            count("skipped_no_agreement")
        if limited:
            item["eligible"], row["lab_note"] = False, "শুধু লগ: দৈনিক সীমা/বিরতির মধ্যে"
            count("skipped_daily_limit_or_gap")
        items.append(item)

    # every matched signal goes to the AI; "eligible" only decides which of them may be sent
    winner, close = None, []
    if items:
        sendable = {id(i["row"]) for i in items if i["eligible"]}
        picked = desk.shortlist([i["row"] for i in items], lambda r: (id(r) in sendable, r.get("bt_accuracy") or 0))
        shortlist = [items[n] for n in picked]
        candidates = [i["row"] for i in shortlist]
        now = int(time.time())
        open_trades = desk.still_running(await asyncio.to_thread(open_main_trades, now), candidates[0]["entry"])
        technical = None
        if not (context or {}).get("technical"):
            from app import main as m
            technical = await desk.technical_snapshot(m, m.GOLD_SYMBOL)
        decision = await desk.decide("gold (XAU/USD)", candidates, open_trades, context, technical, now)

        if decision:
            comparison = ""
            allowed = [n for n, item in enumerate(shortlist) if item["eligible"]]
            pick, to_close = desk.choose(decision, candidates, allowed, SEND_ALL)
            if pick is not None and desk.flips(open_trades, candidates[pick], to_close):
                pick = None
            if pick is not None:
                comparison = desk.comparison_line(candidates, pick)
            for n, (item, review) in enumerate(zip(shortlist, decision["reviews"])):
                row = item["row"]
                label = desk.VERDICT_TEXT[review["verdict"]]
                row["ai_verdict"] = "REJECT" if review["verdict"] == "NO" else "APPROVE"
                row["reason"] += f" | AI ({label}): {review['reason']}"
                if n == pick:
                    winner, close = item, to_close
                    row.update(
                        track="MAIN", confidence=review["confidence"], ai_confidence=review["confidence"],
                        ai_reason=review["reason"], desk_verdict=label, desk_note=decision["held"] or decision["note"],
                        desk_comparison=comparison, lab_note=f"AI বেছে নিয়েছে ({label}) → মূল তালিকা",
                        mode="gemini" if item["own_ai"] else ("starter" if item["starter"] else "ai"),
                    )
                    count("promoted_to_main")
                else:
                    why = decision["held"] or ("" if review["verdict"] == "NO" else "AI অন্যটা বেছেছে বা কিছুই বাছেনি")
                    if not item["eligible"]:
                        why = row["lab_note"] + " ·"
                    row["lab_note"] = f"AI: {label}. {why} {review['reason']}".strip()
                    count("lab_ai_not_approved")
        else:
            for item in shortlist:
                item["row"]["lab_note"] = "AI যাচাই হয়নি (লিমিট/ত্রুটি), তাই শুধু ল্যাবে"
                item["row"]["reason"] += " | (AI যাচাই হয়নি)"
                count("lab_ai_unavailable")
            if SEND_ALL or not AI_REQUIRED:
                for item in shortlist:
                    if item["eligible"] and not desk.flips(open_trades, item["row"]):
                        winner = item
                        item["row"].update(
                            track="MAIN", mode="starter_noai" if item["starter"] else "stats_noai",
                            lab_note="AI যাচাই হয়নি (লিমিট/ত্রুটি), তাই AI ছাড়াই পাঠানো হলো",
                        )
                        count("main_without_ai")
                        break

    closed = []
    for item in items:
        row = item["row"]
        row["reason"], row["lab_note"] = row["reason"][:400], (row.get("lab_note") or "")[:400]
        if not await asyncio.to_thread(insert_signal, row):
            count("skipped_duplicate_open_signal")
            continue
        results[item["index"]] = row["track"]
    if winner and results[winner["index"]] == "MAIN":
        now = int(time.time())
        for trade in close:
            await asyncio.to_thread(
                db_exec, "UPDATE ai_signals SET desk_closed_at=:t, desk_exit_price=:p WHERE id=:id",
                {"t": now, "p": winner["row"]["entry"], "id": trade["id"]},
            )
            closed.append(trade)
            count("closed_by_ai")
        asyncio.create_task(notify.notify_decision(winner["row"], closed))
    return results


async def load_bt(tf=None):
    """Latest saved backtest for this timeframe: approved strategies + every strategy's variant stats."""
    tf = tf or STRAT_TF
    caches = STATE.setdefault("bt_cache", {})
    cached = caches.get(tf)
    if cached and time.time() - cached[0] < 300:
        return cached[1]
    value = {"approved": {}, "strategies": {}, "tf_label": TF_LABEL.get(tf, tf), "generated_at": None}
    try:
        await asyncio.to_thread(db_exec, backtest.DDL)
        rows = await asyncio.to_thread(
            db_rows,
            "SELECT result FROM ai_backtest WHERE result LIKE :pattern ORDER BY id DESC LIMIT 1",
            {"pattern": '%"timeframe": "' + tf + '"%'},
        )
        if rows:
            result = json.loads(rows[0]["result"])
            strategies = result.get("strategies") or []
            if strategies and "variants" in strategies[0]:
                value["approved"] = backtest.compute_approved(strategies, result.get("trading_days"))
                value["strategies"] = {row["strategy"]: row["variants"] for row in strategies}
                value["generated_at"] = result.get("generated_at")
    except Exception:
        logger.exception("Could not load backtest")
    caches[tf] = (time.time(), value)
    return value


UNKNOWN_EST = {
    "accuracy": None, "win_sample": 0, "quality": "UNKNOWN", "expectancy_r": 0,
    "accuracy_note": "এই কৌশলের ব্যাকটেস্ট ডেটা এখনো নেই (অটো ব্যাকটেস্ট চলছে, কিছুক্ষণ পর আসবে)",
}


def estimate(item, bt, flag_set, vetted):
    """Expected win rate of this setup, from the backtest of the same strategy under today's conditions."""
    variants = (bt.get("strategies") or {}).get(item["strategy"])
    if not variants:
        return None
    rule = (bt.get("approved") or {}).get(item["strategy"])
    direction = item["direction"]
    if vetted and rule:
        fid, rr_str = rule["fid"], str(rule["rr"])
    else:
        risk = abs(item["entry"] - item["stop_loss"])
        rr_now = abs(item["take_profit"] - item["entry"]) / risk if risk else 2.0
        rr_str = str(min(backtest.RR_LIST, key=lambda x: abs(x - rr_now)))
        picks = []
        for key, v in variants.items():
            fid_, rr_ = key.split("|")
            a = v["all"]
            if rr_ != rr_str or a["trades"] < 20 or a["win_rate"] is None:
                continue
            ids = filters.ids(fid_)
            if flag_set is None and ids:
                continue
            if flag_set is not None and not filters.passes(ids, flag_set, direction):
                continue
            picks.append((len(ids), a["trades"], fid_))
        if not picks:
            return None
        fid = max(picks)[2]
    stats = (variants.get(f"{fid}|{rr_str}") or {}).get("all")
    if not stats or stats["win_rate"] is None:
        return None
    win, trades, exp = stats["win_rate"], stats["trades"], stats.get("expectancy_r") or 0
    if vetted:
        quality = "STRONG"
    elif win >= 50 and exp > 0 and trades >= 30:
        quality = "OK"
    else:
        quality = "WEAK"
    timeout = round(stats["expired"] / trades * 100) if trades else 0
    note = (
        f"ব্যাকটেস্ট ({bt.get('tf_label', '')} · {backtest.rr_label(backtest.parse_rr(rr_str))} · {filters.LABELS[fid]}): "
        f"জয় {win}% · {trades} ট্রেড · গড় R {exp:+.2f} · টাইমআউট {timeout}% · "
        + ("অনুমোদিত কৌশল" if vetted else "অনুমোদন পায়নি, সাবধান")
    )
    return {"accuracy": win, "win_sample": trades, "quality": quality, "accuracy_note": note, "expectancy_r": exp}


async def live_estimate(strategy):
    """For strategies that cannot be backtested (Gemini): accuracy from their own closed live signals."""
    wins = losses = 0
    try:
        rows = await asyncio.to_thread(
            db_rows,
            "SELECT COUNT(*) FILTER (WHERE status='WIN') AS wins, COUNT(*) FILTER (WHERE status='LOSS') AS losses "
            "FROM ai_signals WHERE strategy=:s",
            {"s": strategy},
        )
        if rows:
            wins, losses = int(rows[0]["wins"]), int(rows[0]["losses"])
    except Exception:
        logger.exception("Live estimate failed")
    decided = wins + losses
    if decided < 5:
        return {"accuracy": None, "win_sample": decided, "quality": "UNKNOWN",
                "accuracy_note": f"এই কৌশল ব্যাকটেস্ট করা যায় না; লাইভ ফল এখনো কম ({decided}টি)"}
    win = round(wins / decided * 100, 1)
    return {"accuracy": win, "win_sample": decided, "quality": "OK" if win >= 50 else "WEAK",
            "accuracy_note": f"লাইভ রেকর্ড: জয় {win}% ({decided} ট্রেড); ব্যাকটেস্ট নেই"}


def gate_item(item, approved, flag_set, level_ctx=None, diag=None):
    def reject(reason):
        if diag is not None:
            diag[reason] = diag.get(reason, 0) + 1
        return None

    if approved is None:
        return item
    rule = approved.get(item["strategy"])
    if not rule:
        return reject("blocked_not_approved")
    if flag_set is None:
        return reject("blocked_no_filter_data")
    if not filters.passes(rule["filters"], flag_set, item["direction"]):
        return reject("blocked_by_filter")
    if rule["rr"] == "ADAPT":
        if not level_ctx:
            return reject("blocked_adapt")
        hold_bars = max(1, int(EXPIRE_SECONDS / 60 / int(level_ctx.get("tf", STRAT_TF))))
        lv = levels.adaptive(
            level_ctx["base"], item["direction"], item["entry"], item["stop_loss"],
            level_ctx["atr"], level_ctx["now"], hold_bars,
        )
        if not lv:
            return reject("blocked_adapt")
        note = f" | AI স্তর: ঝুঁকি-লাভ ১:{lv['rr']:.1f} (লক্ষ্য: {lv['target']})"
        return {**item, "stop_loss": lv["stop_loss"], "take_profit": lv["take_profit"],
                "reason": (item.get("reason", "") + note)[:400]}
    risk = abs(item["entry"] - item["stop_loss"])
    direction = 1 if item["direction"] == "BUY" else -1
    return {**item, "take_profit": item["entry"] + direction * rule["rr"] * risk}


async def run_cycle(auto=False, light=False):
    if RUN_LOCK.locked():
        return {"status": "busy"}
    async with RUN_LOCK:
        now = int(time.time())
        last = STATE["last_run"]
        if not auto and last and now - last < MANUAL_GAP_SECONDS:
            return {"status": "cooldown", "wait_seconds": MANUAL_GAP_SECONDS - (now - last)}

        from app import main as m

        symbol = m.GOLD_SYMBOL
        fetch_tfs = list(dict.fromkeys([*TIMEFRAMES, *LIVE_TFS]))
        results = await asyncio.gather(
            *(m.fetch_analysis_history(symbol, tf, bars=STRAT_WINDOW[tf] if tf in LIVE_TFS else 160) for tf in fetch_tfs),
            return_exceptions=True,
        )
        candles = {tf: r for tf, r in zip(fetch_tfs, results) if not isinstance(r, Exception)}
        failed_tfs = {
            TF_LABEL.get(tf, tf): str(getattr(r, "detail", r))[:160]
            for tf, r in zip(fetch_tfs, results) if isinstance(r, Exception)
        }
        if "60" not in candles:
            raise HTTPException(status_code=502, detail="H1 ক্যান্ডেল পাওয়া যায়নি")

        await resolve_open(m, symbol)

        h1 = candles["60"]
        if now - h1[-1]["time"] > MARKET_STALE_SECONDS:
            STATE["market_closed"] = True
            if auto:
                return {"status": "market_closed", "last_candle": h1[-1]["time"]}
            summary_data = {TF_LABEL[tf]: m.describe_candles(c) for tf, c in candles.items()}
            closed_context = await analyst.build_context(m, h1, m.calculate_atr(h1), now, force=True, technical=summary_data)
            summary_data["session"] = closed_context["session"]
            if closed_context["brief"]:
                summary_data["market_brief"] = analyst.brief_for_prompt(closed_context["brief"], now)
            gemini, gemini_error = await gemini_analyze(summary_data)
            if gemini:
                await asyncio.to_thread(
                    db_exec,
                    "INSERT INTO ai_research (created_at, symbol, model, bias, confidence, summary, risk_note) "
                    "VALUES (:created_at, :symbol, :model, :bias, :confidence, :summary, :risk_note)",
                    {"created_at": now, "symbol": symbol, "model": gemini["model"], "bias": gemini["direction"],
                     "confidence": gemini["confidence"], "summary": gemini["summary"], "risk_note": gemini["risk_note"]},
                )
            STATE["last_run"] = now
            STATE["last_error"] = gemini_error
            return {"status": "market_closed", "last_candle": h1[-1]["time"],
                    "gemini": bool(gemini), "gemini_error": gemini_error}
        STATE["market_closed"] = False
        atr = m.calculate_atr(h1)
        created = []

        primary = LIVE_TFS[0]
        primary_base = candles.get(primary) or h1
        base_atr = m.calculate_atr(primary_base)
        base_price = primary_base[-1]["close"]
        tf_name = TF_LABEL.get(primary, primary)

        rule = rules_signal(m, primary_base)
        gemini, gemini_error = None, None
        if light:
            context = await analyst.build_context(m, h1, atr, now, force=False, technical=None)
        else:
            summary_data = {TF_LABEL[tf]: m.describe_candles(c) for tf, c in candles.items()}
            context = await analyst.build_context(m, h1, atr, now, force=not auto, technical=summary_data)
            summary_data["session"] = context["session"]
            if context["brief"]:
                summary_data["market_brief"] = analyst.brief_for_prompt(context["brief"], now)
            if time.time() < STATE.get("gemini_backoff_until", 0):
                gemini, gemini_error = None, "Gemini ফ্রি লিমিট শেষ, কিছুক্ষণ বিরতি (স্ট্র্যাটেজি স্ক্যান চলছে)"
            else:
                gemini, gemini_error = await gemini_analyze(summary_data)
                if gemini_error and "429" in gemini_error:
                    STATE["gemini_backoff_until"] = time.time() + 60

            if gemini:
                research = {
                    "model": gemini["model"],
                    "bias": gemini["direction"],
                    "confidence": gemini["confidence"],
                    "summary": gemini["summary"],
                    "risk_note": gemini["risk_note"],
                }
            else:
                research = {
                    "model": "rules-only",
                    "bias": rule["direction"] if rule else "NEUTRAL",
                    "confidence": rule["confidence"] if rule else 0,
                    "summary": "; ".join(rule["reasons"]) if rule else "পর্যাপ্ত ডেটা নেই",
                    "risk_note": gemini_error or "",
                }
            await asyncio.to_thread(
                db_exec,
                "INSERT INTO ai_research (created_at, symbol, model, bias, confidence, summary, risk_note) "
                "VALUES (:created_at, :symbol, :model, :bias, :confidence, :summary, :risk_note)",
                {"created_at": now, "symbol": symbol, **research},
            )

        pool = []
        diag = {
            "at": now, "auto": auto, "light": light,
            "session": ((context or {}).get("session") or {}).get("name"),
            "news_blackout": bool((context or {}).get("blackout")),
            "timeframes_loaded": [TF_LABEL.get(tf, tf) for tf in candles],
            "timeframes_failed": failed_tfs,
            "approved_strategies": {},
            "raw_signals": 0, "passed_quality_gate": 0,
        }

        def collect(raw_item, bt, flag_set, level_ctx, label):
            diag["raw_signals"] += 1
            unapproved = diag.setdefault("unapproved_reasons", {})
            item = gate_item(raw_item, bt["approved"], flag_set, level_ctx, diag if STRICT_GATE else unapproved)
            vetted = item is not None
            if vetted:
                diag["passed_quality_gate"] += 1
            elif STRICT_GATE:
                return
            else:
                item = raw_item
            est = estimate(item, bt, flag_set, vetted) or UNKNOWN_EST
            pool.append((est.get("expectancy_r") or 0, {
                "created_at": now, "strategy": item["strategy"], "symbol": symbol, "timeframe": label,
                "direction": item["direction"], "entry": item["entry"], "stop_loss": item["stop_loss"],
                "take_profit": item["take_profit"], "confidence": item["confidence"], "reason": item["reason"],
                "accuracy": est["accuracy"], "win_sample": est["win_sample"], "quality": est["quality"],
                "accuracy_note": est["accuracy_note"],
                "bt_accuracy": backtest_accuracy(
                    bt, item["strategy"],
                    abs(item["take_profit"] - item["entry"]) / abs(item["entry"] - item["stop_loss"])
                    if item["entry"] != item["stop_loss"] else 2.0,
                )[0],
            }))

        own_rows = []
        if gemini and gemini["direction"] in ("BUY", "SELL") and gemini["confidence"] >= 60 and base_atr:
            sl, tp = build_levels(gemini["direction"], base_price, base_atr)
            gemini_row = {
                "created_at": now, "strategy": "GEMINI_V1", "symbol": symbol, "timeframe": tf_name,
                "direction": gemini["direction"], "entry": base_price, "stop_loss": sl, "take_profit": tp,
                "confidence": gemini["confidence"], "reason": gemini["summary"][:400],
            }
            gemini_row.update(await live_estimate("GEMINI_V1"))
            own_rows.append(gemini_row)

        for tf in LIVE_TFS:
            base = candles.get(tf)
            if not base:
                continue
            tf_atr = m.calculate_atr(base)
            if not tf_atr:
                continue
            htf = candles.get("60") if tf in ("5", "15") else candles.get("240")
            label = TF_LABEL.get(tf, tf)
            bt = await load_bt(tf)
            diag["approved_strategies"][label] = sorted(bt["approved"])
            try:
                flag_set = filters.flags(m, base, htf, tf_atr, base[-1]["time"])
            except Exception:
                logger.exception("Filter flags failed")
                flag_set = None
            level_ctx = {"base": base, "atr": tf_atr, "now": base[-1]["time"], "tf": tf}

            tf_rule = rule if tf == primary else rules_signal(m, base)
            if tf_rule and tf_rule["direction"] in ("BUY", "SELL"):
                sl, tp = build_levels(tf_rule["direction"], base[-1]["close"], tf_atr)
                collect({
                    "strategy": "RULES_V1", "direction": tf_rule["direction"], "entry": base[-1]["close"],
                    "stop_loss": sl, "take_profit": tp, "confidence": tf_rule["confidence"],
                    "reason": "; ".join(tf_rule["reasons"]),
                }, bt, flag_set, level_ctx, label)

            try:
                for raw_item in smc.analyze(base, tf_atr, htf)["signals"]:
                    collect(raw_item, bt, flag_set, level_ctx, label)
            except Exception:
                logger.exception("SMC analysis failed")

            try:
                for raw_item in [
                    *classic.analyze(m, base, tf_atr), *classic2.analyze(m, base, tf_atr),
                    *patterns.analyze(m, base, tf_atr),
                ]:
                    collect(raw_item, bt, flag_set, level_ctx, label)
            except Exception:
                logger.exception("Classic strategies failed")

        pool.sort(key=lambda entry: entry[0], reverse=True)
        batch = [*own_rows, *(row for _, row in pool)]
        for row, outcome in zip(batch, await publish_batch(batch, context, diag) if batch else []):
            if outcome == "MAIN":
                created.append(f"{row['strategy']}@{row['timeframe']}")
            elif outcome == "LAB":
                diag["lab_recorded"] = diag.get("lab_recorded", 0) + 1

        diag["created"] = created
        STATE["last_diag"] = diag
        STATE["last_run"] = now
        if not light:
            STATE["last_error"] = gemini_error
        return {"status": "ok", "created": created, "gemini": bool(gemini), "gemini_error": gemini_error, "light": light}


async def auto_loop():
    await asyncio.sleep(20)
    last_heavy = 0.0
    while True:
        heavy = time.time() - last_heavy >= AI_INTERVAL_MIN * 60 - 30
        try:
            result = await run_cycle(auto=True, light=not heavy)
            if heavy and result.get("status") != "busy":
                last_heavy = time.time()
        except Exception:
            logger.exception("AI auto cycle failed")
        await asyncio.sleep(SCAN_SECONDS)


async def start_background():
    try:
        await asyncio.to_thread(ensure_tables)
    except Exception:
        logger.exception("Could not create AI tables")
        return
    if backtest.AUTO:
        asyncio.create_task(backtest.auto_loop(list(dict.fromkeys(LIVE_TFS))))
    if AI_AUTO:
        asyncio.create_task(auto_loop())


@router.get("/signals", include_in_schema=False)
def signals_page():
    from app import main as m
    return FileResponse(m.FRONTEND_DIR / "signals.html", headers={"Cache-Control": "no-store"})


@router.get("/lab", include_in_schema=False)
def lab_page():
    from app import main as m
    return FileResponse(m.FRONTEND_DIR / "lab.html", headers={"Cache-Control": "no-store"})


@router.get("/api/ai/lab/strategies")
async def ai_lab_strategies():
    rows = await asyncio.to_thread(
        db_rows,
        "SELECT strategy, timeframe, status, track, ai_verdict, entry, stop_loss, take_profit "
        "FROM ai_signals ORDER BY id DESC LIMIT 8000",
    )
    groups = {}

    def group(strategy, timeframe):
        return groups.setdefault((strategy, timeframe), {
            "strategy": strategy, "timeframe": timeframe, "total": 0, "open": 0, "wins": 0, "losses": 0,
            "expired": 0, "main_count": 0, "recent": [],
        })

    effect = {"approved": {"wins": 0, "losses": 0}, "not_approved": {"wins": 0, "losses": 0}}
    for r in rows:  # newest first
        g = group(r["strategy"], r["timeframe"])
        g["total"] += 1
        g["main_count"] += 1 if r["track"] == "MAIN" else 0
        status = r["status"]
        if status == "OPEN":
            g["open"] += 1
        elif status == "EXPIRED":
            g["expired"] += 1
        elif status in ("WIN", "LOSS"):
            g["wins" if status == "WIN" else "losses"] += 1
            if len(g["recent"]) < LAB_WINDOW:
                g["recent"].append(r)
            if r["ai_verdict"] in ("APPROVE", "REJECT", "WAIT"):
                effect["approved" if r["ai_verdict"] == "APPROVE" else "not_approved"][
                    "wins" if status == "WIN" else "losses"] += 1

    bts = {}
    for tf in LIVE_TFS:
        bt = await load_bt(tf)
        bts[TF_LABEL.get(tf, tf)] = bt
        for name in (bt.get("strategies") or {}):
            group(name, TF_LABEL.get(tf, tf))

    out = []
    for g in groups.values():
        rec = lab_record(g.pop("recent"))
        bt = bts.get(g["timeframe"])
        bt_acc, bt_n = backtest_accuracy(bt, g["strategy"]) if bt else (None, 0)
        problems = lab_problems(bt_acc, rec)
        decided = g["wins"] + g["losses"]
        g.update({
            "lifetime_accuracy": round(g["wins"] / decided * 100, 1) if decided else None,
            "window_trades": rec["n"], "window_accuracy": rec["accuracy"], "window_avg_r": rec["avg_r"],
            "bt_accuracy": bt_acc, "bt_sample": bt_n,
            "state": "PROMOTED" if not problems else (
                "STARTER" if STARTER_MODE and rec["n"] < LAB_MIN_TRADES else ("DEMOTED" if g["main_count"] else "LAB")),
            "problems": problems,
        })
        out.append(g)
    order = {"PROMOTED": 0, "STARTER": 1, "DEMOTED": 2, "LAB": 3}
    out.sort(key=lambda g: (order[g["state"]], -(g["window_accuracy"] or 0), g["strategy"]))
    for side in effect.values():
        decided = side["wins"] + side["losses"]
        side["accuracy"] = round(side["wins"] / decided * 100, 1) if decided else None
    return {
        "thresholds": {"live_min": LAB_LIVE_MIN, "backtest_min": LAB_BACKTEST_MIN,
                       "min_trades": LAB_MIN_TRADES, "window": LAB_WINDOW,
                       "starter_mode": STARTER_MODE, "ai_required": AI_REQUIRED, "send_all": SEND_ALL, "min_agree": desk.MIN_AGREE},
        "strategies": out, "ai_effect": effect,
    }


@router.get("/api/ai/status")
def ai_status():
    return {
        "gemini_configured": gkeys.any_configured(),
        "model": STATE.get("gemini_model") or GEMINI_MODEL or "auto",
        "auto": AI_AUTO,
        "interval_minutes": AI_INTERVAL_MIN,
        "last_run": STATE["last_run"],
        "last_error": STATE["last_error"],
        "market_closed": STATE["market_closed"],
        "strict_gate": STRICT_GATE,
        "lab": {"live_min": LAB_LIVE_MIN, "backtest_min": LAB_BACKTEST_MIN,
                "min_trades": LAB_MIN_TRADES, "window": LAB_WINDOW,
                       "starter_mode": STARTER_MODE, "ai_required": AI_REQUIRED, "send_all": SEND_ALL, "min_agree": desk.MIN_AGREE},
        "backtest_auto_hours": backtest.AUTO_HOURS if backtest.AUTO else None,
        "approved": {
            TF_LABEL.get(tf, tf): sorted(entry[1]["approved"])
            for tf, entry in (STATE.get("bt_cache") or {}).items()
        },
        "last_diag": STATE.get("last_diag"),
    }


@router.post("/api/ai/run")
async def ai_run(request: Request):
    gkeys._check_admin(await gkeys._payload(request))
    return await run_cycle()


def track_where(track):
    track = (track or "MAIN").upper()
    if track not in TRACKS:
        raise HTTPException(status_code=400, detail="track হবে MAIN, LAB বা ALL")
    return "" if track == "ALL" else f" WHERE track='{track}'"


@router.get("/api/ai/signals")
async def ai_signals(limit: int = Query(50, ge=1, le=200), track: str = Query("MAIN")):
    where = track_where(track)
    rows = await asyncio.to_thread(
        db_rows, f"SELECT * FROM ai_signals{where} ORDER BY id DESC LIMIT :limit", {"limit": limit}
    )
    return {"signals": rows, "track": track.upper()}


@router.get("/api/ai/research/latest")
async def ai_research_latest():
    rows = await asyncio.to_thread(db_rows, "SELECT * FROM ai_research ORDER BY id DESC LIMIT 1")
    return {"research": rows[0] if rows else None}


@router.get("/api/ai/stats")
async def ai_stats(track: str = Query("MAIN")):
    where = track_where(track)
    rows = await asyncio.to_thread(
        db_rows,
        "SELECT strategy, COUNT(*) AS total, "
        "COUNT(*) FILTER (WHERE status='WIN') AS wins, "
        "COUNT(*) FILTER (WHERE status='LOSS') AS losses, "
        "COUNT(*) FILTER (WHERE status='EXPIRED') AS expired, "
        "COUNT(*) FILTER (WHERE status='OPEN') AS open "
        f"FROM ai_signals{where} GROUP BY strategy ORDER BY strategy",
    )
    for row in rows:
        decided = row["wins"] + row["losses"]
        row["win_rate"] = round(row["wins"] / decided * 100, 1) if decided else None
    return {"strategies": rows}


@router.get("/api/ai/paper")
async def ai_paper(track: str = Query("MAIN")):
    where = track_where(track)
    rows = await asyncio.to_thread(db_rows, f"SELECT * FROM ai_signals{where} ORDER BY created_at ASC, id ASC")
    risk_amount = PAPER_START_BALANCE * PAPER_RISK_PCT / 100
    closed = []
    open_trades = []
    unpriced = 0  # expired trades saved before exit prices were stored

    for s in rows:
        risk_unit = abs(s["entry"] - s["stop_loss"])
        reward_unit = abs(s["take_profit"] - s["entry"])
        rr = reward_unit / risk_unit if risk_unit else 0
        if s["status"] == "OPEN":
            open_trades.append({
                "id": s["id"], "strategy": s["strategy"], "direction": s["direction"],
                "entry": s["entry"], "stop_loss": s["stop_loss"], "take_profit": s["take_profit"],
                "created_at": s["created_at"], "risk_amount": round(risk_amount, 2),
                "units": round(risk_amount / risk_unit, 4) if risk_unit else 0,
            })
            continue
        if s["status"] == "WIN":
            pnl = risk_amount * rr
        elif s["status"] == "LOSS":
            pnl = -risk_amount
        elif s.get("exit_price") is not None and risk_unit:
            side = 1 if s["direction"] == "BUY" else -1
            pnl = risk_amount * (s["exit_price"] - s["entry"]) * side / risk_unit
        else:
            pnl = 0.0
            unpriced += 1
        if risk_unit:
            pnl -= risk_amount * backtest.SPREAD / risk_unit  # same spread cost as the backtest
        closed.append({
            "id": s["id"], "strategy": s["strategy"], "direction": s["direction"],
            "status": s["status"], "pnl": round(pnl, 2), "entry": s["entry"],
            "closed_at": s["closed_at"] or s["created_at"],
        })

    closed.sort(key=lambda t: t["closed_at"])
    equity = PAPER_START_BALANCE
    peak = equity
    max_dd = 0.0
    curve = []
    if rows:
        curve.append({"time": rows[0]["created_at"], "equity": round(equity, 2)})
    by_strategy = {}
    for trade in closed:
        equity += trade["pnl"]
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak * 100)
        curve.append({"time": trade["closed_at"], "equity": round(equity, 2)})
        item = by_strategy.setdefault(trade["strategy"], {"trades": 0, "net_pnl": 0.0})
        item["trades"] += 1
        item["net_pnl"] = round(item["net_pnl"] + trade["pnl"], 2)

    wins = sum(1 for t in closed if t["status"] == "WIN")
    losses = sum(1 for t in closed if t["status"] == "LOSS")
    decided = wins + losses
    net = equity - PAPER_START_BALANCE
    return {
        "start_balance": PAPER_START_BALANCE,
        "risk_pct": PAPER_RISK_PCT,
        "equity": round(equity, 2),
        "net_pnl": round(net, 2),
        "return_pct": round(net / PAPER_START_BALANCE * 100, 2) if PAPER_START_BALANCE else 0,
        "win_rate": round(wins / decided * 100, 1) if decided else None,
        "max_drawdown_pct": round(max_dd, 2),
        "closed_count": len(closed),
        "spread": backtest.SPREAD,
        "expired_unpriced": unpriced,
        "open_count": len(open_trades),
        "open_trades": open_trades,
        "recent_closed": closed[-8:][::-1],
        "by_strategy": by_strategy,
        "curve": curve,
    }


SMC_CACHE = {"time": 0, "data": None, "task": None}


@router.get("/api/ai/smc/zones")
async def ai_smc_zones():
    if not SMC_CACHE["data"]:
        return await build_smc_zones()
    # Serve the saved result at once; rebuild in the background when it is old.
    task = SMC_CACHE["task"]
    if time.time() - SMC_CACHE["time"] >= 120 and (task is None or task.done()):
        SMC_CACHE["task"] = asyncio.create_task(build_smc_zones())
        SMC_CACHE["task"].add_done_callback(lambda t: t.cancelled() or t.exception())
    return SMC_CACHE["data"]


async def build_smc_zones():
    now = time.time()
    from app import main as m

    symbol = m.GOLD_SYMBOL
    results = await asyncio.gather(
        m.fetch_analysis_history(symbol, "60"),
        m.fetch_analysis_history(symbol, "240"),
        return_exceptions=True,
    )
    if isinstance(results[0], Exception):
        raise HTTPException(status_code=502, detail="H1 ক্যান্ডেল পাওয়া যায়নি")
    h1 = results[0]
    h4 = None if isinstance(results[1], Exception) else results[1]
    atr = m.calculate_atr(h1)
    out = smc.analyze(h1, atr, h4)
    data = {
        "zones": out["zones"], "events": out["events"], "sweeps": out["sweeps"],
        "context": out["context"], "generated_at": int(now),
    }
    SMC_CACHE["time"] = now
    SMC_CACHE["data"] = data
    return data


@router.get("/api/ai/context")
async def ai_context():
    if not analyst.STATE["brief"] and not analyst.STATE["restored"]:
        await analyst.load_last_brief()
    return analyst.public_context()


@router.get("/api/ai/news/history")
async def ai_news_history(limit: int = Query(20, ge=1, le=60)):
    return await analyst.news_history(limit)


@router.get("/api/ai/reviews")
async def ai_reviews(limit: int = Query(15, ge=1, le=50)):
    return {"reviews": await analyst.recent_reviews(limit)}


from app import ffcal, outlook  # noqa: E402

router.include_router(ffcal.router)
router.include_router(outlook.router)
