import os
import time
import json
import asyncio
import logging
import html as htmllib

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy import text

from app.database import engine
from app import backtest, notify, filters, desk

logger = logging.getLogger("gold-ai-lab.btc")
router = APIRouter()

SYMBOL = os.getenv("BTC_SYMBOL", "Crypto.BTC/USD")
LABEL = "BTC/USD"
TFS = [tf for tf in os.getenv("BTC_TFS", "15").replace(" ", "").split(",") if tf in ("5", "15", "60")] or ["15"]
TF_LABEL = {"5": "M5", "15": "M15", "60": "H1", "240": "H4"}
SPREAD = float(os.getenv("BTC_BACKTEST_SPREAD", "15"))            # USD cost per trade used in the backtest
BT_DAYS = {"5": 30, "15": 90, "60": 180}
BT_HOURS = max(1.0, float(os.getenv("BTC_BACKTEST_HOURS", "6")))
SCAN_SECONDS = max(60, int(float(os.getenv("BTC_SCAN_MINUTES", "1")) * 60))
EXPIRE_SECONDS = int(float(os.getenv("BTC_EXPIRE_HOURS", "3")) * 3600)
MIN_GAP = int(float(os.getenv("BTC_MIN_GAP_MINUTES", "30")) * 60)   # no new BTC signal for this long after one
BT_MIN = float(os.getenv("BTC_BACKTEST_MIN", "40"))               # unapproved strategies need backtest win% above this
STALE_SECONDS = 2 * 3600
AUTO = os.getenv("BTC_AUTO", "1") == "1"
TG_NEW = os.getenv("BTC_TELEGRAM", "1") == "1"

DDL = [
    "CREATE TABLE IF NOT EXISTS btc_backtest (id BIGSERIAL PRIMARY KEY, created_at BIGINT NOT NULL, tf TEXT NOT NULL, result TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS btc_signals ("
    "id BIGSERIAL PRIMARY KEY, created_at BIGINT NOT NULL, strategy TEXT NOT NULL, timeframe TEXT NOT NULL, "
    "direction TEXT NOT NULL, entry DOUBLE PRECISION NOT NULL, stop_loss DOUBLE PRECISION NOT NULL, "
    "take_profit DOUBLE PRECISION NOT NULL, rr DOUBLE PRECISION, confidence INTEGER DEFAULT 0, reason TEXT, "
    "status TEXT NOT NULL DEFAULT 'OPEN', closed_at BIGINT, bt_win DOUBLE PRECISION, bt_trades INTEGER, "
    "vetted BOOLEAN DEFAULT FALSE, note TEXT, telegram_sent BOOLEAN DEFAULT FALSE)",
    "ALTER TABLE btc_signals ADD COLUMN IF NOT EXISTS ai_verdict TEXT",
    "ALTER TABLE btc_signals ADD COLUMN IF NOT EXISTS desk_closed_at BIGINT",
    "ALTER TABLE btc_signals ADD COLUMN IF NOT EXISTS desk_exit_price DOUBLE PRECISION",
]

STATE = {"status": "idle", "progress": 0, "tf": None, "started_at": None, "finished_at": None, "error": None}
SCAN = {"last_run": None, "last_result": None, "last_error": None}
BT = {}                       # tf -> {"approved", "strategies", "tf_label", "generated_at", "result"}
LOCK = asyncio.Lock()
CANDLE_CACHE = {}
LIVE = {"price": None, "ts": None, "recv": 0.0}
LIVE_STATE = {"status": "idle", "error": None}
LIVE_IDLE_S = 60


def _m():
    from app import main as m
    return m


def _sg():
    from app import signals as sg
    return sg


def db_rows(sql, params=None):
    with engine.connect() as connection:
        return [dict(row._mapping) for row in connection.execute(text(sql), params or {})]


def db_exec(sql, params=None):
    with engine.begin() as connection:
        return connection.execute(text(sql), params or {})


def ensure_tables():
    with engine.begin() as connection:
        for statement in DDL:
            connection.execute(text(statement))


def _why(error):
    status = getattr(error, "status_code", None)
    detail = getattr(error, "detail", None) or type(error).__name__
    if status == 403:
        return "Pyth 403: আপনার API কী-তে BTC ফিডের অ্যাক্সেস নেই"
    return (f"Pyth {status}: " if status else "") + str(detail)[:120]


