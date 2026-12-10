"""Market data and Coinbase connection."""
import os
import time

import ccxt
import pandas as pd

from .config import Settings

TIMEFRAME_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
                "1h": 3_600_000, "2h": 7_200_000, "6h": 21_600_000, "1d": 86_400_000}


def make_exchange(cfg: Settings, with_keys: bool = False) -> ccxt.coinbase:
    opts = {"enableRateLimit": True}
    if with_keys:
        opts.update(apiKey=cfg.api_key, secret=cfg.api_secret)
    # Honour an outbound HTTPS proxy if the host requires one.
    if os.getenv("HTTPS_PROXY"):
        opts["httpsProxy"] = os.getenv("HTTPS_PROXY")
    return ccxt.coinbase(opts)


def to_frame(rows: list) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    return df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


def closed_only(df: pd.DataFrame, timeframe: str, now_ms: int | None = None) -> pd.DataFrame:
    """Drop the candle that is still forming. Signals use closed candles only,
    which is what stops repainting and repeated triggers within one candle."""
    now_ms = now_ms or int(time.time() * 1000)
    return df[df["ts"] + TIMEFRAME_MS[timeframe] <= now_ms].reset_index(drop=True)


def fetch_recent(ex: ccxt.coinbase, symbol: str, timeframe: str, bars: int = 300) -> pd.DataFrame:
    since = int(time.time() * 1000) - (bars + 2) * TIMEFRAME_MS[timeframe]
    rows = ex.fetch_ohlcv(symbol, timeframe, since=since, params={"paginate": True})
    return closed_only(to_frame(rows), timeframe)


def fetch_history(ex: ccxt.coinbase, symbol: str, timeframe: str, days: int) -> pd.DataFrame:
    since = int(time.time() * 1000) - days * 86_400_000
    rows = ex.fetch_ohlcv(symbol, timeframe, since=since,
                          params={"paginate": True, "paginationCalls": 1000})
    return closed_only(to_frame(rows), timeframe)
