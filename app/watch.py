"""Per-second strategy watcher (hybrid mode) for the gold, BTC and binary sections.

Every second the live price is put into the still-forming candle and every strategy of the section is evaluated again.
Nothing is sent on a single glance: a setup must keep matching (WATCH_CONFIRM_SECONDS window, at least 80% of the
seconds) and must pass the same backtest / lab / AI gates as the normal scan. Only then is the signal created, through
the same functions the 5-minute scan uses (same duplicate checks, same Telegram path).

Binary options always enter at a candle close, so there the watcher only follows the matches live (they are shown on
/watch); the real binary signal is still confirmed and sent by the existing candle-close scan.

Everything is best effort: an error here never touches the rest of the app. Kill switch: WATCH_ENABLED=0.
"""
import os
import time
import json
import asyncio
import logging
from collections import deque

from fastapi import APIRouter
from fastapi.responses import FileResponse

logger = logging.getLogger("gold-ai-lab.watch")
router = APIRouter()

ENABLED = os.getenv("WATCH_ENABLED", "1") == "1"
SECTIONS = [s.strip() for s in os.getenv("WATCH_SECTIONS", "gold,btc,binary").split(",") if s.strip()]
INTERVAL = max(1.0, float(os.getenv("WATCH_INTERVAL_SECONDS", "1")))
CONFIRM_N = max(3, int(os.getenv("WATCH_CONFIRM_SECONDS", "10")))      # window length in seconds
CONFIRM_MIN = max(2, round(CONFIRM_N * 0.8))                           # seconds inside the window that must match
COOLDOWN = int(float(os.getenv("WATCH_COOLDOWN_MINUTES", "15")) * 60)  # same strategy/direction/timeframe: no repeat
REFRESH = int(os.getenv("WATCH_REFRESH_SECONDS", "60"))                # closed-candle history reload (gold / BTC)
MAX_PRICE_AGE = 20                                                     # seconds without a live tick -> pause

STATE = {name: {"status": "idle", "price": None, "age": None, "eval_ms": None, "cycle_s": None, "last_eval": None,
                "matches": [], "error": None} for name in ("gold", "btc", "binary")}
STATE["binary"]["pairs"] = {}
EVENTS = deque(maxlen=40)
LAST_EMIT = {}
TASKS = []
GOLD_LIVE = {"price": None, "recv": 0.0}
GOLD_LIVE_STATE = {"status": "idle"}
GOLD_FEEDS, BTC_FEEDS, BIN_FEEDS, BIN_HTF = {}, {}, {}, {}


def _m():
    from app import main as m
    return m


def _sg():
    from app import signals as sg
    return sg


def _event(section, text):
    EVENTS.appendleft({"t": int(time.time()), "section": section, "text": str(text)[:240]})


# ---------------------------------------------------------------- candles
class Feed:
    """One symbol + timeframe: closed candles from the REST history and the forming candle updated every second."""
    KEEP = 700

    def __init__(self, tf):
        self.tf = int(tf)
        self.closed, self.forming = [], None
        self.loaded_at = self.tried_at = self.rolled_at = 0.0
        self.real_last = 0          # time of the newest closed candle that really came from the history
        self.error = None

    @property
    def size(self):
        return self.tf * 60

    def load(self, candles, now):
        size = self.size
        ordered = sorted({c["time"]: c for c in candles}.values(), key=lambda c: c["time"])
        self.closed = [c for c in ordered if c["time"] + size <= now][-self.KEEP:]
        live = [c for c in ordered if c["time"] + size > now]
        self.forming = dict(live[-1]) if live else None
        self.real_last = self.closed[-1]["time"] if self.closed else 0
        self.loaded_at, self.error = now, None

    def need_reload(self, now, refresh=REFRESH):
        if now - self.tried_at < 5:
            return False
        if not self.closed:
            return True
        if self.rolled_at > self.loaded_at and now - self.rolled_at >= 6:   # a candle just closed: take the official one
            return True
        return now - self.loaded_at >= refresh

    async def reload(self, fetch, now):
        self.tried_at = now
        try:
            self.load(await fetch(), now)
        except Exception as error:
            self.error = str(getattr(error, "detail", error))[:100] or type(error).__name__

    def tick(self, price, now):
        """Apply the live price; returns closed candles + the forming candle (a fresh list)."""
        size = self.size
        bucket = int(now) - int(now) % size
        f = self.forming
        if f is not None and f["time"] < bucket:      # the candle ended between two reloads
            self.closed = (self.closed + [f])[-self.KEEP:]
            self.rolled_at = now
            f = None
        if f is None:
            base = self.closed[-1]["close"] if self.closed else price
            f = {"time": bucket, "open": base, "high": max(base, price), "low": min(base, price), "close": price}
        else:
            f["high"], f["low"], f["close"] = max(f["high"], price), min(f["low"], price), price
        self.forming = f
        return self.closed + [dict(f)]


