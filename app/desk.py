"""AI desk: every signal is reviewed by the AI before it reaches Telegram.

All candidates of one scan (BUY and SELL together) are reviewed in ONE AI call, next to the trades that are still open.
The AI rates each one YES / MEDIUM (medium risk) / NO, picks at most one side, and may ask to close an open trade
of the opposite side and replace it with the new one.
"""
import os
import time
import json
import asyncio
import logging

from app import analyst

logger = logging.getLogger("gold-ai-lab.desk")

MAX_CANDIDATES = 20      # every matched signal of a scan goes to the AI (one call)
# an open trade is not flipped again before this many minutes (stops BUY -> SELL -> BUY ping-pong)
MIN_SWITCH_SECONDS = int(float(os.getenv("DESK_MIN_SWITCH_MINUTES", "5")) * 60)

LOCKS = {"gold": asyncio.Lock(), "btc": asyncio.Lock()}

VERDICT_TEXT = {"YES": "✅ হ্যাঁ", "MEDIUM": "⚠️ মিডিয়াম রিস্ক", "NO": "❌ না"}


def shortlist(rows, key):
    """Best MAX_CANDIDATES rows by `key`, always keeping the best BUY and the best SELL. Returns their indexes."""
    order = sorted(range(len(rows)), key=lambda i: key(rows[i]), reverse=True)
    best_of_side = {}
    for i in order:
        best_of_side.setdefault(rows[i]["direction"], i)
    keep = list(best_of_side.values())
    keep += [i for i in order if i not in keep]
    return sorted(keep[:MAX_CANDIDATES], key=order.index)


async def technical_snapshot(m, symbol, tfs=("15", "60")):
    """Best effort multi-timeframe picture for the prompt."""
    out = {}
    for tf in tfs:
        try:
            out["M15" if tf == "15" else "H1"] = m.describe_candles(await m.fetch_analysis_history(symbol, tf, bars=160))
        except Exception:
            logger.warning("Desk: no %s candles for %s", tf, symbol)
    return out or None


def _signal_data(index, row):
    risk = abs(row["entry"] - row["stop_loss"])
    return {
        "id": index, "strategy": row["strategy"], "timeframe": row.get("timeframe"), "direction": row["direction"],
        "entry": round(row["entry"], 2), "stop_loss": round(row["stop_loss"], 2),
        "take_profit": round(row["take_profit"], 2),
        "reward_to_risk": round(abs(row["take_profit"] - row["entry"]) / risk, 2) if risk else None,
        "why": str(row.get("reason", ""))[:200],
        "backtest_win_percent": row.get("bt_accuracy"),
        "live_win_percent": row.get("live_accuracy"), "live_trades": row.get("live_sample"),
        "live_avg_r": row.get("live_avg_r"), "record": row.get("accuracy_note"),
    }


def _open_data(trade, price, now):
    sign = 1 if trade["direction"] == "BUY" else -1
    risk = abs(trade["entry"] - trade["stop_loss"])
    return {
        "strategy": trade["strategy"], "timeframe": trade.get("timeframe"), "direction": trade["direction"],
        "entry": round(trade["entry"], 2), "stop_loss": round(trade["stop_loss"], 2),
        "take_profit": round(trade["take_profit"], 2), "current_price": round(price, 2),
        "floating_result_in_R": round(sign * (price - trade["entry"]) / risk, 2) if risk else None,
        "open_minutes": round((now - trade["created_at"]) / 60),
    }


def still_running(trades, price):
    """Drop trades whose stop or target the current price has already passed."""
    out = []
    for t in trades:
        low, high = sorted((t["stop_loss"], t["take_profit"]))
        if low < price < high:
            out.append(t)
    return out


def _prompt(asset, data):
    return (
        f"You are a senior {asset} trader and the final risk desk for automated trade signals. "
        "Review EVERY candidate. verdict: YES = take it, normal risk; MEDIUM = tradable but the risk is noticeably higher; "
        "NO = do not take it. Weigh each strategy's backtest and live accuracy (a small sample means little), the "
        "multi-timeframe picture, the session, news risk, and whether stop and target are realistic. "
        "Then pick AT MOST ONE candidate that should actually be traded now (null if none deserves it). When candidates "
        "point in opposite directions, decide which side has the better evidence. "
        "open_trades are positions already sent to the user. If your pick is opposite to an open trade, set "
        'open_trade_action to "CLOSE" only when the evidence says that trade should be abandoned (whether it is in '
        'profit or loss) and replaced by your pick; otherwise set "KEEP" and pick null. Do not flip on weak or mixed '
        "evidence. Use ONLY the data provided; do not invent prices or news. Return ONLY JSON: "
        '{"reviews": [{"id": 0, "verdict": "YES|MEDIUM|NO", "confidence": 0-100, "reason_bn": "1-2 short Bengali '
        'sentences"}], "pick": id or null, "open_trade_action": "KEEP|CLOSE", "decision_bn": "1-2 short Bengali '
        'sentences on why this side (or nothing)"}. Educational analysis, not financial advice.\n\nDATA:\n'
        + json.dumps(data, ensure_ascii=False)
    )