# ---------------------------------------------------------------- backtest (same engine as the gold lab)
def parse_bt(result):
    strategies = (result or {}).get("strategies") or []
    if not strategies or "variants" not in strategies[0]:
        return None
    return {
        "approved": backtest.compute_approved(strategies, result.get("trading_days")),
        "strategies": {row["strategy"]: row["variants"] for row in strategies},
        "tf_label": TF_LABEL.get(result.get("timeframe"), result.get("timeframe") or ""),
        "generated_at": result.get("generated_at"),
        "trading_days": result.get("trading_days"),
    }


async def load_saved():
    for tf in TFS:
        rows = await asyncio.to_thread(
            db_rows, "SELECT result FROM btc_backtest WHERE tf = :tf ORDER BY id DESC LIMIT 1", {"tf": tf}
        )
        if rows:
            try:
                parsed = parse_bt(json.loads(rows[0]["result"]))
                if parsed:
                    BT[tf] = parsed
            except Exception:
                logger.warning("Could not read saved BTC backtest for %s", tf)


async def run_job(tf):
    from app import main as m, signals as sg, smc, classic, classic2, patterns, levels

    cfg = backtest.TF_CONFIG[tf]
    days = min(BT_DAYS[tf], cfg["max_days"])
    base = await backtest.load_history(m, SYMBOL, tf, days)
    STATE["progress"] = 5
    try:
        htf = await backtest.load_history(m, SYMBOL, cfg["htf"], days + 15)
    except Exception:
        htf = []
    if len(base) < 200:
        raise ValueError(f"পর্যাপ্ত ক্যান্ডেল পাওয়া যায়নি ({len(base)}টি)")

    def progress(fraction):
        STATE["progress"] = 5 + round(fraction * 90)

    trades = await asyncio.to_thread(
        backtest.simulate, m, sg, smc, classic, classic2, patterns, levels, base, htf, SPREAD, tf, progress
    )
    result = backtest.build_result(trades, base, htf, days, tf)
    await asyncio.to_thread(
        db_exec, "INSERT INTO btc_backtest (created_at, tf, result) VALUES (:t, :tf, :r)",
        {"t": int(time.time()), "tf": tf, "r": json.dumps(result)},
    )
    parsed = parse_bt(result)
    if parsed:
        BT[tf] = parsed
    return parsed


async def run_all():
    if STATE["status"] == "running":
        return {"status": "busy"}
    STATE.update(status="running", progress=0, tf=None, started_at=int(time.time()), error=None)
    try:
        await asyncio.to_thread(ensure_tables)
        for tf in TFS:
            STATE.update(tf=TF_LABEL[tf], progress=0)
            await run_job(tf)
        STATE.update(status="done", progress=100, finished_at=int(time.time()))
        return {"status": "done", "approved": {TF_LABEL[tf]: len((BT.get(tf) or {}).get("approved", {})) for tf in TFS}}
    except Exception as error:
        logger.exception("BTC backtest failed")
        STATE.update(status="error", error=_why(error), finished_at=int(time.time()))
        return {"status": "error", "error": STATE["error"]}


# ---------------------------------------------------------------- signals
def candidates(m, sg, base, htf, atr):
    from app import smc, classic, classic2, patterns

    out = []
    try:
        rule = sg.rules_signal(m, base)
        if rule and rule["direction"] in ("BUY", "SELL"):
            sl, tp = sg.build_levels(rule["direction"], base[-1]["close"], atr)
            out.append({
                "strategy": "RULES_V1", "direction": rule["direction"], "entry": base[-1]["close"], "stop_loss": sl,
                "take_profit": tp, "confidence": rule["confidence"], "reason": "; ".join(rule["reasons"]),
            })
    except Exception:
        pass
    for source in (
        lambda: smc.analyze(base, atr, htf)["signals"],
        lambda: classic.analyze(m, base, atr),
        lambda: classic2.analyze(m, base, atr),
        lambda: patterns.analyze(m, base, atr),
    ):
        try:
            out.extend(source())
        except Exception:
            pass
    return [c for c in out if c.get("direction") in ("BUY", "SELL") and c.get("strategy")]


def _rr(item):
    risk = abs(item["entry"] - item["stop_loss"])
    return abs(item["take_profit"] - item["entry"]) / risk if risk else 2.0


def lab_rows(strategy, tf_label):
    return db_rows(
        "SELECT status, entry, stop_loss, take_profit FROM btc_signals "
        "WHERE strategy = :s AND timeframe = :tf AND status IN ('WIN', 'LOSS', 'EXPIRED') ORDER BY id DESC LIMIT :n",
        {"s": strategy, "tf": tf_label, "n": _sg().LAB_WINDOW},
    )


