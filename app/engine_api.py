import asyncio, os
from fastapi import APIRouter, Header, HTTPException, Query
from sqlalchemy import text
from app.database import engine as db
from app import engine as eng

router = APIRouter(prefix="/api/engine", tags=["engine"])

def _admin(key):
    need = os.getenv("ENGINE_ADMIN_KEY")
    if need and key != need: raise HTTPException(401, "Invalid X-Admin-Key")

def _q(sql, **p):
    with db.connect() as cn: return [dict(r) for r in cn.execute(text(sql), p).mappings().all()]

@router.get("/status")
async def status():
    c = await asyncio.to_thread(_q, "SELECT resolution,COUNT(*) AS candles,MIN(ts) AS first_ts,MAX(ts) AS last_ts FROM public.eng_candles GROUP BY resolution ORDER BY 1")
    return dict(engine=eng.runner.state, symbol=eng.SYMBOL, resolutions=eng.RES, candles=c, mode="SIGNALS ONLY")

@router.get("/overview")
async def overview(): return await asyncio.to_thread(eng.overview)

@router.get("/strategies")
async def strategies(resolution: str = Query(None)):
    return await asyncio.to_thread(_q, """SELECT resolution,strategy,params,train_score,test_return,test_win_rate,test_pf,test_dd,test_trades,test_sharpe,approved,candles_used,created_at
        FROM public.eng_strategy_results WHERE (:r IS NULL OR resolution=:r) ORDER BY approved DESC, train_score DESC""", r=resolution)

@router.get("/signals")
async def signals(limit: int = Query(50, ge=1, le=300)):
    rows = await asyncio.to_thread(_q, "SELECT * FROM public.eng_signals ORDER BY candle_time DESC, id DESC LIMIT :n", n=limit)
    st = await asyncio.to_thread(_q, """SELECT strategy_name,resolution,COUNT(*) FILTER (WHERE status='WIN') AS wins,COUNT(*) FILTER (WHERE status='LOSS') AS losses,
        COUNT(*) FILTER (WHERE status='OPEN') AS open,ROUND(AVG(result_r)::numeric,3) AS avg_r FROM public.eng_signals GROUP BY 1,2 ORDER BY 3 DESC""")
    for s in st:
        s["avg_r"] = float(s["avg_r"]) if s["avg_r"] is not None else None
        s["live_win_rate"] = round(s["wins"] / (s["wins"] + s["losses"]) * 100, 1) if s["wins"] + s["losses"] else None
    return dict(signals=rows, live_accuracy=st)

@router.get("/candles")
async def candles(resolution: str = Query("15"), limit: int = Query(300, ge=50, le=2000)):
    df = await asyncio.to_thread(eng.load, resolution, limit)
    return dict(resolution=resolution, bars=[dict(time=int(r.ts), open=r.open, high=r.high, low=r.low, close=r.close) for r in df.itertuples()])

@router.post("/research")
async def run_research(x_admin_key: str = Header(None)):
    _admin(x_admin_key); return dict(combinations_tested=await eng.runner.research_now())

@router.post("/backfill")
async def backfill(chunks: int = Query(5, ge=1, le=40), x_admin_key: str = Header(None)):
    _admin(x_admin_key); return dict(stored=await eng.runner.backfill(chunks))
