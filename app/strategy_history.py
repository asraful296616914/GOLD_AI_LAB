"""Saves a snapshot of every strategy's results and accuracy to the database, so the history can be viewed later.

Sources: GOLD (ai_signals), BINARY (binary_signals), BTC (btc_signals).
A snapshot row is written only when a strategy's numbers changed since its last snapshot.
Env: STATS_SNAPSHOT_HOURS (default 6).
"""
import asyncio
import logging
import os
import time

from fastapi import APIRouter, Query, Request
from sqlalchemy import text

from app import gkeys
from app.database import engine

logger = logging.getLogger("gold-ai-lab.stats-history")
router = APIRouter()

INTERVAL = max(1, int(os.getenv("STATS_SNAPSHOT_HOURS", "6"))) * 3600
STATE = {"last_run": None, "last_error": None, "last_saved": 0}
LOCK = asyncio.Lock()

DDL = [
    "CREATE TABLE IF NOT EXISTS strategy_stats_history ("
    "id BIGSERIAL PRIMARY KEY, snapshot_at BIGINT NOT NULL, source TEXT NOT NULL, strategy TEXT NOT NULL, "
    "timeframe TEXT NOT NULL, wins INTEGER NOT NULL DEFAULT 0, losses INTEGER NOT NULL DEFAULT 0, "
    "open_count INTEGER NOT NULL DEFAULT 0, other_count INTEGER NOT NULL DEFAULT 0, "
    "decided INTEGER NOT NULL DEFAULT 0, accuracy DOUBLE PRECISION)",
    "CREATE INDEX IF NOT EXISTS strategy_stats_history_key ON strategy_stats_history (source, strategy, timeframe, snapshot_at)",
]


def _rows(sql, params=None):
    with engine.connect() as c:
        return [dict(r._mapping) for r in c.execute(text(sql), params or {})]


def _ensure():
    with engine.begin() as c:
        for q in DDL:
            c.execute(text(q))


def _collect():
    out = {}

    def add(source, strategy, tf, outcome, n):
        d = out.setdefault((source, str(strategy), str(tf)), {"wins": 0, "losses": 0, "open": 0, "other": 0})
        o = (outcome or "").upper()
        n = int(n)
        if o == "WIN":
            d["wins"] += n
        elif o == "LOSS":
            d["losses"] += n
        elif o == "OPEN":
            d["open"] += n
        else:
            d["other"] += n

    queries = (
        ("GOLD", "SELECT strategy, timeframe AS tf, status AS o, COUNT(*) AS n FROM ai_signals GROUP BY 1, 2, 3"),
        ("BINARY", "SELECT strategy, expiry_min || 'm' AS tf, outcome AS o, COUNT(*) AS n FROM binary_signals GROUP BY 1, 2, 3"),
        ("BTC", "SELECT strategy, timeframe AS tf, status AS o, COUNT(*) AS n FROM btc_signals GROUP BY 1, 2, 3"),
    )
    for source, sql in queries:
        try:
            for r in _rows(sql):
                add(source, r["strategy"], r["tf"], r["o"], r["n"])
        except Exception:
            logger.warning("stats snapshot: could not read %s", source)
    return out


def _snapshot():
    _ensure()
    now = int(time.time())
    current = _collect()
    last = {
        (r["source"], r["strategy"], r["timeframe"]): r
        for r in _rows(
            "SELECT DISTINCT ON (source, strategy, timeframe) source, strategy, timeframe, wins, losses, open_count, other_count "
            "FROM strategy_stats_history ORDER BY source, strategy, timeframe, snapshot_at DESC"
        )
    }
    batch = []
    for (source, strategy, tf), d in current.items():
        prev = last.get((source, strategy, tf))
        if prev and (prev["wins"], prev["losses"], prev["open_count"], prev["other_count"]) == (
                d["wins"], d["losses"], d["open"], d["other"]):
            continue
        decided = d["wins"] + d["losses"]
        batch.append({
            "t": now, "s": source, "st": strategy, "tf": tf, "w": d["wins"], "l": d["losses"], "o": d["open"],
            "x": d["other"], "d": decided, "a": round(d["wins"] / decided * 100, 1) if decided else None,
        })
    if batch:
        with engine.begin() as c:
            c.execute(text(
                "INSERT INTO strategy_stats_history (snapshot_at, source, strategy, timeframe, wins, losses, "
                "open_count, other_count, decided, accuracy) VALUES (:t, :s, :st, :tf, :w, :l, :o, :x, :d, :a)"
            ), batch)
    return len(batch)


async def run_snapshot():
    async with LOCK:
        try:
            saved = await asyncio.to_thread(_snapshot)
            STATE.update(last_run=int(time.time()), last_error=None, last_saved=saved)
            return saved
        except Exception as error:
            logger.exception("stats snapshot failed")
            STATE.update(last_run=int(time.time()), last_error=f"{type(error).__name__}: {error}"[:200])
            return 0


async def _loop():
    await asyncio.sleep(90)
    while True:
        await run_snapshot()
        await asyncio.sleep(INTERVAL)


async def start_background():
    try:
        await asyncio.to_thread(_ensure)
    except Exception:
        logger.exception("stats history table setup failed")
    asyncio.create_task(_loop())


@router.get("/api/stats/latest")
async def stats_latest(source: str = Query("", max_length=10)):
    sql = (
        "SELECT * FROM (SELECT DISTINCT ON (source, strategy, timeframe) source, strategy, timeframe, wins, losses, "
        "open_count, other_count, decided, accuracy, snapshot_at FROM strategy_stats_history "
        "ORDER BY source, strategy, timeframe, snapshot_at DESC) t "
        + ("WHERE source = :src " if source else "")
        + "ORDER BY source, accuracy DESC NULLS LAST, decided DESC"
    )
    rows = await asyncio.to_thread(_rows, sql, {"src": source.upper()} if source else {})
    return {"state": STATE, "strategies": rows}


@router.get("/api/stats/history")
async def stats_history(strategy: str = Query("", max_length=80), source: str = Query("", max_length=10),
                        limit: int = Query(200, ge=1, le=2000)):
    where, params = [], {"n": limit}
    if strategy:
        where.append("strategy = :strategy")
        params["strategy"] = strategy
    if source:
        where.append("source = :src")
        params["src"] = source.upper()
    sql = ("SELECT * FROM strategy_stats_history " + ("WHERE " + " AND ".join(where) + " " if where else "")
           + "ORDER BY snapshot_at DESC, id DESC LIMIT :n")
    return {"history": await asyncio.to_thread(_rows, sql, params)}


@router.post("/api/stats/snapshot")
async def stats_snapshot_now(request: Request):
    gkeys._check_admin(await gkeys._payload(request))
    saved = await run_snapshot()
    return {"saved_rows": saved, "state": STATE}
