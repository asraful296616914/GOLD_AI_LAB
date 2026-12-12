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

## AI desk (`app/desk.py`)
Every gold and BTC signal is reviewed by the AI before Telegram: YES / MEDIUM risk / NO. BUY and SELL signals of the same
scan are compared and at most one is sent. If the AI decides an open trade of the opposite side should be abandoned, a
close message is sent followed by the new signal. Binary signals are not part of this yet.

`SEND_ALL` (default 1): weak-record signals are reviewed too and sent with the AI verdict on YES / MEDIUM, or when there is no AI answer; a NO is never sent, one per
scan. `SEND_ALL=0` restores the strict rules above.
Every matched signal is reviewed by the AI. To be sent, in both modes: at least `MIN_AGREE` (default 2) strategies must agree within 15 minutes, one signal per 30 minutes,
and no signal opposite to the latest running trade unless the AI says to close it.

Optional env: `AI_REQUIRED` (default 1: no AI, no Telegram), `DESK_MIN_SWITCH_MINUTES` (default 5),
`DESK_MAX_CANDIDATES` (default 8).
