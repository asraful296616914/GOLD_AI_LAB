from sqlalchemy import text
from app.database import engine

DDL = [
"""CREATE TABLE IF NOT EXISTS public.eng_candles(
  symbol TEXT NOT NULL, resolution TEXT NOT NULL, ts BIGINT NOT NULL,
  open DOUBLE PRECISION NOT NULL, high DOUBLE PRECISION NOT NULL,
  low DOUBLE PRECISION NOT NULL, close DOUBLE PRECISION NOT NULL,
  PRIMARY KEY(symbol, resolution, ts))""",
"""CREATE TABLE IF NOT EXISTS public.eng_strategy_results(
  id BIGSERIAL PRIMARY KEY, symbol TEXT, resolution TEXT, strategy TEXT, params TEXT,
  train_score DOUBLE PRECISION, train_win_rate DOUBLE PRECISION, test_return DOUBLE PRECISION,
  test_win_rate DOUBLE PRECISION, test_pf DOUBLE PRECISION, test_dd DOUBLE PRECISION,
  test_trades INT, test_sharpe DOUBLE PRECISION, approved BOOLEAN, candles_used INT,
  created_at TIMESTAMPTZ DEFAULT now())""",
"""CREATE TABLE IF NOT EXISTS public.eng_signals(
  id BIGSERIAL PRIMARY KEY, symbol TEXT, resolution TEXT, strategy_name TEXT, direction TEXT,
  price DOUBLE PRECISION, sl DOUBLE PRECISION, tp DOUBLE PRECISION, candle_time BIGINT,
  status TEXT DEFAULT 'OPEN', exit_price DOUBLE PRECISION, closed_time BIGINT,
  result_r DOUBLE PRECISION, created_at TIMESTAMPTZ DEFAULT now(),
  UNIQUE(symbol, resolution, strategy_name, candle_time))""",
]

def init_schema():
    with engine.begin() as c:
        for q in DDL:
            c.execute(text(q))
