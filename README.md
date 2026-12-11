# GOLD_AI_LAB

## Signal engine
Runs inside the app (starts with `uvicorn app.main:app`). Needs `DATABASE_URL` and `PYTH_API_KEY`.

Loop: fetch candles (M5/M15/H1) -> store in Postgres (`eng_candles`) -> hourly research of ~90 strategy variants
(EMA+RSI, RSI reversion, Bollinger, MACD, Donchian), trained on 70% and tested on the unseen last 30% ->
only APPROVED strategies emit BUY/SELL signals with ATR SL/TP -> every signal is tracked to WIN/LOSS (live accuracy).

Page: `/engine`  API: `/api/engine/{status,overview,strategies,signals,candles}`
More history: `POST /api/engine/backfill?chunks=20` (send `X-Admin-Key` if `ENGINE_ADMIN_KEY` is set).
Signals only - no order execution. Run a single web worker.

Deploy: Railway start command comes from `Procfile`.
