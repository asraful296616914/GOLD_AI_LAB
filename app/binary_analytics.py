"""Performance analytics for the binary page.

Pure functions (no DB, no network) so they can be unit-tested. Every number is computed from the
signals' real LIVE outcomes. PAYOUT is the broker's return on a winning trade (0.85 = 85%); a loss costs 1 unit.
"""
import math
from datetime import datetime, timezone, timedelta

BD_OFFSET = 6 * 3600
MIN_SAMPLE = 30  # below this a win rate is mostly noise


def wilson(wins, n, z=1.96):
    """95% Wilson confidence interval for a win rate, in percent."""
    if n <= 0:
        return None
    p = wins / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(max(0.0, centre - half) * 100, 1), round(min(1.0, centre + half) * 100, 1)]


def breakeven(payout):
    """Win rate (percent) needed to break even at this payout."""
    return round(100 / (1 + payout), 1) if payout > 0 else None


def _pnl(outcome, payout):
    return payout if outcome == "WIN" else (-1.0 if outcome == "LOSS" else 0.0)


def _bucket(rows, key, payout):
    out = {}
    for r in rows:
        k = key(r)
        s = out.setdefault(k, {"win": 0, "loss": 0, "draw": 0, "pnl": 0.0})
        o = r["outcome"]
        s["win"] += o == "WIN"
        s["loss"] += o == "LOSS"
        s["draw"] += o == "DRAW"
        s["pnl"] += _pnl(o, payout)
    res = []
    for k, s in out.items():
        d = s["win"] + s["loss"]
        res.append({"key": k, "win": s["win"], "loss": s["loss"], "draw": s["draw"], "decided": d,
                    "win_rate": round(s["win"] / d * 100, 1) if d else None,
                    "pnl": round(s["pnl"], 2), "small": d < MIN_SAMPLE})
    return res


def _streaks(outcomes):
    cur = best_w = best_l = run = 0
    last = None
    for o in outcomes:
        if o == last:
            run += 1
        else:
            run, last = 1, o
        if o == "WIN":
            best_w = max(best_w, run)
        else:
            best_l = max(best_l, run)
    cur_kind = last
    return {"current": run if last else 0, "current_kind": cur_kind, "best_win": best_w, "best_loss": best_l}


def compute(rows, payout=0.85, equity_points=300):
    """rows: dicts with entry_time, pair, strategy, direction, expiry_min, outcome, session."""
    done = sorted((r for r in rows if r.get("outcome") in ("WIN", "LOSS", "DRAW")), key=lambda r: r["entry_time"])
    decided = [r for r in done if r["outcome"] in ("WIN", "LOSS")]
    wins = sum(1 for r in decided if r["outcome"] == "WIN")
    losses = len(decided) - wins
    n = len(decided)
    gross_win, gross_loss = wins * payout, float(losses)
    pnl = gross_win - gross_loss

    equity, run, peak, max_dd, dd_now = [], 0.0, 0.0, 0.0, 0.0
    for r in done:
        run += _pnl(r["outcome"], payout)
        peak = max(peak, run)
        max_dd = max(max_dd, peak - run)
        dd_now = peak - run
        equity.append({"t": r["entry_time"], "v": round(run, 2)})
    if len(equity) > equity_points:  # keep the payload small, always keep the last point
        step = len(equity) / equity_points
        picked = [equity[int(i * step)] for i in range(equity_points)]
        if picked[-1] is not equity[-1]:
            picked.append(equity[-1])
        equity = picked

    be = breakeven(payout)
    wr = round(wins / n * 100, 1) if n else None
    return {
        "payout": payout,
        "decided": n, "win": wins, "loss": losses, "draw": sum(1 for r in done if r["outcome"] == "DRAW"),
        "win_rate": wr,
        "win_rate_ci": wilson(wins, n),
        "breakeven": be,
        "edge": round(wr - be, 1) if wr is not None and be is not None else None,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else (None if not gross_win else 999.0),
        "expectancy": round(pnl / n, 3) if n else None,
        "pnl": round(pnl, 2),
        "max_drawdown": round(max_dd, 2),
        "drawdown_now": round(dd_now, 2),
        "streak": _streaks([r["outcome"] for r in decided]),
        "last20": [r["outcome"] for r in decided[-20:]],
        "reliable": n >= MIN_SAMPLE,
        "min_sample": MIN_SAMPLE,
        "equity": equity,
        "by_hour": sorted(_bucket(decided, lambda r: datetime.fromtimestamp(r["entry_time"] + BD_OFFSET, timezone.utc).hour, payout), key=lambda x: x["key"]),
        "by_session": sorted(_bucket(decided, lambda r: r.get("session") or "-", payout), key=lambda x: -x["decided"]),
        "by_direction": _bucket(decided, lambda r: r["direction"], payout),
        "by_expiry": sorted(_bucket(decided, lambda r: r["expiry_min"], payout), key=lambda x: x["key"]),
        "by_pair": sorted(_bucket(decided, lambda r: r["pair"], payout), key=lambda x: -x["decided"]),
    }


def rank_score(rec):
    """Ranking score of a strategy's LIVE record {"trades", "win"(%)}: the lower bound of its 95% win-rate interval.

    A higher win rate and more finished trades both raise it, so 100% from 2 trades does not beat 70% from 100.
    A strategy without any finished trade scores -1 (lowest).
    """
    if not rec or not rec.get("trades"):
        return -1.0
    wins = round(rec["win"] * rec["trades"] / 100)
    ci = wilson(wins, rec["trades"])
    return ci[0] if ci else -1.0


def pick_best(candidates):
    """candidates: dicts with "rec" (live record or None). Returns the single best one, or None."""
    if not candidates:
        return None
    def key(c):
        rec = c.get("rec") or {}
        return (rank_score(c.get("rec")), rec.get("trades", 0), rec.get("win", 0))
    return max(candidates, key=key)
