"""Multi-timeframe market reference. Display only: the bot never trades on it.

Backtests showed the strategy's signals don't work on 1h candles (too many false
starts), so shorter and longer timeframes are shown on the dashboard as context:
trend vs the 100-candle EMA, RSI, volume vs its 20-candle average, and price change.
"""
import time

from .data import TIMEFRAME_MS, fetch_recent
from .strategy import ema
from .swing import rsi

_cache: dict = {}   # (symbol, timeframe) -> {"t": fetched_at, "row": {...}}
MAX_AGE = 300       # seconds; the engine checks at most every 5 minutes


def _row(df, tf: str) -> dict:
    c, v = df["close"], df["volume"]
    e = ema(c, 100)
    slope_up = e.iloc[-1] > e.iloc[-11]
    above = c.iloc[-1] > e.iloc[-1]
    trend = ("Up" if above and slope_up else "Down" if not above and not slope_up
             else "Above EMA, EMA falling" if above else "Below EMA, EMA rising")
    day = max(1, 86_400_000 // TIMEFRAME_MS[tf])
    return {
        "timeframe": tf,
        "close": float(c.iloc[-1]),
        "change_pct": round(float(c.iloc[-1] / c.iloc[-2] - 1) * 100, 2),
        "change_24h_pct": round(float(c.iloc[-1] / c.iloc[-1 - day] - 1) * 100, 2) if len(c) > day else None,
        "trend": trend,
        "ema": float(e.iloc[-1]),
        "rsi": round(float(rsi(c, 14).fillna(100).iloc[-1]), 1),  # no down moves = 100
        "volume_x": round(float(v.iloc[-1] / v.iloc[-21:-1].mean()), 2) if v.iloc[-21:-1].mean() else None,
    }


def refresh(ex, symbol: str, timeframes: list[str]) -> None:
    """Fetch any timeframe older than MAX_AGE. Errors keep the last good row."""
    for tf in timeframes:
        key = (symbol, tf)
        if time.time() - _cache.get(key, {}).get("t", 0) < MAX_AGE:
            continue
        try:
            df = fetch_recent(ex, symbol, tf, bars=140)
            if len(df) > 110:
                _cache[key] = {"t": time.time(), "row": _row(df, tf)}
        except Exception:
            _cache.setdefault(key, {"t": 0, "row": None})["t"] = time.time()  # retry later


def rows(symbol: str, timeframes: list[str]) -> list[dict]:
    return [_cache[(symbol, tf)]["row"] for tf in timeframes if _cache.get((symbol, tf), {}).get("row")]
