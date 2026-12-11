"""Background signal engine: collect candles -> store in Postgres -> research strategies from DB -> emit & track signals.
SIGNALS ONLY. No order execution anywhere."""
import asyncio, json, logging, os, time
import pandas as pd
from sqlalchemy import text
from app.database import engine as db
from app import analysis
from app.pyth_client import fetch_candles
from app.schema import init_schema

log = logging.getLogger("gold-ai-lab.engine")
SYMBOL = os.getenv("ENGINE_SYMBOL", "Metal.XAU/USD")
RES = [r.strip() for r in os.getenv("ENGINE_RESOLUTIONS", "5,15,60").split(",") if r.strip()]
COLLECT = int(os.getenv("ENGINE_COLLECT_SECONDS", "60"))
RESEARCH = int(os.getenv("ENGINE_RESEARCH_SECONDS", "3600"))
FEE = float(os.getenv("ENGINE_FEE_BPS", "2"))

UPSERT = text("""INSERT INTO public.eng_candles(symbol,resolution,ts,open,high,low,close) VALUES(:s,:r,:t,:o,:h,:l,:c)
 ON CONFLICT(symbol,resolution,ts) DO UPDATE SET open=EXCLUDED.open,high=EXCLUDED.high,low=EXCLUDED.low,close=EXCLUDED.close""")

def store(res, candles):
    if not candles: return 0
    rows = [dict(s=SYMBOL, r=res, t=c["time"], o=c["open"], h=c["high"], l=c["low"], c=c["close"]) for c in candles]
    with db.begin() as cn: cn.execute(UPSERT, rows)
    return len(rows)

def load(res, limit=20000):
    with db.connect() as cn:
        rows = cn.execute(text("SELECT ts,open,high,low,close FROM public.eng_candles WHERE symbol=:s AND resolution=:r ORDER BY ts DESC LIMIT :n"),
                          dict(s=SYMBOL, r=res, n=limit)).all()
    return pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close"]).sort_values("ts").reset_index(drop=True)

def approved(res, n=5):
    with db.connect() as cn:
        return cn.execute(text("SELECT strategy,params,train_score,test_win_rate,test_pf,test_return FROM public.eng_strategy_results WHERE symbol=:s AND resolution=:r AND approved ORDER BY train_score DESC LIMIT :n"),
                          dict(s=SYMBOL, r=res, n=n)).mappings().all()

def research_all():
    total = 0
    for res in RES:
        df = load(res); results = analysis.research(df, res, FEE)
        if not results: continue
        top = results[:12] + [r for r in results[12:] if r["approved"]][:8]
        rows = [dict(s=SYMBOL, r=res, st=x["strategy"], p=json.dumps(x["params"]), sc=x["score"], twr=x["train"]["wr"],
                     tr=x["test"]["ret"], wr=x["test"]["wr"], pf=x["test"]["pf"], dd=x["test"]["dd"], n=x["test"]["n"],
                     sh=x["test"]["sharpe"], ok=x["approved"], cu=len(df)) for x in top]
        with db.begin() as cn:
            cn.execute(text("DELETE FROM public.eng_strategy_results WHERE symbol=:s AND resolution=:r"), dict(s=SYMBOL, r=res))
            cn.execute(text("""INSERT INTO public.eng_strategy_results(symbol,resolution,strategy,params,train_score,train_win_rate,test_return,test_win_rate,test_pf,test_dd,test_trades,test_sharpe,approved,candles_used)
              VALUES(:s,:r,:st,:p,:sc,:twr,:tr,:wr,:pf,:dd,:n,:sh,:ok,:cu)"""), rows)
        total += len(results)
        log.info("research %s: %d combos, %d approved, %d candles", res, len(results), sum(x["approved"] for x in results), len(df))
    return total

