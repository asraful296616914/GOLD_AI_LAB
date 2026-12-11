import os, time
import httpx

PYTH_API_URL = "https://pyth.dourolabs.app/v1"
PYTH_CHANNEL = "fixed_rate@200ms"

async def fetch_candles(symbol, resolution, bars=500, end_time=None):
    key = os.getenv("PYTH_API_KEY", "").strip()
    if not key:
        raise RuntimeError("PYTH_API_KEY is missing")
    end = int(end_time or time.time())
    params = {"symbol": symbol, "from": end - int(resolution) * bars * 60, "to": end, "resolution": resolution}
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as cl:
        r = await cl.get(f"{PYTH_API_URL}/{PYTH_CHANNEL}/history", params=params,
                         headers={"Authorization": f"Bearer {key}"})
    if r.status_code != 200:
        raise RuntimeError(f"Pyth HTTP {r.status_code}: {r.text[:200]}")
    d = r.json()
    if d.get("s") != "ok":
        raise RuntimeError(f"Pyth no data: {d.get('errmsg')}")
    t, o, h, l, c = (d.get(k) or [] for k in ("t", "o", "h", "l", "c"))
    return [dict(time=int(a), open=float(b), high=float(e), low=float(f), close=float(g))
            for a, b, e, f, g in zip(t, o, h, l, c)]
