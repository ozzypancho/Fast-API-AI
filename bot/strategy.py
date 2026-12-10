"""Trading strategies.

A strategy takes a DataFrame of CLOSED candles (columns: ts, open, high, low,
close, volume) and adds two columns:

    target: desired position after this candle closes: 1 long, -1 short, 0 flat
    stop:   protective stop price to use if a new position is opened on this candle

The same compute() is used by the live engine (it reads the last row) and the
backtester (it reads every row), so backtest and live trading make identical
decisions. Only use past data (rolling/ewm/shift): never look ahead.
"""
import pandas as pd


# --- Indicator helpers that match Pine Script's built-ins -------------------

def ema(s: pd.Series, n: int) -> pd.Series:  # ta.ema
    return s.ewm(span=n, adjust=False).mean()


def rma(s: pd.Series, n: int) -> pd.Series:  # ta.rma
    return s.ewm(alpha=1 / n, adjust=False).mean()


def sma(s: pd.Series, n: int) -> pd.Series:  # ta.sma
    return s.rolling(n).mean()


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:  # ta.atr
    prev_close = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    return rma(tr, n)


# --- Strategies -------------------------------------------------------------

class Strategy:
    name = "base"
    warmup = 100  # candles needed before signals are valid

    def compute(self, df: pd.DataFrame) -> pd.DataFrame:
        raise NotImplementedError


class EmaTrend(Strategy):
    """PLACEHOLDER until the Pine script is ported.

    Long when the fast EMA is above the slow EMA, short when below.
    Stop = entry close -/+ ATR * multiplier.
    """
    name = "ema_trend"

    def __init__(self, fast: int = 21, slow: int = 55, atr_len: int = 14, atr_mult: float = 2.0):
        self.fast, self.slow, self.atr_len, self.atr_mult = fast, slow, atr_len, atr_mult
        self.warmup = slow * 3

    def compute(self, df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        fast = ema(out["close"], self.fast)
        slow = ema(out["close"], self.slow)
        a = atr(out, self.atr_len)

        out["target"] = 0
        out.loc[fast > slow, "target"] = 1
        out.loc[fast < slow, "target"] = -1
        out["stop"] = out["close"] - out["target"] * a * self.atr_mult
        out.loc[out["target"] == 0, "stop"] = float("nan")
        out.loc[out.index < self.warmup, "target"] = 0
        return out


STRATEGIES = {cls.name: cls for cls in (EmaTrend,)}


def get_strategy(name: str) -> Strategy:
    if name not in STRATEGIES:
        raise ValueError(f"Unknown strategy '{name}'. Available: {', '.join(STRATEGIES)}")
    return STRATEGIES[name]()