def recent_signals(now):
    return db_rows(
        "SELECT strategy, direction FROM btc_signals WHERE created_at > :since", {"since": now - desk.AGREE_WINDOW}
    )


def open_exists(strategy, direction, tf_label, since):
    return bool(db_rows(
        "SELECT 1 FROM btc_signals WHERE strategy = :s AND direction = :d AND timeframe = :tf AND status = 'OPEN' "
        "AND created_at > :since LIMIT 1",
        {"s": strategy, "d": direction, "tf": tf_label, "since": since},
    ))


def last_signal_time():
    rows = db_rows("SELECT COALESCE(MAX(created_at), 0) AS last FROM btc_signals WHERE telegram_sent = TRUE")
    return int(rows[0]["last"]) if rows else 0


def insert_signal(row):
    result = db_exec(
        "INSERT INTO btc_signals (created_at, strategy, timeframe, direction, entry, stop_loss, take_profit, rr, confidence, "
        "reason, bt_win, bt_trades, vetted, note) VALUES (:created_at, :strategy, :timeframe, :direction, :entry, "
        ":stop_loss, :take_profit, :rr, :confidence, :reason, :bt_win, :bt_trades, :vetted, :note)",
        row,
    )
    return result.rowcount == 1


def _esc(value):
    return htmllib.escape(str(value))


def format_new(row):
    up = row["direction"] == "BUY"
    lines = [
        f"{'🟢' if up else '🔴'} <b>₿ BTC সিগন্যাল: {_esc(row['direction'])}</b> ({LABEL} · {_esc(row['timeframe'])})",
        f"কৌশল: <b>{_esc(row['strategy'])}</b>",
        f"এন্ট্রি: <code>{row['entry']:.2f}</code>",
        f"SL: <code>{row['stop_loss']:.2f}</code> · TP: <code>{row['take_profit']:.2f}</code>",
        f"ঝুঁকি-লাভ ১:{row['rr']:.1f}" if row.get("rr") else "",
    ]
    if row.get("bt_win") is not None:
        lines.append(f"📊 ব্যাকটেস্ট: জয় <b>{row['bt_win']}%</b> ({row.get('bt_trades') or 0} ট্রেড) · "
                     + ("অনুমোদিত কৌশল" if row.get("vetted") else "অনুমোদন পায়নি, সাবধান"))
    if row.get("desk_verdict"):
        lines.append("🧠 AI রায়: <b>" + _esc(row["desk_verdict"]) + "</b>")
    if not row.get("desk_verdict"):
        lines.append("🤖 AI যাচাই হয়নি (Gemini লিমিট/ত্রুটি)")
    if row.get("weak_note"):
        lines.append("⚠️ দুর্বল কৌশল: " + _esc(row["weak_note"]))
    if row.get("desk_comparison"):
        lines.append("⚖️ " + _esc(row["desk_comparison"]))
    if row.get("desk_note"):
        lines.append(_esc(row["desk_note"]))
    if row.get("ai_reason"):
        lines.append("🤖 AI: " + _esc(row["ai_reason"][:260]))
    lines.append("⏱ ক্রিপ্টো ২৪/৭ চলে, ঝুঁকি বেশি। শিক্ষামূলক বিশ্লেষণ, বিনিয়োগ পরামর্শ নয়")
    return "\n".join(line for line in lines if line)


def format_result(signal, outcome):
    risk = abs(signal["entry"] - signal["stop_loss"])
    reward = abs(signal["take_profit"] - signal["entry"])
    head = {"WIN": "✅ <b>টার্গেট (TP) হিট</b>", "LOSS": "❌ <b>স্টপ লস (SL) হিট</b>", "EXPIRED": "⏱ <b>সময় শেষ</b>"}.get(outcome, outcome)
    r_text = f" (+{reward / risk:.1f}R)" if outcome == "WIN" and risk else (" (-1R)" if outcome == "LOSS" else "")
    return (
        f"{head}{r_text}\n₿ {LABEL} · {_esc(signal['strategy'])} · {_esc(signal['direction'])} · {_esc(signal['timeframe'])}\n"
        f"এন্ট্রি <code>{signal['entry']:.2f}</code> → SL <code>{signal['stop_loss']:.2f}</code> / TP <code>{signal['take_profit']:.2f}</code>"
    )