class Streaks:
    """For every (strategy, direction, timeframe): did it match in each of the last CONFIRM_N evaluations?"""

    def __init__(self):
        self.hist = {}

    def update(self, keys):
        for key in keys:
            self.hist.setdefault(key, deque(maxlen=CONFIRM_N))
        for key, window in list(self.hist.items()):
            window.append(key in keys)
            if not any(window):
                del self.hist[key]

    def held(self, key):
        window = self.hist.get(key)
        return sum(window) if window else 0

    def confirmed(self, key):
        window = self.hist.get(key)
        return bool(window) and len(window) == CONFIRM_N and sum(window) >= CONFIRM_MIN and window[-1]


STREAKS = {"gold": Streaks(), "btc": Streaks()}
BIN_STREAKS = {}


def _price(store, now):
    price = store.get("price")
    if price is None:
        return None, None
    return price, round(now - store.get("recv", 0), 1)


def _idle(section, status, streaks=None):
    STATE[section].update(status=status, matches=[])
    if streaks is not None:
        streaks.update(set())


def _r(value):
    return round(float(value), 5) if value is not None else None


def _match_rows(by_key, streaks):
    rows = []
    for (strategy, direction, label), e in by_key.items():
        item = e.get("item") or {}
        rows.append({"strategy": strategy, "direction": direction, "tf": label, "entry": _r(item.get("entry")),
                     "stop_loss": _r(item.get("stop_loss")), "take_profit": _r(item.get("take_profit")),
                     "vetted": bool(e.get("vetted")), "acc": e.get("acc"),
                     "held": streaks.held((strategy, direction, label)), "need": CONFIRM_MIN,
                     "confirmed": bool(streaks.confirmed((strategy, direction, label)))})
    rows.sort(key=lambda r: (r["held"], r["vetted"]), reverse=True)
    return rows[:40]


# ---------------------------------------------------------------- shared evaluation (gold and BTC)
def _eval_trading(kind, m, sg, jobs):
    """Runs in a worker thread: same strategies and the same gate as the normal scan, on the forming candle."""
    from app import btc, filters

    out = {}
    for job in jobs:
        window, htf, bt = job["window"], job["htf"], job["bt"]
        atr = m.calculate_atr(window)
        if not atr:
            continue
        try:
            flag_set = filters.flags(m, window, htf, atr, window[-1]["time"])
        except Exception:
            flag_set = None
        level_ctx = {"base": window, "atr": atr, "now": window[-1]["time"], "tf": job["tf"]}
        for raw in btc.candidates(m, sg, window, htf, atr):
            item = sg.gate_item(raw, bt["approved"], flag_set, level_ctx, None)
            vetted = item is not None
            item = item or raw
            risk = abs(item["entry"] - item["stop_loss"])
            rr = abs(item["take_profit"] - item["entry"]) / risk if risk else 2.0
            acc, trades = sg.backtest_accuracy(bt, item["strategy"], rr)
            if kind == "gold":
                if not vetted and sg.STRICT_GATE:
                    continue
            elif not vetted and (acc is None or acc <= btc.BT_MIN):
                continue
            key = (item["strategy"], item["direction"], job["label"])
            out.setdefault(key, {"key": key, "item": item, "vetted": vetted, "acc": acc, "trades": trades, "bt": bt,
                                 "flag_set": flag_set, "tf": job["tf"], "label": job["label"], "rr": rr,
                                 "atr": atr})
    return list(out.values())


async def _process(section, entries, streaks, emit, limit):
    by_key = {}
    for e in entries:
        by_key.setdefault(e["key"], e)
    streaks.update(set(by_key))
    STATE[section]["matches"] = _match_rows(by_key, streaks)
    ready = [e for key, e in by_key.items() if streaks.confirmed(key)]
    ready.sort(key=lambda e: (e["vetted"], e["acc"] or 0), reverse=True)
    sent = 0
    for e in ready:
        if sent >= limit:
            break
        ck = (section, *e["key"])
        if time.time() - LAST_EMIT.get(ck, 0) < COOLDOWN:
            continue
        ok = False
        try:
            ok = await emit(e)
        except Exception:
            logger.exception("Watch emit failed (%s)", section)
        # blocked setups are retried after one minute, sent ones after the full cooldown
        LAST_EMIT[ck] = time.time() - (0 if ok else max(0, COOLDOWN - 60))
        if ok:
            sent += 1