def signals_all():
    new = 0
    for res in RES:
        df = load(res, 3000)
        if len(df) < 150: continue
        for s in approved(res):
            p = json.loads(s["params"]); cs = analysis.current_signal(df, s["strategy"], p)
            if not (cs and cs["changed"] and cs["pos"] != 0): continue
            d = "BUY" if cs["pos"] > 0 else "SELL"; sl, tp = analysis.levels(d, cs["price"], cs["atr"])
            with db.begin() as cn:
                r = cn.execute(text("""INSERT INTO public.eng_signals(symbol,resolution,strategy_name,direction,price,sl,tp,candle_time)
                  VALUES(:s,:r,:n,:d,:p,:sl,:tp,:t) ON CONFLICT DO NOTHING"""),
                  dict(s=SYMBOL, r=res, n=s["strategy"] + json.dumps(p, separators=(",", ":")), d=d, p=cs["price"], sl=sl, tp=tp, t=cs["candle_time"]))
                new += r.rowcount
        closed = df.iloc[:-1]
        with db.connect() as cn:
            opens = cn.execute(text("SELECT id,direction,price,sl,tp,candle_time FROM public.eng_signals WHERE symbol=:s AND resolution=:r AND status='OPEN'"),
                               dict(s=SYMBOL, r=res)).mappings().all()
        for o in opens:
            out = analysis.resolve(closed, o["direction"], o["candle_time"], o["price"], o["sl"], o["tp"])
            if out:
                with db.begin() as cn:
                    cn.execute(text("UPDATE public.eng_signals SET status=:st,exit_price=:x,closed_time=:t,result_r=:r WHERE id=:i"),
                               dict(st=out[0], x=out[1], t=out[2], r=out[3], i=o["id"]))
    return new

def overview():
    out = {}
    for res in RES:
        df = load(res, 1500); strats = approved(res); votes = []
        for s in strats:
            cs = analysis.current_signal(df, s["strategy"], json.loads(s["params"])) if len(df) else None
            votes.append(dict(strategy=s["strategy"], params=s["params"], pos=cs["pos"] if cs else 0,
                              win_rate=s["test_win_rate"], pf=s["test_pf"]))
        lg, sh = sum(v["pos"] > 0 for v in votes), sum(v["pos"] < 0 for v in votes)
        out[res] = dict(candles=len(df), last_price=float(df.close.iloc[-1]) if len(df) else None,
                        last_ts=int(df.ts.iloc[-1]) if len(df) else None, approved=len(votes), long=lg, short=sh,
                        consensus="NO APPROVED STRATEGY" if not votes else "BUY" if lg > sh else "SELL" if sh > lg else "WAIT", votes=votes)
    return out

class Runner:
    def __init__(self):
        self.task = None
        self.state = dict(running=False, cycles=0, last_cycle=None, last_research=None, new_signals=0, error=None)

    def start(self):
        if os.getenv("ENGINE_ENABLED", "1") == "1" and not self.task:
            self.task = asyncio.create_task(self._loop())

    async def stop(self):
        if self.task: self.task.cancel()

    async def collect(self, bars=500):
        for res in RES:
            try: await asyncio.to_thread(store, res, await fetch_candles(SYMBOL, res, bars))
            except Exception as e: self.state["error"] = f"collect {res}: {e}"; log.warning("collect %s failed: %s", res, e)

    async def backfill(self, chunks):
        got = {}
        for res in RES:
            end, n = int(time.time()), 0
            for _ in range(chunks):
                c = await fetch_candles(SYMBOL, res, 500, end)
                if not c: break
                n += await asyncio.to_thread(store, res, c); end = min(x["time"] for x in c) - 1
            got[res] = n
        return got

    async def research_now(self):
        n = await asyncio.to_thread(research_all); self.state["last_research"] = int(time.time()); return n

    async def _loop(self):
        self.state["running"] = True; last = 0
        while True:
            try:
                await asyncio.to_thread(init_schema)
                await self.collect()
                if time.time() - last > RESEARCH: await self.research_now(); last = time.time()
                self.state["new_signals"] += await asyncio.to_thread(signals_all)
                self.state.update(cycles=self.state["cycles"] + 1, last_cycle=int(time.time()))
            except asyncio.CancelledError: raise
            except Exception as e: self.state["error"] = str(e); log.exception("engine cycle failed")
            await asyncio.sleep(COLLECT)

runner = Runner()