def parse_decision(parsed, candidates, open_trades, now):
    """Validate the model's answer. Anything unclear becomes NO / nothing picked. None = unusable answer."""
    if not isinstance(parsed, dict) or not isinstance(parsed.get("reviews"), list):
        return None
    reviews = [{"verdict": "NO", "confidence": 0, "reason": "AI এই সিগন্যালে মত দেয়নি"} for _ in candidates]
    for item in parsed["reviews"]:
        try:
            index = int(item["id"])
            if not 0 <= index < len(candidates):
                continue
            verdict = str(item.get("verdict", "NO")).strip().upper()
            confidence = max(0, min(100, int(item.get("confidence") or 0)))
        except (KeyError, TypeError, ValueError):
            continue
        reviews[index] = {"verdict": verdict if verdict in VERDICT_TEXT else "NO", "confidence": confidence,
                          "reason": str(item.get("reason_bn", ""))[:300]}

    try:
        pick = int(parsed["pick"])
    except (KeyError, TypeError, ValueError):
        pick = None
    if pick is not None and (not 0 <= pick < len(candidates) or reviews[pick]["verdict"] == "NO"):
        pick = None

    close, held = [], ""
    if pick is not None:
        opposite = [t for t in open_trades if t["direction"] != candidates[pick]["direction"]]
        if opposite:
            if str(parsed.get("open_trade_action", "")).strip().upper() != "CLOSE":
                pick, held = None, "আগের উল্টো দিকের ট্রেড চালু রাখা হলো"
            elif any(now - t["created_at"] < MIN_SWITCH_SECONDS for t in opposite):
                pick, held = None, "আগের ট্রেড এইমাত্র নেওয়া, এত তাড়াতাড়ি দিক বদলানো হয়নি"
            else:
                close = opposite
    return {"reviews": reviews, "pick": pick, "close": close, "held": held,
            "note": str(parsed.get("decision_bn", ""))[:300]}


async def decide(asset, candidates, open_trades, context=None, technical=None, now=None):
    """One AI call for all candidates. Returns the decision dict, or None when the AI is unavailable."""
    now = now or int(time.time())
    context = context or {}
    brief = context.get("brief")
    price = candidates[0]["entry"]
    data = {
        "candidates": [_signal_data(i, row) for i, row in enumerate(candidates)],
        "open_trades": [_open_data(t, price, now) for t in open_trades],
        "session": context.get("session"),
        "technical": technical or context.get("technical"),
        "news_and_calendar": analyst.brief_for_prompt(brief) if brief else "unavailable",
    }
    body = {
        "contents": [{"parts": [{"text": _prompt(asset, data)}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }
    try:
        result, error = await analyst.gemini_post(body, role="review")
    except Exception:
        logger.exception("Desk AI call failed")
        return None
    if not result:
        logger.warning("Desk AI unavailable: %s", error)
        return None
    decision = parse_decision(analyst.parse_json(result["text"]), candidates, open_trades, now)
    if decision is None:
        return None
    for row, review in zip(candidates, decision["reviews"]):
        # stored as APPROVE / REJECT so the existing lab statistics and pages keep working
        await analyst.log_review(row, "REJECT" if review["verdict"] == "NO" else "APPROVE", review["confidence"],
                                 f"[{review['verdict']}] {review['reason']}")
    return decision


# A signal is sent only when this many different strategies point the same way within one M15 candle.
MIN_AGREE = max(1, int(os.getenv("MIN_AGREE", "1")))
AGREE_WINDOW = 15 * 60


def agreed_side(rows):
    """"BUY" / "SELL" when enough different strategies agree and they outnumber the other side, else None."""
    votes = {"BUY": set(), "SELL": set()}
    for row in rows:
        votes.get(row["direction"], set()).add(row["strategy"])
    buy, sell = len(votes["BUY"]), len(votes["SELL"])
    if buy == sell or max(buy, sell) < MIN_AGREE:
        return None
    return "BUY" if buy > sell else "SELL"


def agrees(direction, rows):
    """MIN_AGREE=1: one strategy is enough and the AI chooses between BUY and SELL."""
    return MIN_AGREE <= 1 or direction == agreed_side(rows)


def flips(open_trades, row, close=()):
    """True when the row is opposite to the latest running trade and the AI did not say to close it."""
    if not open_trades:
        return False
    last = open_trades[-1]
    return last["direction"] != row["direction"] and last not in close


def choose(decision, candidates, allowed, send_all):
    """Which reviewed candidate may be sent: (index or None, trades to close). `allowed` = indexes that pass the rules."""
    ai_pick = decision["pick"]
    pick = ai_pick if ai_pick in allowed else None
    if pick is None and send_all and allowed:
        best = fallback_pick([decision["reviews"][n] for n in allowed])
        pick = None if best is None else allowed[best]
    if pick is None:
        return None, []
    same = ai_pick is not None and candidates[ai_pick]["direction"] == candidates[pick]["direction"]
    return pick, decision["close"] if same else []


def fallback_pick(reviews):
    """SEND_ALL mode, AI picked nothing: YES before MEDIUM, then the existing ranking. A NO is never sent."""
    rank = {"YES": 0, "MEDIUM": 1}
    allowed = [i for i, review in enumerate(reviews) if review["verdict"] in rank]
    return min(allowed, key=lambda i: (rank[reviews[i]["verdict"]], i)) if allowed else None


def comparison_line(candidates, pick):
    """Short text for Telegram when BUY and SELL competed."""
    sides = {}
    for row in candidates:
        acc = row.get("live_accuracy") if (row.get("live_sample") or 0) >= 10 else row.get("bt_accuracy")
        best = sides.get(row["direction"])
        if best is None or (acc or 0) > (best or 0):
            sides[row["direction"]] = acc
    if len(sides) < 2:
        return ""
    text = " বনাম ".join(f"{side} ({'?' if acc is None else str(acc) + '%'})" for side, acc in sorted(sides.items()))
    return f"{text} → AI বেছেছে {candidates[pick]['direction']}"