# ---------------------------------------------------------------- gold
async def _stream(symbol, store, state):
    """Own Pyth websocket for one symbol (gold has no shared live price outside the browser websocket)."""
    import websockets

    api_key = os.getenv("PYTH_API_KEY", "").strip()
    if not api_key:
        state.update(status="no_key")
        return
    m = _m()
    index = 0
    while True:
        try:
            response = await m.pyth_get("/symbols", params={"query": symbol}, timeout=20)
            items = response.json() if response.status_code == 200 else []
            items = [i for i in items if isinstance(i, dict) and i.get("symbol") == symbol]
            item = next((i for i in items if i.get("state") == "stable"), items[0] if items else None)
            if not item or item.get("pyth_lazer_id") is None:
                state.update(status="no_feed")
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
                state.update(status="connected")
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=60)     # silent for 60s -> reconnect
                    try:
                        message = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if message.get("type") != "streamUpdated":
                        continue
                    for feed in (message.get("parsed") or {}).get("priceFeeds") or []:
                        try:
                            if int(feed.get("priceFeedId", -1)) == feed_id and feed.get("price") is not None:
                                store.update(price=float(feed["price"]) * (10 ** int(feed["exponent"])), recv=time.time())
                                state["status"] = "streaming"
                        except (TypeError, ValueError, KeyError):
                            continue
        except asyncio.CancelledError:
            raise
        except Exception as error:
            state.update(status="reconnecting", error=type(error).__name__)
            index += 1
            await asyncio.sleep(3)


async def _emit_gold(m, sg, e, h1, h1_atr):
    from app import analyst

    item, bt, now = e["item"], e["bt"], int(time.time())
    est = sg.estimate(item, bt, e["flag_set"], e["vetted"]) or sg.UNKNOWN_EST
    row = {
        "created_at": now, "strategy": item["strategy"], "symbol": m.GOLD_SYMBOL, "timeframe": e["label"],
        "direction": item["direction"], "entry": item["entry"], "stop_loss": item["stop_loss"],
        "take_profit": item["take_profit"], "confidence": item.get("confidence") or 0,
        "reason": (str(item.get("reason", "")) + " | ⏱ প্রতি-সেকেন্ড ম্যাচ কনফার্মড")[:400],
        "accuracy": est["accuracy"], "win_sample": est["win_sample"], "quality": est["quality"],
        "accuracy_note": est["accuracy_note"], "bt_accuracy": e["acc"],
    }
    try:
        context = await analyst.build_context(m, h1, h1_atr, now, force=False, technical=None)
    except Exception:
        context = None
    outcome = await sg.publish(row, context, {})
    _event("gold", f"{item['strategy']} {item['direction']} {e['label']} @ {_r(item['entry'])} → "
                   f"{outcome if outcome else 'ডুপ্লিকেট/লিমিট, পাঠানো হয়নি'}")
    return outcome == "MAIN"


async def gold_step():
    m, sg = _m(), _sg()
    st, now = STATE["gold"], time.time()
    price, age = _price(GOLD_LIVE, now)
    st.update(price=_r(price), age=age)
    if price is None or age > MAX_PRICE_AGE:
        return _idle("gold", "no_live_price", STREAKS["gold"])
    tfs = list(sg.LIVE_TFS)
    need = list(dict.fromkeys([*tfs, "60", *(["240"] if "60" in tfs else [])]))
    for tf in need:
        feed = GOLD_FEEDS.setdefault(tf, Feed(tf))
        if feed.need_reload(now):
            bars = sg.STRAT_WINDOW.get(tf, 160) if tf in tfs else 160
            await feed.reload(lambda tf=tf, bars=bars: m.fetch_analysis_history(m.GOLD_SYMBOL, tf, bars=bars), now)
    h1_feed = GOLD_FEEDS["60"]
    if not h1_feed.closed or now - h1_feed.real_last > sg.MARKET_STALE_SECONDS:
        return _idle("gold", "market_closed", STREAKS["gold"])
    series = {tf: GOLD_FEEDS[tf].tick(price, now) for tf in need if GOLD_FEEDS[tf].closed}
    jobs = []
    for tf in tfs:
        htf_tf = "60" if tf in ("5", "15") else "240"
        if tf not in series or htf_tf not in series:
            continue
        jobs.append({"tf": tf, "label": sg.TF_LABEL.get(tf, tf), "htf": series[htf_tf], "bt": await sg.load_bt(tf),
                     "window": series[tf][-sg.STRAT_WINDOW.get(tf, 160):]})
    t0 = time.time()
    entries = await asyncio.to_thread(_eval_trading, "gold", m, sg, jobs) if jobs else []
    h1 = series.get("60") or []
    h1_atr = m.calculate_atr(h1) if h1 else None
    st.update(status="watching", last_eval=int(now), eval_ms=int((time.time() - t0) * 1000), error=None)

    async def emit(e):
        return await _emit_gold(m, sg, e, h1, h1_atr)

    await _process("gold", entries, STREAKS["gold"], emit, limit=2)