async def tg(text_value, kind):
    """Same Telegram bot/chat as the gold signals (Settings on the main Signals page)."""
    try:
        cfg = await notify.load_settings()
        if not (cfg["enabled"] and cfg["token"] and cfg["chat_id"]):
            return False
        if (kind == "new" and not cfg["notify_new"]) or (kind == "result" and not cfg["notify_result"]):
            return False
        ok, error = await notify.send(text_value, cfg)
        if not ok:
            logger.warning("BTC telegram failed: %s", error)
        return ok
    except Exception:
        logger.warning("BTC telegram error")
        return False


async def resolve_open(m):
    rows = await asyncio.to_thread(db_rows, "SELECT * FROM btc_signals WHERE status = 'OPEN'")
    if not rows:
        return 0
    try:
        candles = await m.fetch_analysis_history(SYMBOL, "5", bars=288)
    except Exception:
        logger.warning("BTC: could not load M5 candles to resolve signals")
        candles = []
    now, done = int(time.time()), 0
    for signal in rows:
        outcome = None
        for candle in candles:
            if candle["time"] <= signal["created_at"]:
                continue
            if signal["direction"] == "BUY":
                hit_sl, hit_tp = candle["low"] <= signal["stop_loss"], candle["high"] >= signal["take_profit"]
            else:
                hit_sl, hit_tp = candle["high"] >= signal["stop_loss"], candle["low"] <= signal["take_profit"]
            if hit_sl:
                outcome = "LOSS"
                break
            if hit_tp:
                outcome = "WIN"
                break
        if outcome is None and now - signal["created_at"] > EXPIRE_SECONDS:
            outcome = "EXPIRED"
        if outcome:
            await asyncio.to_thread(
                db_exec, "UPDATE btc_signals SET status = :s, closed_at = :t WHERE id = :id",
                {"s": outcome, "t": now, "id": signal["id"]},
            )
            done += 1
            if signal.get("telegram_sent") and not signal.get("desk_closed_at"):
                await tg(format_result(signal, outcome), "result")
    return done


def open_sent_trades(now):
    return db_rows(
        "SELECT * FROM btc_signals WHERE telegram_sent = TRUE AND status = 'OPEN' AND desk_closed_at IS NULL "
        "AND created_at > :since ORDER BY id",
        {"since": now - EXPIRE_SECONDS},
    )


