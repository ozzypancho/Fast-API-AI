"""Flush Fade: short trades that fade liquidation flushes on 1h candles.

A flush is a candle where RSI(14) is stretched (below RSI_LO / above RSI_HI) on a
volume spike (>= VOL_MULT x the average of the previous VOL_LEN candles). These are
usually forced liquidations; price tends to snap back for a few hours afterwards.

  Long:  RSI < 20 on >= 3x volume  -> buy the next open
  Short: RSI > 80 on >= 3x volume  -> sell the next open
  Exit:  after HOLD candles, or at the stop (STOP_ATR x ATR from entry),
         or at the take-profit (TP_ATR x ATR) if set.

One position at a time, no adds. Decisions on closed candles only, like the other bots.
"""
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .strategy import Strategy, atr, ema
from .swing import rsi


@dataclass
class FlushParams:
    rsi_len: int = 14
    rsi_lo: float = 20.0
    rsi_hi: float = 80.0
    vol_len: int = 24
    vol_mult: float = 3.0
    atr_len: int = 14
    hold: int = 2            # candles to hold before exiting at market
    stop_atr: float = 2.0    # stop distance in ATRs from the entry
    tp_atr: float = 0.0      # take-profit in ATRs (0 = off, exit on time)
    min_stop: float = 0.005  # never closer than 0.5%
    max_stop: float = 0.08   # never further than 8%
    trend_len: int = 0       # only trade with an EMA trend of this length (0 = off)
    max_entries: int = 1


class FlushFade(Strategy):
    name = "flush_fade"

    def __init__(self, params: FlushParams | None = None):
        self.p = params or FlushParams()
        self.warmup = max(self.p.vol_len, self.p.rsi_len, self.p.atr_len, self.p.trend_len, 100) + 10

    def compute(self, df: pd.DataFrame) -> pd.DataFrame:
        p, out = self.p, df.copy()
        c, v = out["close"], out["volume"]
        r = rsi(c, p.rsi_len)
        avg_vol = v.rolling(p.vol_len).mean().shift(1)
        spike = v >= p.vol_mult * avg_vol
        long_c = (r < p.rsi_lo) & spike
        short_c = (r > p.rsi_hi) & spike
        if p.trend_len:
            t = ema(c, p.trend_len)
            long_c &= c > t
            short_c &= c < t
        out["rsi"] = r
        out["atr"] = atr(out, p.atr_len)
        out["ema"] = ema(c, 100)
        out["vol_spike"] = spike.fillna(False)
        out["long_cond"] = long_c.fillna(False)
        out["short_cond"] = short_c.fillna(False)
        return out

    def make_manager(self, state: dict | None = None):
        return FlushManager(self.p, state)


class FlushManager:
    """Same interface as decide.PositionManager / swing.SwingManager."""

    FIELDS = ("dir", "entries", "bars", "sl", "tp", "first_qty")

    def __init__(self, p: FlushParams, state: dict | None = None):
        self.p = p
        s = state or {}
        self.dir = s.get("dir", 0)
        self.entries = s.get("entries", 0)
        self.bars = s.get("bars", 0)
        self.sl = s.get("sl", 0.02)       # stop distance as a fraction of the entry price
        self.tp = s.get("tp")             # take-profit distance as a fraction (None = off)
        self.first_qty = s.get("first_qty")

    @property
    def initial_sl(self) -> float:
        return self.sl  # risk sizing: RISK_PCT is lost if this stop is hit

    def to_state(self) -> dict:
        return {k: getattr(self, k) for k in self.FIELDS}

    def _reset(self, d: int = 0) -> None:
        self.dir, self.entries, self.bars, self.first_qty = d, (1 if d else 0), 0, None

    def _plan(self, bar: dict) -> None:
        p, close, a = self.p, bar["close"], bar.get("atr")
        a = a if a and np.isfinite(a) else close * 0.02
        self.sl = min(max(p.stop_atr * a / close, p.min_stop), p.max_stop)
        self.tp = p.tp_atr * a / close if p.tp_atr else None

    def on_bar(self, bar: dict, contracts: float, allow_shorts: bool = True, avg: float | None = None) -> list[tuple]:
        d = (contracts > 0) - (contracts < 0)
        if d != self.dir:
            self._reset(d)  # stopped out / took profit / changed outside the bot
        long_c, short_c = bool(bar["long_cond"]), bool(bar["short_cond"]) and allow_shorts
        if d:
            self.bars += 1
            opposite = short_c if d > 0 else long_c
            if opposite:
                self._plan(bar)
                return [("close",), ("open", -d)]
            if self.bars >= self.p.hold:
                return [("close",)]
            return []
        if long_c or short_c:
            self._plan(bar)
            return [("open", 1 if long_c else -1)]
        return []

    def after_fill(self, action: tuple, fill: float | None = None, qty: float | None = None) -> None:
        if action[0] == "open":
            self._reset(action[1])
            self.first_qty = qty
        elif action[0] == "close":
            self._reset(0)

    def protection(self, contracts: float, avg: float, close: float) -> tuple[float | None, float | None]:
        if not contracts or not avg:
            return None, None
        d = 1 if contracts > 0 else -1
        stop = avg * (1 - d * self.sl)
        stop = min(stop, close * 0.999) if d > 0 else max(stop, close * 1.001)
        tp = avg * (1 + d * self.tp) if self.tp else None
        return stop, tp