# ---------------------------------------------------------------- BTC
async def _emit_btc(m, sg, e):
    from app import btc

    item, bt, label, acc, now = e["item"], e["bt"], e["label"], e["acc"], int(time.time())
    rec = sg.lab_record(await asyncio.to_thread(btc.lab_rows, item["strategy"], label))
    if rec["n"] >= sg.LAB_MIN_TRADES and sg.lab_problems(acc, rec):
        _event("btc", f"{item['strategy']} {label}: লাইভ ল্যাব রেকর্ড ভালো নয়, ব্লক")
        return False
    last_at = await asyncio.to_thread(btc.last_signal_time)
    if btc.MIN_GAP and last_at and now - last_at < btc.MIN_GAP:
        return False
    if await asyncio.to_thread(btc.open_exists, item["strategy"], item["direction"], label, now - btc.EXPIRE_SECONDS):
        return False
    row = {
        "created_at": now, "strategy": item["strategy"], "timeframe": label, "direction": item["direction"],
        "entry": item["entry"], "stop_loss": item["stop_loss"], "take_profit": item["take_profit"],
        "rr": round(e["rr"], 2), "confidence": int(item.get("confidence") or 0),
        "reason": (str(item.get("reason", "")) + " | ⏱ প্রতি-সেকেন্ড ম্যাচ কনফার্মড")[:400],
        "bt_win": acc, "bt_trades": e["trades"], "vetted": e["vetted"], "note": "",
    }
    if not await asyncio.to_thread(btc.insert_signal, row):
        return False
    _event("btc", f"{item['strategy']} {item['direction']} {label} @ {_r(item['entry'])} → সিগন্যাল তৈরি")
    if btc.TG_NEW and await btc.tg(btc.format_new(row), "new"):
        await asyncio.to_thread(
            btc.db_exec, "UPDATE btc_signals SET telegram_sent = TRUE WHERE created_at = :t AND strategy = :s AND timeframe = :tf",
            {"t": now, "s": row["strategy"], "tf": label})
    return True


async def btc_step():
    from app import btc

    m, sg = _m(), _sg()
    st, now = STATE["btc"], time.time()
    price, age = _price(btc.LIVE, now)
    st.update(price=_r(price), age=age)
    if price is None or age > MAX_PRICE_AGE:
        return _idle("btc", "no_live_price", STREAKS["btc"])
    need = list(dict.fromkeys([*btc.TFS, "60", *(["240"] if "60" in btc.TFS else [])]))
    for tf in need:
        feed = BTC_FEEDS.setdefault(tf, Feed(tf))
        if feed.need_reload(now):
            bars = sg.STRAT_WINDOW.get(tf, 160) if tf in btc.TFS else 160
            await feed.reload(lambda tf=tf, bars=bars: m.fetch_analysis_history(btc.SYMBOL, tf, bars=bars), now)
    base_feed = BTC_FEEDS[btc.TFS[0]]
    if not base_feed.closed or now - base_feed.real_last > btc.STALE_SECONDS:
        return _idle("btc", "stale_data", STREAKS["btc"])
    series = {tf: BTC_FEEDS[tf].tick(price, now) for tf in need if BTC_FEEDS[tf].closed}
    jobs = []
    for tf in btc.TFS:
        bt = btc.BT.get(tf)
        htf_tf = "60" if tf in ("5", "15") else "240"
        if not bt or not bt.get("strategies") or tf not in series or htf_tf not in series:
            continue
        jobs.append({"tf": tf, "label": btc.TF_LABEL[tf], "htf": series[htf_tf], "bt": bt,
                     "window": series[tf][-sg.STRAT_WINDOW.get(tf, 160):]})
    t0 = time.time()
    entries = await asyncio.to_thread(_eval_trading, "btc", m, sg, jobs) if jobs else []
    st.update(status="watching" if jobs else "no_backtest", last_eval=int(now), eval_ms=int((time.time() - t0) * 1000), error=None)

    async def emit(e):
        return await _emit_btc(m, sg, e)

    await _process("btc", entries, STREAKS["btc"], emit, limit=btc.MAX_PER_SCAN)