async def publish_batch(rows):
    """AI reviews all new BTC signals together; at most one goes to Telegram. Every row is saved for the record.
    Returns (created names, telegram sent count)."""
    async with desk.LOCKS["btc"]:
        sg, now = _sg(), int(time.time())
        fresh, seen = [], set()
        for row in rows:
            key = (row["strategy"], row["direction"], row["timeframe"])
            if key in seen or await asyncio.to_thread(open_exists, *key, now - EXPIRE_SECONDS):
                continue
            seen.add(key)
            rec = sg.lab_record(await asyncio.to_thread(lab_rows, row["strategy"], row["timeframe"]))
            fresh.append({**row, "bt_accuracy": row.get("bt_win"), "live_accuracy": rec["accuracy"],
                          "live_sample": rec["n"], "live_avg_r": rec["avg_r"]})
        for row in fresh:
            row.update(ai_verdict=None, note="")
            if not row.get("eligible", True):
                row["note"] = "শুধু লগ: ব্যাকটেস্ট/লাইভ রেকর্ড যথেষ্ট ভালো নয়"
                row["weak_note"] = "ব্যাকটেস্ট/লাইভ রেকর্ড দুর্বল"
        # every matched signal goes to the AI; "block" only decides whether it may be sent
        side = desk.agreed_side([*rows, *await asyncio.to_thread(recent_signals, now)])
        open_trades = await asyncio.to_thread(open_sent_trades, now)
        last_at = await asyncio.to_thread(last_signal_time)
        in_gap = bool(MIN_GAP and last_at and now - last_at < MIN_GAP)
        for row in fresh:
            if not (sg.SEND_ALL or row.get("eligible", True)):
                row["block"] = row["note"]
            elif row["direction"] != side:
                row["block"] = "শুধু লগ: যথেষ্ট স্ট্র্যাটেজি একমত নয়"
            elif in_gap:
                row["block"] = "শুধু লগ: আগের সিগন্যালের বিরতির মধ্যে"
            else:
                row["block"] = ""
        review = fresh

        candidates, decision = [], None
        if review:
            candidates = [review[n] for n in desk.shortlist(review, lambda r: (not r["block"], r.get("bt_accuracy") or 0))]
            open_trades = desk.still_running(open_trades, candidates[0]["entry"])
            technical = await desk.technical_snapshot(_m(), SYMBOL)
            decision = await desk.decide("Bitcoin (BTC/USD)", candidates, open_trades, technical=technical, now=now)
            for row in review:
                row["note"] = row["block"] or ("AI যাচাই হয়নি" if decision is None else "AI রিভিউয়ের তালিকায় জায়গা হয়নি")
        winner, close = None, []
        if decision:
            allowed = [n for n, row in enumerate(candidates) if not row["block"]]
            pick, to_close = desk.choose(decision, candidates, allowed, sg.SEND_ALL)
            if pick is not None and desk.flips(open_trades, candidates[pick], to_close):
                pick = None
            for n, (row, review) in enumerate(zip(candidates, decision["reviews"])):
                label = desk.VERDICT_TEXT[review["verdict"]]
                row.update(ai_verdict="REJECT" if review["verdict"] == "NO" else "APPROVE",
                           note=f"AI: {label}. {row['block']} {decision['held']} {review['reason']}"[:400])
                if n == pick:
                    winner, close = row, to_close
                    row.update(desk_verdict=label, desk_note=decision["held"] or decision["note"], ai_reason=review["reason"],
                               desk_comparison=desk.comparison_line(candidates, n))
        elif sg.SEND_ALL or not sg.AI_REQUIRED:
            winner = next((r for r in candidates if not r["block"] and not desk.flips(open_trades, r)), None)

        created, sent = [], 0
        for row in fresh:
            if not await asyncio.to_thread(insert_signal, row):
                continue
            created.append(f"{row['strategy']}@{row['timeframe']}")
            await asyncio.to_thread(
                db_exec, "UPDATE btc_signals SET ai_verdict = :v WHERE created_at = :t AND strategy = :s AND timeframe = :tf",
                {"v": row["ai_verdict"], "t": row["created_at"], "s": row["strategy"], "tf": row["timeframe"]},
            )
        if winner and TG_NEW:
            for trade in close:
                if await tg("₿ " + notify.format_close(trade, winner), "new"):
                    await asyncio.to_thread(
                        db_exec, "UPDATE btc_signals SET desk_closed_at = :t, desk_exit_price = :p WHERE id = :id",
                        {"t": now, "p": winner["entry"], "id": trade["id"]},
                    )
            if await tg(format_new(winner), "new"):
                sent = 1
                await asyncio.to_thread(
                    db_exec,
                    "UPDATE btc_signals SET telegram_sent = TRUE WHERE created_at = :t AND strategy = :s AND timeframe = :tf",
                    {"t": winner["created_at"], "s": winner["strategy"], "tf": winner["timeframe"]},
                )
        return created, sent


