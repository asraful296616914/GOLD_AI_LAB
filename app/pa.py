"""Price Action Pro: sweep / BOS / order block / FVG confluence with SL and TP1-3."""
import time

from fastapi import APIRouter, HTTPException, Query

router = APIRouter()
CACHE = {}


def analyze(c, htf, htf_seconds=14400, swing=5, recent=10, min_score=3, sl_buf=0.3, max_risk=3.0):
    """c and htf are closed candles, oldest first. Max score 5 (the feed has no volume)."""
    ema, k, trend = None, 2 / 51, []
    for n, h in enumerate(htf):
        ema = h["close"] if ema is None else ema + k * (h["close"] - ema)
        if n >= 49:
            trend.append((h["time"] + htf_seconds, 1 if h["close"] > ema else -1))
    sw = {1: None, -1: None}        # last swing high (1) / low (-1)
    used = {1: True, -1: True}
    bos = {1: -999, -1: -999}
    swp = {1: -999, -1: -999}       # keyed by trade direction
    zones = {}                      # (direction, kind) -> (top, bottom)
    signals, pos, t_i, direction = [], None, 0, 0
    for i in range(14, len(c)):
        b, p = c[i], c[i - 1]
        o, hi, lo, cl = b["open"], b["high"], b["low"], b["close"]
        atr = sum(max(x["high"] - x["low"], abs(x["high"] - y["close"]), abs(x["low"] - y["close"]))
                  for y, x in zip(c[i - 14:i], c[i - 13:i + 1])) / 14
        while t_i < len(trend) and trend[t_i][0] <= b["time"]:
            direction = trend[t_i][1]
            t_i += 1
        mid = i - swing
        if mid >= swing:
            window = c[mid - swing:i + 1]
            if c[mid]["high"] >= max(x["high"] for x in window):
                sw[1], used[1] = c[mid]["high"], False
            if c[mid]["low"] <= min(x["low"] for x in window):
                sw[-1], used[-1] = c[mid]["low"], False
        if sw[-1] is not None and lo < sw[-1] < cl:
            swp[1] = i
        if sw[1] is not None and hi > sw[1] > cl:
            swp[-1] = i
        for key, (top, bot) in list(zones.items()):
            if (key[0] == 1 and cl < bot) or (key[0] == -1 and cl > top):
                del zones[key]
        retest = {1: 0, -1: 0}
        for (d, _), (top, bot) in zones.items():
            if (d == 1 and lo <= top and cl > bot) or (d == -1 and hi >= bot and cl < top):
                retest[d] += 1
        for d in (1, -1):
            if not used[d] and sw[d] is not None and (cl - sw[d]) * d > 0:
                used[d], bos[d] = True, i
                for x in reversed(c[max(0, i - 20):i]):
                    if (x["close"] - x["open"]) * d < 0:
                        zones[(d, "OB")] = (x["high"], x["low"])
                        break
        if lo - c[i - 2]["high"] > atr * 0.2:
            zones[(1, "FVG")] = (lo, c[i - 2]["high"])
        if c[i - 2]["low"] - hi > atr * 0.2:
            zones[(-1, "FVG")] = (c[i - 2]["low"], hi)

        exited = False
        if pos:
            d = pos["direction"]
            if (lo <= pos["stop"]) if d == 1 else (hi >= pos["stop"]):
                fill = min(o, pos["stop"]) if d == 1 else max(o, pos["stop"])
                pos["r"] += (3 - pos["hits"]) / 3 * (fill - pos["entry"]) * d / pos["risk"]
                exited = True
            else:
                while pos["hits"] < 3:
                    target = pos["tp"][pos["hits"]]
                    if not ((hi >= target) if d == 1 else (lo <= target)):
                        break
                    pos["hits"] += 1
                    pos["r"] += pos["hits"] / 3
                    pos["stop"] = pos["entry"]
                exited = pos["hits"] == 3
            if exited:
                pos["open"], pos = False, None
        if pos or exited:
            continue

        body = abs(cl - o)
        low_wick, up_wick = min(o, cl) - lo, hi - max(o, cl)
        trigger = {
            1: (cl > o and p["close"] < p["open"] and cl >= p["open"] and o <= p["close"])
               or (low_wick > body * 2 and low_wick > up_wick * 2),
            -1: (cl < o and p["close"] > p["open"] and cl <= p["open"] and o >= p["close"])
                or (up_wick > body * 2 and up_wick > low_wick * 2),
        }
        ok = []
        for d in (1, -1):
            score = (2 if i - swp[d] <= recent else 0) + (1 if i - bos[d] <= recent else 0) + retest[d]
            if trigger[d] and score >= min_score and direction == d:
                ok.append((d, score))
        if len(ok) != 1:
            continue
        d, score = ok[0]
        last5 = c[i - 4:i + 1]
        stop = min(x["low"] for x in last5) - atr * sl_buf if d == 1 else max(x["high"] for x in last5) + atr * sl_buf
        risk = (cl - stop) * d
        if not 0 < risk <= atr * max_risk:
            continue
        pos = {"time": b["time"], "direction": d, "score": score, "entry": cl, "initial_stop": stop,
               "stop": stop, "risk": risk, "tp": [cl + d * risk * n for n in (1, 2, 3)],
               "hits": 0, "r": 0.0, "open": True}
        signals.append(pos)

    closed = [s for s in signals if not s["open"]]
    total = sum(s["r"] for s in closed)
    stats = {"trades": len(closed), "total_r": round(total, 2),
             "win_rate": round(100 * sum(s["r"] > 0 for s in closed) / len(closed), 1) if closed else None}
    return {"signals": signals, "stats": stats}


@router.get("/api/pa/signals")
async def pa_signals(market: str = Query("gold", pattern="^(gold|btc)$"),
                     resolution: str = Query("15", pattern="^(1|5|15|30|60)$"),
                     symbol: str = Query(""),
                     live_time: int = Query(0), o: float = Query(0), h: float = Query(0),
                     l: float = Query(0), c: float = Query(0)):
    from app import main as m
    from app import btc

    if market == "btc":
        symbol = btc.SYMBOL
    elif "XAU" not in symbol.upper():
        raise HTTPException(status_code=400, detail="Gold symbol required")
    key, now = (symbol, resolution), int(time.time())
    step = int(resolution) * 60

    def closed(candles, seconds):
        return [x for x in candles if x["time"] + seconds <= now]

    # History is cached; the forming candle comes from the chart, so a check every second costs no feed calls.
    cached = CACHE.get(key)
    stale = not cached or now - cached[0] >= 30
    if cached and live_time - step > cached[1][-1]["time"] and now - cached[0] >= 5:
        stale = True
    if stale:
        candles = closed(await m.fetch_analysis_history(symbol, resolution, 1000), step)
        htf = closed(await m.fetch_analysis_history(symbol, "240", 600), 14400)
        if len(CACHE) > 50:
            CACHE.clear()
        cached = CACHE[key] = (now, candles, htf)
    _, candles, htf = cached

    live = (live_time > candles[-1]["time"] and live_time <= now < live_time + step
            and 0 < l <= min(o, c) and max(o, c) <= h)
    if live:
        candles = candles + [{"time": live_time, "open": o, "high": h, "low": l, "close": c}]
    data = analyze(candles, htf)
    for s in data["signals"]:
        s["live"] = live and s["time"] == live_time
    return data