# ---------------------------------------------------------------- binary (watch only, signal stays at candle close)
def _eval_binary(m, sg, series5, htf):
    from app import binary

    out = {}
    for k in binary.EXPIRIES:
        tf = k * 5
        series = binary.aggregate(series5, tf)
        if len(series) < binary.MIN_BARS:
            continue
        window = series[-binary.WINDOW:]
        atr = m.calculate_atr(window)
        if not atr:
            continue
        for strategy, direction in binary.gather(m, sg, window, htf[-160:] if htf else None, atr).items():
            key = (strategy, direction, f"M{tf}")
            out[key] = {"key": key, "item": {"entry": window[-1]["close"]}, "vetted": False, "acc": None, "tf": tf}
    return out


async def binary_step():
    from app import binary, backtest

    m, sg = _m(), _sg()
    st, now = STATE["binary"], time.time()
    pairs = st.setdefault("pairs", {})
    if not binary.session_allowed(int(now)):
        st.update(status="outside_session", matches=[])
        for ps in pairs.values():
            ps["matches"] = []
        return
    symbols = await binary.resolve_symbols(m)
    st.update(status="watching", last_eval=int(now), error=None)
    t0 = time.time()
    for pair in binary.PAIRS:
        ps = pairs.setdefault(pair, {"price": None, "age": None, "status": "idle", "matches": []})
        streaks = BIN_STREAKS.setdefault(pair, Streaks())
        live = binary.LIVE.get(pair) or {}
        price, age = _price(live, now)
        ps.update(price=_r(price), age=age)
        if pair not in symbols or not binary.feed_ok(pair) or price is None or age > MAX_PRICE_AGE:
            ps.update(status="no_live_price", matches=[])
            streaks.update(set())
            continue
        feed = BIN_FEEDS.setdefault(pair, Feed(5))
        if feed.need_reload(now, refresh=300):
            await feed.reload(lambda: binary.recent_m5(m, symbols[pair], int(now), bars=450), now)
        htf = BIN_HTF.setdefault(pair, {"c": [], "at": 0.0})
        if now - htf["at"] > 600:
            htf["at"] = now
            try:
                rows = await backtest.fetch_range(m, symbols[pair], "60", int(now) - 200 * 3600, int(now))
                htf["c"] = [c for c in rows if c["time"] + 3600 <= now]
            except Exception:
                pass
        if not feed.closed or now - feed.real_last > 1800:
            ps.update(status="stale_data", matches=[])
            streaks.update(set())
            continue
        series5 = feed.tick(price, now)
        found = await asyncio.to_thread(_eval_binary, m, sg, series5, htf["c"])
        streaks.update(set(found))
        rows = _match_rows(found, streaks)
        for r in rows:
            size = int(r["tf"][1:]) * 60
            r["closes_in"] = int(size - now % size)
        ps.update(status="watching", matches=rows)
    st.update(eval_ms=int((time.time() - t0) * 1000))


# ---------------------------------------------------------------- loop + API
async def _loop(name, step):
    await asyncio.sleep(25)      # let the other loops load their backtests first
    while True:
        t0 = time.time()
        try:
            await step()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.exception("Watch step failed (%s)", name)
            STATE[name]["error"] = f"{type(error).__name__}: {str(error)[:120]}"
        took = time.time() - t0
        wait = max(INTERVAL - took, min(5.0, took * 0.7))      # slow evaluations back off instead of piling up
        STATE[name]["cycle_s"] = round(took + wait, 2)
        await asyncio.sleep(wait)


async def start_background():
    if not ENABLED:
        for st in STATE.values():
            st["status"] = "off"
        return
    steps = {"gold": gold_step, "btc": btc_step, "binary": binary_step}
    if "gold" in SECTIONS:
        TASKS.append(asyncio.create_task(_stream(_m().GOLD_SYMBOL, GOLD_LIVE, GOLD_LIVE_STATE)))
    for name, step in steps.items():
        if name in SECTIONS:
            TASKS.append(asyncio.create_task(_loop(name, step)))
        else:
            STATE[name]["status"] = "off"


@router.get("/api/watch/status")
async def watch_status():
    return {"enabled": ENABLED, "now": int(time.time()), "confirm_window_s": CONFIRM_N, "confirm_min_s": CONFIRM_MIN,
            "cooldown_min": COOLDOWN // 60, "gold_stream": dict(GOLD_LIVE_STATE), "sections": STATE,
            "events": list(EVENTS)}


@router.get("/watch", include_in_schema=False)
def watch_page():
    return FileResponse(_m().FRONTEND_DIR / "watch.html", headers={"Cache-Control": "no-store"})
