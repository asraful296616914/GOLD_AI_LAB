"""Pure analysis code: indicators, strategy library, backtest, research, signals. No DB / network."""
import json, math
from itertools import product
import numpy as np
import pandas as pd

SL_ATR, TP_ATR = 1.5, 2.0

def ema(s, n): return s.ewm(span=n, adjust=False).mean()

def rsi(c, n=14):
    d = c.diff()
    g = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    l = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return (100 - 100 / (1 + g / l.replace(0, np.nan))).fillna(50)

def atr(df, n=14):
    pc = df.close.shift()
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()

def _hold(raw): return raw.ffill().fillna(0)
def _nan(df): return pd.Series(np.nan, index=df.index)

def s_ema_rsi(df, fast, slow, rb, rs):
    c = df.close; f, s, r = ema(c, fast), ema(c, slow), rsi(c)
    out = pd.Series(0.0, index=df.index); out[(f > s) & (r >= rb)] = 1; out[(f < s) & (r <= rs)] = -1
    return out

def s_rsi_rev(df, lo, hi):
    r = rsi(df.close); raw = _nan(df)
    raw[r < lo] = 1; raw[r > hi] = -1; raw[(r > 45) & (r < 55)] = 0
    return _hold(raw)

def s_boll(df, n, k):
    c = df.close; z = (c - c.rolling(n).mean()) / c.rolling(n).std(); raw = _nan(df)
    raw[z < -k] = 1; raw[z > k] = -1; raw[z.abs() < 0.2] = 0
    return _hold(raw)

def s_macd(df, f, s, g):
    m = ema(df.close, f) - ema(df.close, s)
    return np.sign(m - ema(m, g)).fillna(0)

def s_donchian(df, n):
    hi, lo = df.high.rolling(n).max().shift(1), df.low.rolling(n).min().shift(1); raw = _nan(df)
    raw[df.close > hi] = 1; raw[df.close < lo] = -1
    return _hold(raw)

STRATS = {
    "ema_rsi": (s_ema_rsi, [dict(fast=a, slow=b, rb=c, rs=d) for a, b, c, d in
                            product([8, 12, 20], [30, 50, 100], [50, 55, 60], [40, 45, 50]) if a < b and d < c]),
    "rsi_rev": (s_rsi_rev, [dict(lo=a, hi=b) for a, b in product([25, 30, 35], [65, 70, 75])]),
    "bollinger": (s_boll, [dict(n=a, k=b) for a, b in product([20, 30], [1.5, 2.0, 2.5])]),
    "macd": (s_macd, [dict(f=a, s=b, g=c) for a, b, c in [(8, 21, 5), (12, 26, 9), (5, 35, 5)]]),
    "donchian": (s_donchian, [dict(n=n) for n in (20, 40, 60)]),
}

def periods_per_year(res): return 525600 / int(res) * 5 / 7

def backtest(close, sig, ppy, fee=2.0):
    z = dict(n=0, wr=0.0, ret=0.0, dd=0.0, pf=0.0, sharpe=0.0)
    if len(close) < 20: return z
    pos = sig.shift(1).fillna(0)
    ret = pos * close.pct_change().fillna(0) - pos.diff().abs().fillna(pos.abs()) * fee / 1e4
    eq = (1 + ret).cumprod(); dd = float((eq / eq.cummax() - 1).min())
    act = pos != 0
    if act.any():
        g = (pos != pos.shift()).cumsum()
        tr = ret[act].groupby(g[act]).apply(lambda r: (1 + r).prod() - 1)
    else:
        tr = pd.Series(dtype=float)
    w, l = tr[tr > 0], tr[tr <= 0]; gl = abs(float(l.sum())); sd = float(ret.std())
    pf = float(w.sum()) / gl if gl else (9.99 if len(w) else 0.0)
    return dict(n=int(len(tr)), wr=round(len(w) / len(tr) * 100, 1) if len(tr) else 0.0,
                ret=round((float(eq.iloc[-1]) - 1) * 100, 3), dd=round(dd * 100, 3), pf=round(pf, 3),
                sharpe=round(float(ret.mean()) / sd * math.sqrt(ppy), 2) if sd else 0.0)

def research(df, res, fee=2.0):
    """Train on first 70%, test on last 30% (never used for ranking). `approved` gates signal output."""
    if len(df) < 300: return []
    ppy, cut, out = periods_per_year(res), int(len(df) * 0.7), []
    for name, (fn, grid) in STRATS.items():
        for p in grid:
            try: sig = fn(df, **p)
            except Exception: continue
            tr = backtest(df.close.iloc[:cut], sig.iloc[:cut], ppy, fee)
            te = backtest(df.close.iloc[cut:], sig.iloc[cut:], ppy, fee)
            score = -999.0 if tr["n"] < 8 else tr["ret"] - 1.5 * abs(tr["dd"]) + 2 * min(tr["pf"], 3)
            ok = te["n"] >= 5 and te["pf"] > 1.1 and te["ret"] > 0 and tr["pf"] > 1.0
            out.append(dict(strategy=name, params=p, train=tr, test=te, score=round(score, 3), approved=bool(ok)))
    return sorted(out, key=lambda z: z["score"], reverse=True)

def current_signal(df, strategy, params):
    """State at the last CLOSED candle (the final row is the still-forming one)."""
    if len(df) < 120: return None
    sig = STRATS[strategy][0](df, **params)
    return dict(pos=int(sig.iloc[-2]), changed=int(sig.iloc[-2]) != int(sig.iloc[-3]),
                candle_time=int(df.ts.iloc[-2]), price=float(df.close.iloc[-2]), atr=float(atr(df).iloc[-2]))

def levels(direction, price, a):
    s = 1 if direction == "BUY" else -1
    return price - s * SL_ATR * a, price + s * TP_ATR * a

def resolve(closed, direction, entry_ts, entry, sl, tp, max_bars=100):
    """Walk closed candles after entry. Same-bar SL+TP counts as SL (conservative). Returns None while still open."""
    after = closed[closed.ts > entry_ts].head(max_bars); risk = abs(entry - sl) or 1e-9; buy = direction == "BUY"
    for b in after.itertuples():
        if (b.low <= sl) if buy else (b.high >= sl): return "LOSS", sl, int(b.ts), -1.0
        if (b.high >= tp) if buy else (b.low <= tp): return "WIN", tp, int(b.ts), round(abs(tp - entry) / risk, 3)
    if len(after) >= max_bars:
        x = float(after.close.iloc[-1]); return "EXPIRED", x, int(after.ts.iloc[-1]), round((x - entry) * (1 if buy else -1) / risk, 3)
    return None
