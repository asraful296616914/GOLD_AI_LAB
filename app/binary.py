import os
import time
import json
import bisect
import asyncio
import logging
import html as htmllib
from collections import defaultdict
from datetime import datetime, timezone, timedelta

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy import text

from app.database import engine
from app import backtest, notify, binary_analytics

logger = logging.getLogger("gold-ai-lab.binary")
router = APIRouter()

PAIRS = ["EUR/USD", "USD/JPY"]
BASE_TF = "5"
BAR_SEC = 300
EXPIRIES = (1, 2, 3)  # in M5 candles -> 5, 10 and 15 minutes
WINDOW = 300
MIN_BARS = 60

AUTO = os.getenv("BINARY_AUTO", "1") == "1"
# No backtests: every strategy that fires sends its signal (5 / 10 / 15 minutes). The signal shows the strategy's own LIVE record.
# Optional filter (off by default): skip a strategy once it has >= MIN_LIVE_TRADES finished live trades and a win rate below MIN_LIVE_WIN.
MIN_LIVE_WIN = float(os.getenv("BINARY_MIN_LIVE_WIN", "0"))
MIN_LIVE_TRADES = int(os.getenv("BINARY_MIN_LIVE_TRADES", "20"))
TZ_OFFSET_H = 6  # Bangladesh time, used only for display
# Broker return on a winning trade (0.85 = 85%). Only used for the profit / drawdown analytics, never for signals.
PAYOUT = float(os.getenv("BINARY_PAYOUT", "0.85"))

# Trading window in UTC. Asia session (and the quiet Sydney hours) are skipped:
# London 07-16, New York 12-21 -> trade only 07:00-21:00 UTC, Monday to Friday.
_start, _end = os.getenv("BINARY_SESSION_UTC", "7-21").split("-")
SESSION_START, SESSION_END = int(_start), int(_end)

DDL = [
    "CREATE TABLE IF NOT EXISTS binary_signals ("
    "id BIGSERIAL PRIMARY KEY, created_at BIGINT NOT NULL, pair TEXT NOT NULL, strategy TEXT NOT NULL, "
    "direction TEXT NOT NULL, expiry_min INTEGER NOT NULL, candle_time BIGINT NOT NULL, entry_time BIGINT NOT NULL, "
    "expire_time BIGINT NOT NULL, entry_price DOUBLE PRECISION NOT NULL, exit_price DOUBLE PRECISION, "
    "outcome TEXT NOT NULL DEFAULT 'OPEN', resolved_at BIGINT, bt_win DOUBLE PRECISION, bt_trades INTEGER, "
    "oos_win DOUBLE PRECISION, session TEXT, telegram_sent BOOLEAN DEFAULT FALSE)",
    "ALTER TABLE binary_signals ADD COLUMN IF NOT EXISTS shadow BOOLEAN NOT NULL DEFAULT FALSE",
    "DROP INDEX IF EXISTS binary_signals_pair_candle",
    "CREATE UNIQUE INDEX IF NOT EXISTS binary_signals_unique ON binary_signals (pair, candle_time, strategy, expiry_min)",
]

SCAN = {"last_run": None, "last_result": None, "last_error": None}
SYMBOLS = {}
SCAN_LOCK = asyncio.Lock()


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