async def scan_once():
    if LOCK.locked():
        return {"status": "busy"}
    async with LOCK:
        now = int(time.time())
        SCAN["last_run"] = now
        m, sg = _m(), _sg()
        try:
            await resolve_open(m)
            pool, diag = [], {"no_backtest": [], "stale": [], "candidates": 0, "blocked": 0}
            for tf in TFS:
                bt = BT.get(tf)
                label = TF_LABEL[tf]
                if not bt or not bt["strategies"]:
                    diag["no_backtest"].append(label)
                    continue
                base = await m.fetch_analysis_history(SYMBOL, tf, bars=sg.STRAT_WINDOW[tf])
                htf = await m.fetch_analysis_history(SYMBOL, "60" if tf in ("5", "15") else "240", bars=160)
                if now - base[-1]["time"] > STALE_SECONDS:
                    diag["stale"].append(label)
                    continue
                atr = m.calculate_atr(base)
                if not atr:
                    continue
                try:
                    flag_set = filters.flags(m, base, htf, atr, base[-1]["time"])
                except Exception:
                    flag_set = None
                level_ctx = {"base": base, "atr": atr, "now": base[-1]["time"], "tf": tf}
                for raw in candidates(m, sg, base, htf, atr):
                    diag["candidates"] += 1
                    item = sg.gate_item(raw, bt["approved"], flag_set, level_ctx, None)
                    vetted = item is not None
                    item = item or raw
                    acc, trades = sg.backtest_accuracy(bt, item["strategy"], _rr(item))
                    eligible = vetted or (acc is not None and acc > BT_MIN)
                    rec = sg.lab_record(await asyncio.to_thread(lab_rows, item["strategy"], label))
                    if rec["n"] >= sg.LAB_MIN_TRADES and sg.lab_problems(acc, rec):
                        eligible = False           # enough live BTC trades and they are not good enough
                    if not eligible:
                        diag["blocked"] += 1       # still logged and tracked, never sent
                    expectancy = ((bt["approved"].get(item["strategy"]) or {}).get("expectancy_r")) or 0
                    pool.append((1 if vetted else 0, expectancy, acc or 0, {
                        "created_at": now, "strategy": item["strategy"], "timeframe": label, "direction": item["direction"],
                        "entry": item["entry"], "stop_loss": item["stop_loss"], "take_profit": item["take_profit"],
                        "rr": round(_rr(item), 2), "confidence": int(item.get("confidence") or 0),
                        "reason": str(item.get("reason", ""))[:400], "bt_win": acc, "bt_trades": trades,
                        "vetted": vetted, "note": "", "eligible": eligible,
                    }))
            pool.sort(key=lambda p: p[:3], reverse=True)
            created, sent = [], 0
            if pool:
                created, sent = await publish_batch([p[3] for p in pool])
            SCAN["last_result"] = {"status": "ok", "created": created, "telegram_sent": sent, **diag}
            SCAN["last_error"] = None
        except Exception as error:
            logger.exception("BTC scan failed")
            SCAN["last_error"] = _why(error)
            SCAN["last_result"] = {"status": "error"}
        return SCAN["last_result"]


# ---------------------------------------------------------------- live BTC price (one Pyth websocket feed)
async def live_loop():
    import websockets

    api_key = os.getenv("PYTH_API_KEY", "").strip()
    if not api_key:
        LIVE_STATE.update(status="no_key", error="PYTH_API_KEY নেই")
        return
    m = _m()
    index = 0
    while True:
        try:
            response = await m.pyth_get("/symbols", params={"query": SYMBOL}, timeout=20)
            items = response.json() if response.status_code == 200 else []
            items = [i for i in items if isinstance(i, dict) and i.get("symbol") == SYMBOL]
            item = next((i for i in items if i.get("state") == "stable"), items[0] if items else None)
            if not item or item.get("pyth_lazer_id") is None:
                LIVE_STATE.update(status="no_feed", error="Pyth-এ BTC ফিড পাওয়া যায়নি")
                await asyncio.sleep(60)
                continue
            feed_id, channel = int(item["pyth_lazer_id"]), item.get("min_channel") or m.PYTH_CHANNEL
            url = m.PYTH_WS_URLS[index % len(m.PYTH_WS_URLS)]
            async with websockets.connect(
                url, additional_headers={"Authorization": f"Bearer {api_key}"},
                ping_interval=20, ping_timeout=20, close_timeout=5, max_size=2**21,
            ) as ws:
                await ws.send(json.dumps({
                    "type": "subscribe", "subscriptionId": 1, "priceFeedIds": [feed_id],
                    "properties": ["price", "exponent", "feedUpdateTimestamp"], "formats": [],
                    "channel": channel, "ignoreInvalidFeeds": True, "deliveryFormat": "json", "parsed": True,
                }))
                LIVE_STATE.update(status="connected", error=None)
                while True:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=LIVE_IDLE_S)
                    except asyncio.TimeoutError:
                        raise ConnectionError("no data")
                    try:
                        message = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if message.get("type") == "subscriptionError":
                        LIVE_STATE["error"] = str(message)[:300]
                        continue
                    if message.get("type") != "streamUpdated":
                        continue
                    parsed = message.get("parsed") or {}
                    ts = (int(parsed.get("timestampUs") or 0) / 1e6) or time.time()
                    for feed in parsed.get("priceFeeds") or []:
                        try:
                            if int(feed.get("priceFeedId", -1)) == feed_id and feed.get("price") is not None:
                                LIVE.update(price=float(feed["price"]) * (10 ** int(feed["exponent"])), ts=ts, recv=time.time())
                                LIVE_STATE["status"] = "streaming"
                        except (TypeError, ValueError, KeyError):
                            continue
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LIVE_STATE.update(status="reconnecting", error=type(error).__name__)
            index += 1
            await asyncio.sleep(3)


# ---------------------------------------------------------------- background
async def backtest_loop():
    await asyncio.sleep(45)
    while True:
        try:
            ages = [int(time.time()) - int(BT[tf]["generated_at"] or 0) if tf in BT else None for tf in TFS]
            if STATE["status"] != "running" and any(a is None or a >= BT_HOURS * 3600 for a in ages):
                logger.info("BTC auto backtest started")
                await run_all()
                if STATE["status"] == "error":
                    await asyncio.sleep(1800)
        except Exception:
            logger.exception("BTC backtest loop failed")
        await asyncio.sleep(600)


async def scan_loop():
    await asyncio.sleep(60)
    while True:
        try:
            await scan_once()
        except Exception:
            logger.exception("BTC scan loop failed")
        await asyncio.sleep(SCAN_SECONDS)


async def start_background():
    try:
        await asyncio.to_thread(ensure_tables)
        await load_saved()
    except Exception:
        logger.exception("Could not prepare BTC tables")
        return
    asyncio.create_task(live_loop())
    if AUTO:
        asyncio.create_task(backtest_loop())
        asyncio.create_task(scan_loop())


# ---------------------------------------------------------------- API
async def _payload(request):
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@router.get("/btc", include_in_schema=False)
def btc_page():
    return FileResponse(_m().FRONTEND_DIR / "btc.html", headers={"Cache-Control": "no-store"})