# ---------------------------------------------------------------- sessions
def _utc(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def session_allowed(ts):
    """Weekdays, inside the London/New York window; the Asia session is skipped."""
    dt = _utc(ts)
    return dt.weekday() < 5 and SESSION_START <= dt.hour < SESSION_END


def session_name(ts):
    hour = _utc(ts).hour
    if hour < SESSION_START or hour >= SESSION_END:
        return "Asia (বাদ)"
    if hour < 12:
        return "London"
    if hour < 16:
        return "London + New York"
    return "New York"


def bd_time(ts):
    return (_utc(ts) + timedelta(hours=TZ_OFFSET_H)).strftime("%H:%M")


def decimals(pair):
    return 3 if pair.endswith("JPY") else 5


# ---------------------------------------------------------------- data
FEEDS = {}        # pair -> {"id": pyth_lazer_id, "channel": min_channel}  (only stable feeds)
CATALOG = {"at": 0.0, "try": 0.0, "data": {}}   # pair -> {"state", "channel", "id", "symbol"} from Pyth's public list
NOTES = {"coming_soon": "Pyth-এ এই ফিড এখনো চালু হয়নি (coming soon)"}


async def load_catalog(m):
    """One public /symbols call for all FX pairs (no per-pair calls, so no rate-limit trouble)."""
    if CATALOG["data"] and time.time() - CATALOG["at"] < 3600:
        return CATALOG["data"]
    if time.time() - CATALOG["try"] < 20:
        return CATALOG["data"]
    CATALOG["try"] = time.time()
    try:
        response = await m.pyth_get("/symbols", params={"asset_type": "fx"}, timeout=30)
        data = response.json() if response.status_code == 200 else []
    except Exception:
        logger.warning("Could not load Pyth FX symbol list")
        return CATALOG["data"]
    by_symbol = {i.get("symbol"): i for i in data if isinstance(i, dict)}
    out = {}
    for pair in PAIRS:
        item = by_symbol.get(f"FX.{pair}")
        if item:
            out[pair] = {
                "state": item.get("state"), "channel": item.get("min_channel") or m.PYTH_CHANNEL,
                "id": item.get("pyth_lazer_id"), "symbol": item["symbol"],
            }
    if out:
        CATALOG.update(at=time.time(), data=out)
    return CATALOG["data"]


def feed_state(pair):
    """'stable' / 'coming_soon' / ... from Pyth's list, or None when the list is not loaded yet."""
    info = CATALOG["data"].get(pair)
    if info:
        return info["state"]
    return "unlisted" if CATALOG["data"] else None


def feed_ok(pair):
    return feed_state(pair) in (None, "stable")   # unknown -> still try


async def resolve_symbols(m):
    """Pyth symbol + live feed id per pair, taken from the public list. Only 'stable' feeds get a live stream."""
    catalog = await load_catalog(m)
    for pair in PAIRS:
        info = catalog.get(pair)
        SYMBOLS[pair] = info["symbol"] if info else f"FX.{pair}"
        if info and info["state"] == "stable" and info["id"] is not None:
            FEEDS[pair] = {"id": int(info["id"]), "channel": info["channel"]}
        else:
            FEEDS.pop(pair, None)
    return SYMBOLS


def _reason(error):
    status = getattr(error, "status_code", None)
    if status == 403:
        return "Pyth 403: আপনার API কী-তে এই ফিডের অ্যাক্সেস নেই"
    if status == 429:
        return "Pyth 429: রেট লিমিট"
    if status == 401:
        return "Pyth 401: API কী ঠিক নেই"
    detail = getattr(error, "detail", None)
    if isinstance(detail, dict):
        detail = detail.get("message")
    return (f"Pyth {status}: " if status else "") + str(detail or type(error).__name__)[:90]


async def probe(m, symbol, resolution, start, end):
    """Like backtest.fetch_range, but also says WHY there is no data. Returns (candles, reason)."""
    endpoint = f"/{m.PYTH_CHANNEL}/history"
    try:
        response = await m.pyth_get(
            endpoint, params={"symbol": symbol, "from": start, "to": end, "resolution": resolution},
            headers=m.get_pyth_headers(), timeout=30,
        )
    except Exception as error:
        return [], _reason(error)
    if response.status_code != 200:
        return [], _reason(type("E", (), {"status_code": response.status_code, "detail": response.text[:90]})())
    try:
        data = response.json()
    except ValueError:
        return [], "Pyth থেকে ভুল JSON এসেছে"
    if not isinstance(data, dict) or data.get("s") not in ("ok", "no_data"):
        note = data.get("errmsg") if isinstance(data, dict) else None
        return [], "Pyth: " + str(note or (data.get("s") if isinstance(data, dict) else "ভুল রেসপন্স"))[:90]
    t, o, h, l, c = (data.get(key) or [] for key in ("t", "o", "h", "l", "c"))
    if len({len(t), len(o), len(h), len(l), len(c)}) != 1:
        return [], "Pyth থেকে অসম্পূর্ণ ক্যান্ডেল এসেছে"
    candles = [
        {"time": int(t[i]), "open": float(o[i]), "high": float(h[i]), "low": float(l[i]), "close": float(c[i])}
        for i in range(len(t))
    ]
    return candles, ("ok" if candles else "no_data")


def gather(m, sg, window, htf_window, atr):
    """All strategies of the gold lab, reused here only for their BUY/SELL direction."""
    from app import smc, classic, classic2, patterns, binary_strats

    found = []
    for source in (
        lambda: smc.analyze(window, atr, htf_window)["signals"],
        lambda: classic.analyze(m, window, atr),
        lambda: classic2.analyze(m, window, atr),
        lambda: patterns.analyze(m, window, atr),
        lambda: binary_strats.analyze(window, atr),
    ):
        try:
            found.extend(source())
        except Exception:
            pass
    try:
        rule = sg.rules_signal(m, window)
        if rule and rule.get("direction") in ("BUY", "SELL"):
            found.append({"strategy": "RULES_V1", "direction": rule["direction"]})
    except Exception:
        pass
    out = {}
    for item in found:
        if item.get("direction") in ("BUY", "SELL") and item.get("strategy") and item["strategy"] not in out:
            out[item["strategy"]] = item["direction"]
    return out


def _esc(value):
    return htmllib.escape(str(value))


def format_signal(row):
    up = row["direction"] == "BUY"
    d = decimals(row["pair"])
    lines = [
        f"{'🟢' if up else '🔴'} <b>বাইনারি সিগন্যাল: {'CALL ⬆️' if up else 'PUT ⬇️'}</b>",
        f"📌 পেয়ার: <b>{_esc(row['pair'])}</b> · M{row['expiry_min']} বিশ্লেষণ",
        f"⏱ এন্ট্রি: <b>{bd_time(row['entry_time'])}</b> (বাংলাদেশ সময়) · এক্সপায়ারি: <b>{row['expiry_min']} মিনিট</b>",
        f"💰 ক্যান্ডেল ক্লোজ: <code>{row['entry_price']:.{d}f}</code>",
        f"🧠 কৌশল: <b>{_esc(row['strategy'])}</b>",
        (f"📊 কৌশলের লাইভ রেকর্ড: জয় <b>{row['bt_win']}%</b> ({row['bt_trades']} ট্রেড)" if row.get("bt_trades")
         else "📊 কৌশলের লাইভ রেকর্ড: নতুন (এখনো কোনো ফলাফল নেই)"),
        f"🕒 সেশন: {_esc(row['session'])}",
        "⚠️ আগের ফলাফল ভবিষ্যতের গ্যারান্টি নয়। শুধু ঝুঁকি নিতে পারেন এমন অংকে ট্রেড করুন।",
    ]
    return "\n".join(lines)


def format_result(row, outcome):
    head = {"WIN": "✅ <b>জয়</b>", "LOSS": "❌ <b>হার</b>", "DRAW": "➖ <b>ড্র (সমান)</b>"}.get(outcome, outcome)
    d = decimals(row["pair"])
    return (
        f"{head} · {_esc(row['pair'])} · {'CALL' if row['direction'] == 'BUY' else 'PUT'} · {row['expiry_min']} মিনিট\n"
        f"{_esc(row['strategy'])}\n"
        f"এন্ট্রি <code>{row['entry_price']:.{d}f}</code> → এক্সপায়ারি <code>{row['exit_price']:.{d}f}</code>"
    )


def format_group(rows):
    if len(rows) == 1:
        return format_signal(rows[0])
    first = rows[0]
    d = decimals(first["pair"])
    ordered = sorted(rows, key=lambda r: (r["direction"] != "BUY", -(r["bt_win"] or 0), r["expiry_min"]))
    lines = [
        f"📣 <b>বাইনারি সিগন্যাল · {_esc(first['pair'])}</b> · M5",
        f"⏱ এন্ট্রি: <b>{bd_time(first['entry_time'])}</b> (বাংলাদেশ সময়) · ক্যান্ডেল ক্লোজ: <code>{first['entry_price']:.{d}f}</code>",
        f"🕒 সেশন: {_esc(first['session'])}",
        "",
    ]
    for r in ordered:
        up = r["direction"] == "BUY"
        lines.append(
            f"{'🟢 CALL ⬆️' if up else '🔴 PUT ⬇️'} · {r['expiry_min']} মিনিট · {_esc(r['strategy'])} "
            + (f"(লাইভ জয় {r['bt_win']}%, {r['bt_trades']} ট্রেড)" if r.get("bt_trades") else "(নতুন)")
        )
    if len(lines) > 36:  # Telegram's limit is 4096 characters: keep the best rows, say how many were cut
        cut_rows = len(lines) - 36
        lines = lines[:36] + [f"… আরও {cut_rows}টি সিগন্যাল (বাইনারি পেজে দেখুন)"]
    if len({r["direction"] for r in rows}) > 1:
        lines.append("⚠️ কৌশলগুলোর দিক এক নয়, সতর্ক থাকুন।")
    lines.append("⚠️ আগের ফলাফল ভবিষ্যতের গ্যারান্টি নয়। শুধু ঝুঁকি নিতে পারেন এমন অংকে ট্রেড করুন।")
    return "\n".join(lines)


def format_result_group(items):
    if len(items) == 1:
        return format_result(items[0][0], items[0][1])
    first = items[0][0]
    d = decimals(first["pair"])
    icon = {"WIN": "✅", "LOSS": "❌", "DRAW": "➖"}
    lines = [f"📊 <b>ফলাফল · {_esc(first['pair'])}</b> · এক্সপায়ারি দাম <code>{first['exit_price']:.{d}f}</code>"]
    for r, outcome in items:
        lines.append(
            f"{icon.get(outcome, outcome)} {'CALL' if r['direction'] == 'BUY' else 'PUT'} · {r['expiry_min']} মিনিট · {_esc(r['strategy'])}"
        )
    return "\n".join(lines)


TG_CACHE = {"at": 0.0, "data": None}
TG_LAST_TEST = {"at": 0.0}


async def tg_load(force=False):
    """Binary has its OWN bot token / chat id (stored as binary_telegram_*); it never uses the gold bot."""
    if not force and TG_CACHE["data"] is not None and time.time() - TG_CACHE["at"] < 60:
        return TG_CACHE["data"]
    stored = {}
    try:
        await asyncio.to_thread(db_exec, notify.DDL)
        rows = await asyncio.to_thread(db_rows, "SELECT key, value FROM ai_settings WHERE key LIKE 'binary_telegram_%'")
        stored = {row["key"]: row["value"] for row in rows}
    except Exception:
        logger.warning("Could not load binary telegram settings")
    cfg = {
        "token": (stored.get("binary_telegram_token") or os.getenv("BINARY_TELEGRAM_BOT_TOKEN", "")).strip(),
        "chat_id": (stored.get("binary_telegram_chat_id") or os.getenv("BINARY_TELEGRAM_CHAT_ID", "")).strip(),
        "enabled": stored.get("binary_telegram_enabled", "1") == "1",
        "notify_new": stored.get("binary_telegram_new", "1") == "1",
        "notify_result": stored.get("binary_telegram_result", "1") == "1",
    }
    TG_CACHE.update(at=time.time(), data=cfg)
    return cfg


async def tg_store(values):
    await asyncio.to_thread(db_exec, notify.DDL)
    for key, value in values.items():
        await asyncio.to_thread(
            db_exec,
            "INSERT INTO ai_settings (key, value) VALUES (:key, :value) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            {"key": key, "value": value},
        )
    TG_CACHE["data"] = None


async def tg_send(text_value, kind):
    try:
        cfg = await tg_load()
        if not (cfg["enabled"] and cfg["token"] and cfg["chat_id"]):
            return False
        if kind == "new" and not cfg["notify_new"]:
            return False
        if kind == "result" and not cfg["notify_result"]:
            return False
        ok, error = await notify.send(text_value, cfg)
        if not ok:
            logger.warning("Binary telegram failed: %s", error)
        return ok
    except Exception:
        logger.warning("Binary telegram error")
        return False


# ---------------------------------------------------------------- live scan
def insert_signal(row):
    result = db_exec(
        "INSERT INTO binary_signals (created_at, pair, strategy, direction, expiry_min, candle_time, entry_time, expire_time, "
        "entry_price, bt_win, bt_trades, oos_win, session, shadow) VALUES (:created_at, :pair, :strategy, :direction, :expiry_min, "
        ":candle_time, :entry_time, :expire_time, :entry_price, :bt_win, :bt_trades, :oos_win, :session, :shadow) "
        "ON CONFLICT (pair, candle_time, strategy, expiry_min) DO NOTHING",
        {"shadow": False, **row},
    )
    return result.rowcount == 1


async def live_records(pair):
    """Finished live results per (strategy, expiry) -> {"trades", "win"}."""
    rows = await asyncio.to_thread(
        db_rows,
        "SELECT strategy, expiry_min, outcome, COUNT(*) AS n FROM binary_signals "
        "WHERE pair = :pair AND outcome IN ('WIN', 'LOSS') GROUP BY strategy, expiry_min, outcome",
        {"pair": pair},
    )
    raw = {}
    for r in rows:
        slot = raw.setdefault((r["strategy"], r["expiry_min"]), {"WIN": 0, "LOSS": 0})
        slot[r["outcome"]] = int(r["n"])
    return {k: {"trades": v["WIN"] + v["LOSS"], "win": round(v["WIN"] / (v["WIN"] + v["LOSS"]) * 100, 1)}
            for k, v in raw.items() if v["WIN"] + v["LOSS"]}


async def recent_m5(m, symbol, now, bars=900):
    """Newest closed-or-forming M5 candles, fetched in 450-candle chunks (newest chunk first, so M5 still works if an older chunk fails)."""
    out, end = {}, now
    for n in range((bars + 449) // 450):
        start = end - 450 * BAR_SEC
        try:
            chunk = await backtest.fetch_range(m, symbol, BASE_TF, start, end)
        except Exception:
            if n == 0:
                raise
            break
        for c in chunk:
            out[c["time"]] = c
        end = start
    return [out[k] for k in sorted(out)]


async def scan_pair(m, sg, pair, symbol, now):
    """Each timeframe (M5 / M10 / M15) is analysed on its own candles, right when one of its candles closes.

    A strategy only trades on the timeframe where it confirms, and the expiry equals that timeframe (one candle).
    If several confirmations arrive together, only the single best one is sent (see binary_analytics.pick_best).
    """
    candles = await recent_m5(m, symbol, now)
    candles = [c for c in candles if c["time"] + BAR_SEC <= now]
    candles.sort(key=lambda c: c["time"])
    if len(candles) < 100:
        return []
    last = candles[-1]
    close_time = last["time"] + BAR_SEC
    if now - close_time > 150 or not session_allowed(close_time):
        return []  # market closed / stale data / outside the trading window
    try:
        htf = await backtest.fetch_range(m, symbol, "60", now - 200 * 3600, now)
        htf = [c for c in htf if c["time"] + 3600 <= close_time]
    except Exception:
        htf = []
    done = await asyncio.to_thread(
        db_rows, "SELECT 1 FROM binary_signals WHERE pair = :pair AND entry_time = :t AND shadow = FALSE LIMIT 1",
        {"pair": pair, "t": close_time})
    if done:
        return []  # this candle close already produced its one real signal (e.g. a manual scan ran first)
    records = await live_records(pair)
    candidates = []
    for k in EXPIRIES:
        tf = k * 5
        size = tf * 60
        if close_time % size:
            continue  # this timeframe's candle has not closed yet
        series = aggregate(candles, tf)
        need = tf // 5
        if len(series) < 60 or series[-1]["time"] + size != close_time or \
                sum(1 for c in candles[-need:] if c["time"] >= series[-1]["time"]) != need:
            continue  # not enough history, or the newest candle has a missing M5 piece
        window = series[-WINDOW:]
        atr = m.calculate_atr(window)
        if not atr:
            continue
        found = gather(m, sg, window, htf[-160:] if htf else None, atr)
        if not found:
            continue
        # a strategy waits ~15 minutes after its previous signal on the same timeframe
        recent = await asyncio.to_thread(
            db_rows,
            "SELECT DISTINCT strategy FROM binary_signals WHERE pair = :pair AND expiry_min = :e "
            "AND entry_time > :since AND entry_time < :now_close",
            {"pair": pair, "e": tf, "since": close_time - 900, "now_close": close_time},
        )
        blocked = {r["strategy"] for r in recent}
        for strategy, direction in found.items():
            if strategy in blocked:
                continue
            rec = records.get((strategy, tf))
            if MIN_LIVE_WIN and rec and rec["trades"] >= MIN_LIVE_TRADES and rec["win"] < MIN_LIVE_WIN:
                continue  # optional filter on the strategy's own live results
            candidates.append({"strategy": strategy, "direction": direction, "tf": tf, "rec": rec,
                               "candle_time": series[-1]["time"]})
    best = binary_analytics.pick_best(candidates)
    if not best:
        return []

    def build(c, shadow):
        rec = c["rec"]
        return {
            "created_at": int(now), "pair": pair, "strategy": c["strategy"], "direction": c["direction"],
            "expiry_min": c["tf"], "candle_time": c["candle_time"], "entry_time": close_time,
            "expire_time": close_time + c["tf"] * 60, "entry_price": last["close"],
            # these two columns hold the strategy's LIVE record at signal time (no backtests)
            "bt_win": rec["win"] if rec else None, "bt_trades": rec["trades"] if rec else 0, "oos_win": None,
            "session": session_name(close_time), "shadow": shadow,
        }

    # The best confirmation is the real signal. The others are saved as "shadow" signals: never sent, never counted in the
    # real P&L, but their outcomes still build each strategy's live record, so new strategies are not starved of data.
    rows = [build(best, False)]
    rows += [build(c, True) for c in candidates if c is not best]
    return rows


async def scan_once():
    if SCAN_LOCK.locked():
        return {"status": "busy"}
    async with SCAN_LOCK:
        now = int(time.time())
        SCAN["last_run"] = now
        if not session_allowed(now):
            SCAN["last_result"] = {"status": "outside_session"}
            return SCAN["last_result"]
        m, sg = _m(), _sg()
        try:
            symbols = await resolve_symbols(m)
            sent, found = 0, 0
            for pair in PAIRS:
                if pair not in symbols or not feed_ok(pair):
                    continue
                try:
                    rows = await scan_pair(m, sg, pair, symbols[pair], now)
                except Exception:
                    logger.warning("Binary scan failed for %s", pair)
                    continue
                fresh = []
                for row in rows or []:
                    if await asyncio.to_thread(insert_signal, row) and not row.get("shadow"):
                        fresh.append(row)
                if not fresh:
                    continue
                found += len(fresh)
                if await tg_send(format_group(fresh), "new"):
                    sent += len(fresh)
                    for row in fresh:
                        await asyncio.to_thread(
                            db_exec,
                            "UPDATE binary_signals SET telegram_sent = TRUE WHERE pair = :p AND candle_time = :c "
                            "AND strategy = :s AND expiry_min = :e",
                            {"p": pair, "c": row["candle_time"], "s": row["strategy"], "e": row["expiry_min"]},
                        )
                await asyncio.sleep(0.2)
            SCAN["last_result"] = {"status": "ok", "new_signals": found, "telegram_sent": sent}
            SCAN["last_error"] = None
        except Exception as error:
            logger.exception("Binary scan failed")
            SCAN["last_error"] = str(error)[:200]
            SCAN["last_result"] = {"status": "error"}
        return SCAN["last_result"]


async def resolve_open():
    now = int(time.time())
    rows = await asyncio.to_thread(
        db_rows, "SELECT * FROM binary_signals WHERE outcome = 'OPEN' AND expire_time <= :now ORDER BY id LIMIT 60", {"now": now - 8}
    )
    if not rows:
        return 0
    m = _m()
    symbols = await resolve_symbols(m)
    done = 0
    settled = []
    for row in rows:
        if row["pair"] not in symbols:
            await asyncio.to_thread(
                db_exec, "UPDATE binary_signals SET outcome = 'VOID', resolved_at = :t WHERE id = :id", {"t": now, "id": row["id"]}
            )
            continue
        try:
            candles = await backtest.fetch_range(m, symbols[row["pair"]], BASE_TF, row["entry_time"] - BAR_SEC, row["expire_time"] + BAR_SEC)
            target = row["expire_time"] - BAR_SEC
            exit_bar = next((c for c in candles if c["time"] == target), None)
            if exit_bar is None:
                if now - row["expire_time"] > 1800:
                    await asyncio.to_thread(
                        db_exec, "UPDATE binary_signals SET outcome = 'VOID', resolved_at = :t WHERE id = :id", {"t": now, "id": row["id"]}
                    )
                continue
            diff = exit_bar["close"] - row["entry_price"]
            sign = 1 if row["direction"] == "BUY" else -1
            outcome = "DRAW" if diff == 0 else ("WIN" if diff * sign > 0 else "LOSS")
            await asyncio.to_thread(
                db_exec, "UPDATE binary_signals SET outcome = :o, exit_price = :x, resolved_at = :t WHERE id = :id",
                {"o": outcome, "x": exit_bar["close"], "t": now, "id": row["id"]},
            )
            done += 1
            if row.get("telegram_sent"):
                settled.append(({**row, "exit_price": exit_bar["close"]}, outcome))
        except Exception:
            logger.warning("Binary resolve failed for id=%s", row.get("id"))
    groups = {}
    for item in settled:
        groups.setdefault((item[0]["pair"], item[0]["expire_time"]), []).append(item)
    for items in groups.values():
        await tg_send(format_result_group(items), "result")
        await asyncio.sleep(0.2)
    return done


# ---------------------------------------------------------------- background loops
async def scan_loop():
    await asyncio.sleep(30)
    while True:
        now = time.time()
        await asyncio.sleep(max(1.0, (now // BAR_SEC + 1) * BAR_SEC + 8 - now))
        try:
            await resolve_open()
            await scan_once()
        except Exception:
            logger.exception("Binary scan loop failed")


async def start_background():
    try:
        await asyncio.to_thread(ensure_tables)
    except Exception:
        logger.exception("Could not prepare binary tables")
        return
    asyncio.create_task(live_loop())
    if AUTO:
        asyncio.create_task(scan_loop())


# ---------------------------------------------------------------- chart + market watch
CANDLE_CACHE = {}
MARKET_CACHE = {"at": 0.0, "data": None}


MAX_BARS = int(os.getenv("BINARY_MAX_BARS", "5000"))   # ~17 days of M5 candles
CHUNK_BARS = 450      # candles per Pyth request
PARALLEL = 4          # requests in flight at once
TAIL_TTL = 5          # seconds: the newest candles are refreshed at most this often
HISTORY = {}          # pair -> {"c": {time: candle}, "tail_at": ts, "reason": str, "ext_bars": int, "ext_at": ts}
HIST_LOCKS = {}


def aggregate(candles, tf):
    """Build M10 / M15 candles from M5 candles (aligned to the timeframe boundary; the last one may still be forming)."""
    if tf == 5:
        return candles
    size = tf * 60
    out, cur = [], None
    for c in candles:
        bucket = c["time"] - c["time"] % size
        if cur is None or cur["time"] != bucket:
            cur = {"time": bucket, "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"]}
            out.append(cur)
        else:
            cur["high"] = max(cur["high"], c["high"])
            cur["low"] = min(cur["low"], c["low"])
            cur["close"] = c["close"]
    return out


async def chart_candles(pair, bars=300, since=None, tf=5):
    """Fast, deep candle history. Newest candles come from one small request; older history is fetched in parallel
    chunks once, kept in memory and only extended afterwards."""
    factor = max(1, int(tf) // 5)
    bars = max(1, int(bars))
    want = min(bars * factor + factor, MAX_BARS)      # M5 candles needed to build `bars` candles of this timeframe
    m = _m()
    await resolve_symbols(m)
    if not feed_ok(pair):
        raise HTTPException(status_code=404, detail=NOTES["coming_soon"])
    symbol = SYMBOLS[pair]
    async with HIST_LOCKS.setdefault(pair, asyncio.Lock()):
        h = HISTORY.setdefault(pair, {"c": {}, "tail_at": 0.0, "reason": "no_data", "ext_bars": 0, "ext_at": 0.0})
        now = int(time.time())
        # 1) newest candles: one cheap request
        if not h["c"] or time.time() - h["tail_at"] >= TAIL_TTL:
            last = max(h["c"]) if h["c"] else None
            start = last - 2 * BAR_SEC if last else now - CHUNK_BARS * BAR_SEC
            candles, reason = await probe(m, symbol, BASE_TF, start, now)
            for c in candles:
                h["c"][c["time"]] = c
            h["reason"], h["tail_at"] = reason, time.time()
        # 2) older history: parallel waves of chunks, only while we hold fewer candles than asked for
        retry_ok = not (h["ext_bars"] >= want and time.time() - h["ext_at"] < 600)
        if len(h["c"]) < want and retry_ok and since is None:
            gate = asyncio.Semaphore(PARALLEL)
            oldest = min(h["c"]) if h["c"] else now
            span = CHUNK_BARS * BAR_SEC

            async def one(end):
                async with gate:
                    return await probe(m, symbol, BASE_TF, end - span, end)

            for _wave in range(8):
                if len(h["c"]) >= want:
                    break
                ends = [oldest - 1 - i * span for i in range(PARALLEL)]
                results = await asyncio.gather(*(one(e) for e in ends))
                failed = False
                for candles, reason in results:
                    if reason not in ("ok", "no_data"):
                        failed, h["reason"] = True, reason
                    for c in candles:
                        h["c"][c["time"]] = c
                oldest -= PARALLEL * span
                if failed:
                    break
            h["ext_bars"], h["ext_at"] = want, time.time()
        if len(h["c"]) > MAX_BARS + 500:
            for t in sorted(h["c"])[: len(h["c"]) - MAX_BARS]:
                h["c"].pop(t, None)
        if not h["c"]:
            reason = h["reason"]
            raise HTTPException(status_code=404, detail="ডেটা নেই — " + ("মার্কেট বন্ধ বা ডেটা আসেনি" if reason in ("ok", "no_data") else reason))
        ordered = [h["c"][t] for t in sorted(h["c"])]
    if since is not None:
        size = int(tf) * 60
        return [c for c in aggregate([c for c in ordered if c["time"] >= since - size], int(tf)) if c["time"] >= since]
    series_out = aggregate(ordered[-want:], int(tf))[-bars:]
    if int(tf) == 5:
        CANDLE_CACHE[pair] = (time.time(), series_out)
    return series_out


async def market_overview():
    if MARKET_CACHE["data"] is not None and time.time() - MARKET_CACHE["at"] < 30:
        return MARKET_CACHE["data"]
    m = _m()
    symbols = await resolve_symbols(m)
    gate = asyncio.Semaphore(3)
    now = int(time.time())

    async def one(pair):
        if not feed_ok(pair):
            return {"pair": pair, "price": None, "reason": "coming_soon", "note": NOTES["coming_soon"]}
        async with gate:
            candles, reason = await probe(m, symbols[pair], BASE_TF, now - 40 * BAR_SEC, now)
            if "429" in reason:           # one polite retry
                await asyncio.sleep(1.5)
                candles, reason = await probe(m, symbols[pair], BASE_TF, now - 40 * BAR_SEC, now)
            if not candles:
                weekend = reason in ("ok", "no_data")
                return {"pair": pair, "price": None, "reason": "no_data" if weekend else "error",
                        "note": "এই মুহূর্তে ক্যান্ডেল নেই (মার্কেট বন্ধ?)" if weekend else reason}
            candles.sort(key=lambda c: c["time"])
            last = candles[-1]
            ref = candles[-13] if len(candles) >= 13 else candles[0]
            return {
                "pair": pair, "price": last["close"], "time": last["time"], "ref_price": ref["close"],
                "change_pct": round((last["close"] - ref["close"]) / ref["close"] * 100, 3) if ref["close"] else None,
                "open": now - (last["time"] + BAR_SEC) < 900,
            }

    rows = await asyncio.gather(*(one(p) for p in PAIRS))
    for row in rows:
        row["decimals"] = decimals(row["pair"])
    MARKET_CACHE.update(at=time.time(), data=rows)
    return rows


# ---------------------------------------------------------------- live price stream (all 18 pairs, one websocket)
LIVE = {}   # pair -> {"price", "ts", "recv"}
LIVE_STATE = {"status": "idle", "error": None, "since": None}
LIVE_IDLE_S = 60  # reconnect (next Pyth endpoint) when the stream is silent this long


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
            await resolve_symbols(m)
            by_channel, id_to_pair = {}, {}
            for pair in PAIRS:
                feed = FEEDS.get(pair)
                if feed:
                    by_channel.setdefault(feed["channel"], []).append(feed["id"])
                    id_to_pair[feed["id"]] = pair
            if not by_channel:
                LIVE_STATE.update(status="no_feeds", error="Pyth ফিড আইডি পাওয়া যায়নি")
                await asyncio.sleep(60)
                continue
            url = m.PYTH_WS_URLS[index % len(m.PYTH_WS_URLS)]
            async with websockets.connect(
                url, additional_headers={"Authorization": f"Bearer {api_key}"},
                ping_interval=20, ping_timeout=20, close_timeout=5, max_size=2**21,
            ) as ws:
                for number, (channel, ids) in enumerate(by_channel.items(), 1):
                    await ws.send(json.dumps({
                        "type": "subscribe", "subscriptionId": number, "priceFeedIds": ids,
                        "properties": ["price", "exponent", "feedUpdateTimestamp"], "formats": [],
                        "channel": channel, "ignoreInvalidFeeds": True, "deliveryFormat": "json", "parsed": True,
                    }))
                LIVE_STATE.update(status="connected", error=None, since=time.time())
                while True:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=LIVE_IDLE_S)
                    except asyncio.TimeoutError:
                        raise ConnectionError(f"no data for {LIVE_IDLE_S}s")
                    try:
                        message = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    kind = message.get("type")
                    if kind == "subscriptionError":
                        LIVE_STATE["error"] = str(message)[:300]
                        continue
                    if kind != "streamUpdated":
                        continue
                    parsed = message.get("parsed") or {}
                    ts = (int(parsed.get("timestampUs") or 0) / 1e6) or time.time()
                    for feed in parsed.get("priceFeeds") or []:
                        try:
                            pair = id_to_pair.get(int(feed.get("priceFeedId", -1)))
                            price, exponent = feed.get("price"), feed.get("exponent")
                            if pair is None or price is None or exponent is None:
                                continue
                            LIVE[pair] = {"price": float(price) * (10 ** int(exponent)), "ts": ts, "recv": time.time()}
                        except (TypeError, ValueError):
                            continue
                    LIVE_STATE["status"] = "streaming"
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LIVE_STATE.update(status="reconnecting", error=type(error).__name__)
            logger.warning("Binary live stream disconnected (%s)", type(error).__name__)
            index += 1
            await asyncio.sleep(3)


# ---------------------------------------------------------------- API
async def _admin(request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    notify._check_admin(payload if isinstance(payload, dict) else {})


@router.get("/binary", include_in_schema=False)
def binary_page():
    m = _m()
    return FileResponse(m.FRONTEND_DIR / "binary.html", headers={"Cache-Control": "no-store"})


@router.get("/api/binary/status")
async def binary_status():
    now = int(time.time())
    try:
        await load_catalog(_m())
    except Exception:
        pass
    return {
        "pairs": PAIRS, "expiries_min": [k * 5 for k in EXPIRIES], "min_live_win": MIN_LIVE_WIN, "min_live_trades": MIN_LIVE_TRADES,
        "session_window_utc": f"{SESSION_START:02d}:00-{SESSION_END:02d}:00",
        "session_open": session_allowed(now), "session_now": session_name(now),
        "auto": AUTO,
        "scan": dict(SCAN), "live": {"status": LIVE_STATE["status"], "error": LIVE_STATE["error"]},
        "unsupported": [p for p in PAIRS if not feed_ok(p)],
    }


@router.post("/api/binary/scan")
async def binary_scan(request: Request):
    await _admin(request)
    await resolve_open()
    return await scan_once()


@router.get("/api/binary/signals")
async def binary_signals(limit: int = Query(50, ge=1, le=200), pair: str = Query(""), shadow: bool = Query(False)):
    if pair and pair not in PAIRS:
        raise HTTPException(status_code=400, detail="অজানা পেয়ার")
    if pair:
        where, params = "WHERE pair = :pair", {"pair": pair, "limit": limit}
    else:
        names = {f"p{i}": p for i, p in enumerate(PAIRS)}
        where, params = "WHERE pair IN (" + ", ".join(f":{k}" for k in names) + ")", {**names, "limit": limit}
    if not shadow:
        where += " AND shadow = FALSE"  # shadow signals were never sent, so they are hidden unless asked for
    rows = await asyncio.to_thread(db_rows, f"SELECT * FROM binary_signals {where} ORDER BY id DESC LIMIT :limit", params)
    return {"signals": rows}


@router.get("/api/binary/stats")
async def binary_stats():
    rows = await asyncio.to_thread(
        db_rows,
        "SELECT pair, outcome, COUNT(*) AS n FROM binary_signals WHERE shadow = FALSE GROUP BY pair, outcome",
    )
    total = {"WIN": 0, "LOSS": 0, "DRAW": 0, "OPEN": 0, "VOID": 0}
    per_pair = {}
    for row in rows:
        if row["pair"] not in PAIRS:
            continue
        total[row["outcome"]] = total.get(row["outcome"], 0) + int(row["n"])
        slot = per_pair.setdefault(row["pair"], {"WIN": 0, "LOSS": 0, "DRAW": 0, "OPEN": 0, "VOID": 0})
        slot[row["outcome"]] = slot.get(row["outcome"], 0) + int(row["n"])
    decided = total["WIN"] + total["LOSS"]
    for slot in per_pair.values():
        d = slot["WIN"] + slot["LOSS"]
        slot["win_rate"] = round(slot["WIN"] / d * 100, 1) if d else None
    names = {f"p{i}": p for i, p in enumerate(PAIRS)}
    srows = await asyncio.to_thread(
        db_rows,
        "SELECT strategy, expiry_min, outcome, COUNT(*) AS n FROM binary_signals WHERE pair IN ("
        + ", ".join(f":{k}" for k in names) + ") GROUP BY strategy, expiry_min, outcome",
        names,
    )
    strat = {}
    for r in srows:
        slot = strat.setdefault((r["strategy"], r["expiry_min"]), {"WIN": 0, "LOSS": 0, "DRAW": 0, "OPEN": 0, "VOID": 0})
        slot[r["outcome"]] = slot.get(r["outcome"], 0) + int(r["n"])
    per_strategy = []
    for (name, expiry), v in strat.items():
        d = v["WIN"] + v["LOSS"]
        per_strategy.append({"strategy": name, "expiry_min": expiry, "win": v["WIN"], "loss": v["LOSS"], "draw": v["DRAW"],
                             "open": v["OPEN"], "decided": d, "win_rate": round(v["WIN"] / d * 100, 1) if d else None})
    per_strategy.sort(key=lambda x: (x["win_rate"] is None, -(x["win_rate"] or 0), -x["decided"]))
    return {"total": total, "win_rate": round(total["WIN"] / decided * 100, 1) if decided else None,
            "per_pair": per_pair, "per_strategy": per_strategy}


@router.get("/api/binary/analytics")
async def binary_analytics_api(pair: str = Query("")):
    """Pro performance numbers (profit factor, drawdown, equity curve, breakdowns) from real live outcomes."""
    if pair and pair not in PAIRS:
        raise HTTPException(status_code=400, detail="অজানা পেয়ার")
    names = {f"p{i}": p for i, p in enumerate(PAIRS)}
    where, params = ("WHERE pair = :pair", {"pair": pair}) if pair else (
        "WHERE pair IN (" + ", ".join(f":{k}" for k in names) + ")", names)
    rows = await asyncio.to_thread(
        db_rows,
        "SELECT entry_time, pair, strategy, direction, expiry_min, outcome, session FROM binary_signals "
        f"{where} AND shadow = FALSE AND outcome IN ('WIN', 'LOSS', 'DRAW')",
        params,
    )
    return binary_analytics.compute(rows, PAYOUT)


@router.get("/api/binary/candles")
async def binary_candles(pair: str = Query("EUR/USD"), bars: int = Query(300, ge=60, le=MAX_BARS),
                         since: int | None = Query(None, ge=0), tf: int = Query(5)):
    if pair not in PAIRS:
        raise HTTPException(status_code=400, detail="অজানা পেয়ার")
    if tf not in (5, 10, 15):
        raise HTTPException(status_code=400, detail="টাইমফ্রেম হবে ৫, ১০ বা ১৫ মিনিট")
    try:
        candles = await chart_candles(pair, bars, since, tf)
    except HTTPException:
        raise
    except Exception as error:
        logger.warning("Binary candles failed for %s (%s)", pair, type(error).__name__)
        raise HTTPException(status_code=502, detail="চার্টের ডেটা আনা যায়নি")
    return {"pair": pair, "decimals": decimals(pair), "candles": candles, "count": len(candles), "tf": tf, "max_bars": MAX_BARS}


async def tg_status():
    cfg = await tg_load(force=True)
    return {
        "configured": bool(cfg["token"] and cfg["chat_id"]),
        "token_hint": ("…" + cfg["token"][-4:]) if cfg["token"] else "",
        "chat_id": cfg["chat_id"],
        "enabled": cfg["enabled"], "notify_new": cfg["notify_new"], "notify_result": cfg["notify_result"],
        "admin_protected": bool(os.getenv("ADMIN_KEY", "")),
    }


@router.get("/api/binary/telegram")
async def binary_tg_status():
    return await tg_status()


@router.post("/api/binary/telegram/save")
async def binary_tg_save(request: Request):
    payload = await notify._payload(request)
    notify._check_admin(payload)
    values = {}
    token = str(payload.get("token", "")).strip()
    chat_id = str(payload.get("chat_id", "")).strip()
    if token:
        if not notify.TOKEN_RE.match(token):
            raise HTTPException(status_code=400, detail="টোকেনের ফরম্যাট ঠিক নয় (যেমন 123456789:AA...)")
        values["binary_telegram_token"] = token
    if chat_id:
        if not notify.CHAT_RE.match(chat_id):
            raise HTTPException(status_code=400, detail="চ্যাট আইডি ঠিক নয় (সংখ্যা, অথবা @চ্যানেলনাম)")
        values["binary_telegram_chat_id"] = chat_id
    values["binary_telegram_enabled"] = "1" if payload.get("enabled", True) else "0"
    values["binary_telegram_new"] = "1" if payload.get("notify_new", True) else "0"
    values["binary_telegram_result"] = "1" if payload.get("notify_result", True) else "0"
    await tg_store(values)
    return await tg_status()


@router.post("/api/binary/telegram/test")
async def binary_tg_test(request: Request):
    payload = await notify._payload(request)
    notify._check_admin(payload)
    if time.time() - TG_LAST_TEST["at"] < 10:
        raise HTTPException(status_code=429, detail="কয়েক সেকেন্ড পরে আবার চেষ্টা করুন")
    TG_LAST_TEST["at"] = time.time()
    cfg = await tg_load(force=True)
    ok, error = await notify.send("✅ GOLD AI LAB · বাইনারি: টেলিগ্রাম সংযোগ ঠিক আছে। ৫, ১০ ও ১৫ মিনিটের সিগন্যাল ও ফলাফল এখানে আসবে।", cfg)
    return {"ok": ok, "error": error}


@router.post("/api/binary/telegram/clear")
async def binary_tg_clear(request: Request):
    payload = await notify._payload(request)
    notify._check_admin(payload)
    await tg_store({"binary_telegram_token": "", "binary_telegram_chat_id": ""})
    return await tg_status()


@router.get("/api/binary/market")
async def binary_market():
    try:
        return {"markets": await market_overview(), "session_open": session_allowed(int(time.time()))}
    except Exception as error:
        logger.warning("Binary market failed (%s)", type(error).__name__)
        raise HTTPException(status_code=502, detail="মার্কেটের ডেটা আনা যায়নি")


@router.get("/api/binary/live")
async def binary_live():
    now = time.time()
    return {
        "status": LIVE_STATE["status"], "error": LIVE_STATE["error"], "now": int(now),
        "feeds": len(FEEDS), "missing": [p for p in PAIRS if p not in FEEDS],
        "prices": {pair: {"price": v["price"], "ts": v["ts"], "age": round(now - v["recv"], 1)} for pair, v in LIVE.items()},
    }