@router.get("/api/btc/status")
async def btc_status():
    now = int(time.time())
    return {
        "symbol": SYMBOL, "label": LABEL, "timeframes": [TF_LABEL[t] for t in TFS], "auto": AUTO,
        "backtest": dict(STATE), "scan": dict(SCAN), "live": dict(LIVE_STATE),
        "approved": {TF_LABEL[t]: len((BT.get(t) or {}).get("approved", {})) for t in TFS},
        "backtest_age_s": {TF_LABEL[t]: (now - int(BT[t]["generated_at"])) if t in BT and BT[t].get("generated_at") else None for t in TFS},
        "settings": {"spread": SPREAD, "min_gap_min": MIN_GAP // 60, "bt_min": BT_MIN, "expire_h": EXPIRE_SECONDS / 3600},
    }


@router.get("/api/btc/live")
async def btc_live():
    now = time.time()
    return {"status": LIVE_STATE["status"], "error": LIVE_STATE["error"], "price": LIVE["price"], "ts": LIVE["ts"],
            "age": round(now - LIVE["recv"], 1) if LIVE["price"] is not None else None}


HIST = {}          # tf -> {"c": {time: candle}, "at": ts, "tried": bars, "tried_at": ts}
HIST_LOCKS = {}
MAX_BARS = 5000
CHUNK_BARS = 450


async def history(tf, bars, since=None):
    """Newest candles come from one small request; older history is pulled in chunks once and kept in memory."""
    m = _m()
    step = int(tf) * 60
    async with HIST_LOCKS.setdefault(tf, asyncio.Lock()):
        h = HIST.setdefault(tf, {"c": {}, "at": 0.0, "tried": 0, "tried_at": 0.0})
        now = int(time.time())
        if not h["c"] or time.time() - h["at"] >= 8:
            last = max(h["c"]) if h["c"] else None
            start = last - 2 * step if last else now - CHUNK_BARS * step
            for c in await backtest.fetch_range(m, SYMBOL, tf, start, now):
                h["c"][c["time"]] = c
            h["at"] = time.time()
        if since is None and len(h["c"]) < bars and not (h["tried"] >= bars and time.time() - h["tried_at"] < 600):
            try:
                for _ in range(14):
                    if len(h["c"]) >= bars or not h["c"]:
                        break
                    oldest = min(h["c"])
                    chunk = await backtest.fetch_range(m, SYMBOL, tf, oldest - CHUNK_BARS * step, oldest - 1)
                    if not chunk:
                        break
                    for c in chunk:
                        h["c"][c["time"]] = c
            except Exception:
                logger.warning("BTC: older history could not be loaded completely")
            h["tried"], h["tried_at"] = bars, time.time()
        if len(h["c"]) > MAX_BARS + 500:
            for t in sorted(h["c"])[: len(h["c"]) - MAX_BARS]:
                h["c"].pop(t, None)
        ordered = [h["c"][t] for t in sorted(h["c"])]
    if since is not None:
        return [c for c in ordered if c["time"] >= since]
    return ordered[-bars:]


@router.get("/api/btc/candles")
async def btc_candles(tf: str = Query("15"), bars: int = Query(300, ge=60, le=MAX_BARS), since: int | None = Query(None, ge=0)):
    if tf not in ("5", "15", "60"):
        raise HTTPException(status_code=400, detail="অজানা টাইমফ্রেম")
    try:
        candles = await history(tf, bars, since)
    except Exception as error:
        raise HTTPException(status_code=502, detail="চার্টের ডেটা আনা যায়নি — " + _why(error))
    if not candles and since is None:
        raise HTTPException(status_code=404, detail="এই মুহূর্তে ক্যান্ডেল নেই")
    return {"tf": tf, "candles": candles, "count": len(candles), "max_bars": MAX_BARS}


SMC_CACHE = {"time": 0.0, "data": None}


@router.get("/api/btc/smc/zones")
async def btc_smc_zones():
    """Same H1 (with H4 trend) SMC analysis as the gold chart."""
    now = time.time()
    if SMC_CACHE["data"] and now - SMC_CACHE["time"] < 120:
        return SMC_CACHE["data"]
    from app import smc

    m = _m()
    h1, h4 = await asyncio.gather(
        m.fetch_analysis_history(SYMBOL, "60"),
        m.fetch_analysis_history(SYMBOL, "240"),
        return_exceptions=True,
    )
    if isinstance(h1, Exception):
        raise HTTPException(status_code=502, detail="H1 ক্যান্ডেল পাওয়া যায়নি")
    out = smc.analyze(h1, m.calculate_atr(h1), None if isinstance(h4, Exception) else h4)
    data = {k: out[k] for k in ("zones", "events", "sweeps", "context")}
    data["generated_at"] = int(now)
    SMC_CACHE.update(time=now, data=data)
    return data


def track_where(track):
    """MAIN = sent to Telegram (the main page), LAB = logged only, ALL = every signal."""
    return {"MAIN": " WHERE telegram_sent = TRUE", "LAB": " WHERE telegram_sent IS NOT TRUE", "ALL": ""}.get(
        str(track).upper(), " WHERE telegram_sent = TRUE")


@router.get("/api/btc/signals")
async def btc_signals(limit: int = Query(60, ge=1, le=200), track: str = Query("MAIN")):
    rows = await asyncio.to_thread(
        db_rows, f"SELECT * FROM btc_signals{track_where(track)} ORDER BY id DESC LIMIT :n", {"n": limit})
    return {"signals": rows}


@router.get("/api/btc/stats")
async def btc_stats(track: str = Query("MAIN")):
    rows = await asyncio.to_thread(
        db_rows, f"SELECT status, rr, COUNT(*) AS n FROM btc_signals{track_where(track)} GROUP BY status, rr")
    total = {"WIN": 0, "LOSS": 0, "EXPIRED": 0, "OPEN": 0}
    net_r = 0.0
    for row in rows:
        total[row["status"]] = total.get(row["status"], 0) + int(row["n"])
        if row["status"] == "WIN":
            net_r += float(row["rr"] or 2.0) * int(row["n"])
        elif row["status"] == "LOSS":
            net_r -= int(row["n"])
    decided = total["WIN"] + total["LOSS"]
    return {"total": total, "win_rate": round(total["WIN"] / decided * 100, 1) if decided else None, "net_r": round(net_r, 2)}


@router.get("/api/btc/backtest")
async def btc_backtest():
    out = {}
    for tf in TFS:
        bt = BT.get(tf)
        if not bt:
            continue
        approved = [
            {"strategy": name, "filters": a.get("fid"), "rr": a.get("rr"), "win_rate": a.get("win_rate"),
             "trades": a.get("trades"), "expectancy_r": a.get("expectancy_r")}
            for name, a in bt["approved"].items()
        ]
        approved.sort(key=lambda a: (a["expectancy_r"] or 0), reverse=True)
        out[TF_LABEL[tf]] = {"generated_at": bt.get("generated_at"), "trading_days": bt.get("trading_days"), "approved": approved,
                             "strategies_tested": len(bt["strategies"])}
    return {"state": dict(STATE), "result": out}


@router.post("/api/btc/backtest/run")
async def btc_backtest_run(request: Request):
    notify._check_admin(await _payload(request))
    if STATE["status"] == "running":
        return {"status": "busy"}
    asyncio.create_task(run_all())
    return {"status": "started"}


@router.post("/api/btc/scan")
async def btc_scan(request: Request):
    notify._check_admin(await _payload(request))
    return await scan_once()
