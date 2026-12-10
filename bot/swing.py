"""Swing Retest: few, long-lasting trades that scale in on confirmed retests.

Idea (long side; shorts are the mirror image):
  1. Trend regime: price above a slow EMA that is itself rising.
  2. Entry: RSI crosses above 50 on a green candle with above-average volume.
  3. Retest add: after the trade runs up at least RUN% from the last entry, price
     pulls back at least PULLBACK% from the high but holds ABOVE the last entry
     (a higher low), then RSI turns back up with volume. Add to the position.
     Example: enter 0.70 -> runs to 0.80 -> retests 0.73 -> bounce: add.
              -> runs to 0.85 -> retests 0.80 -> bounce: add again.
  4. Protection: one stop for the whole position, the highest of
       - SL% below the average price (hard cap on the loss),
       - just under the latest retest low (raised after every retest),
       - an ATR trailing stop under the best close (lets big swings run).
  5. Exit: stop hit, trend regime breaks (close through the slow EMA), or an
     opposite entry signal (flip).
"""
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .strategy import Strategy, atr, ema, rma, sma


def rsi(s: pd.Series, n: int = 14) -> pd.Series:  # ta.rsi
    d = s.diff()
    up, down = rma(d.clip(lower=0), n), rma((-d).clip(lower=0), n)
    return 100 - 100 / (1 + up / down.replace(0, np.nan))


@dataclass
class SwingParams:
    trend_len: int = 100        # slow EMA for the regime (100 x 6h = 25 days)
    slope_len: int = 10         # EMA must be higher than this many bars ago
    rsi_len: int = 14
    rsi_mid: float = 50.0
    vol_len: int = 20
    vol_mult: float = 1.5       # entry volume vs its average
    add_vol_mult: float = 1.0   # retest bounce volume vs its average
    atr_len: int = 14
    sl: float = 0.10            # max loss from average price
    run: float = 0.10           # move needed from the last entry before a retest counts
    pullback: float = 0.05      # pullback from the high that counts as a retest
    stop_buffer: float = 0.01   # stop sits this far under the retest low
    trail_atr: float = 6.0      # ATR trailing stop under the best close (0 = off)
    max_entries: int = 5        # first entry + up to 4 retest adds


class SwingRetest(Strategy):
    name = "swing_retest"

    def __init__(self, params: SwingParams | None = None):
        self.p = params or SwingParams()
        self.warmup = self.p.trend_len + self.p.slope_len + 10

    def compute(self, df: pd.DataFrame) -> pd.DataFrame:
        p, out = self.p, df.copy()
        o, c, v = out["open"], out["close"], out["volume"]
        trend = ema(c, p.trend_len)
        rising = trend > trend.shift(p.slope_len)
        falling = trend < trend.shift(p.slope_len)
        r = rsi(c, p.rsi_len)
        r_up = (r > p.rsi_mid) & (r.shift(1) <= p.rsi_mid)
        r_dn = (r < p.rsi_mid) & (r.shift(1) >= p.rsi_mid)
        vol_avg = sma(v, p.vol_len)
        warm = out.index >= self.warmup

        out["long_entry"] = warm & (c > trend) & rising & r_up & (c > o) & (v > vol_avg * p.vol_mult)
        out["short_entry"] = warm & (c < trend) & falling & r_dn & (c < o) & (v > vol_avg * p.vol_mult)
        out["long_add"] = r_up & (c > o) & (v > vol_avg * p.add_vol_mult)
        out["short_add"] = r_dn & (c < o) & (v > vol_avg * p.add_vol_mult)
        out["long_exit"] = c < trend
        out["short_exit"] = c > trend
        out["atr"] = atr(out, p.atr_len)
        out["trend"] = trend
        out["rsi"] = r
        # Dashboard fields shared with other strategies.
        out["ema"] = trend
        out["vol_spike"] = v > vol_avg * p.vol_mult
        out["long_cond"] = out["long_entry"]
        out["short_cond"] = out["short_entry"]
        return out

    def make_manager(self, state: dict | None = None):
        return SwingManager(self.p, state)


class SwingManager:
    """Position state for SwingRetest. Same interface as decide.PositionManager."""

    FIELDS = ("dir", "entries", "ref", "peak", "pb_low", "stop", "best")

    def __init__(self, p: SwingParams, state: dict | None = None):
        self.p = p
        s = state or {}
        self.dir = s.get("dir", 0)
        self.entries = s.get("entries", 0)
        self.ref = s.get("ref")        # price of the last entry/add (the "higher low" floor)
        self.peak = s.get("peak")      # best extreme since the last entry/retest
        self.pb_low = s.get("pb_low")  # deepest pullback since that peak
        self.stop = s.get("stop")      # structure stop (retest lows)
        self.best = s.get("best")      # best close in the trade (for the ATR trail)
        self.atr = s.get("atr")

    def to_state(self) -> dict:
        return {k: getattr(self, k) for k in self.FIELDS} | {"atr": self.atr}

    def _reset(self, d: int = 0) -> None:
        self.dir, self.entries = d, (1 if d else 0)
        self.ref = self.peak = self.pb_low = self.stop = self.best = None

    def on_bar(self, bar: dict, contracts: float, allow_shorts: bool = True) -> list[tuple]:
        p = self.p
        d = (contracts > 0) - (contracts < 0)
        if d != self.dir:
            self._reset(d)  # went flat (stopped out) or position changed outside the bot
        self.atr = bar["atr"]
        long_entry = bool(bar["long_entry"])
        short_entry = bool(bar["short_entry"]) and allow_shorts

        if d == 0:
            if long_entry:
                return [("open", 1)]
            if short_entry:
                return [("open", -1)]
            return []

        hi, lo, close = bar["high"], bar["low"], bar["close"]
        if self.ref is None:
            self.ref = close
        if d > 0:
            self.best = close if self.best is None else max(self.best, close)
            if self.peak is None or hi >= self.peak:
                self.peak, self.pb_low = hi, None
            else:
                self.pb_low = lo if self.pb_low is None else min(self.pb_low, lo)
            if bar["long_exit"] or short_entry:
                return [("close",)] + ([("open", -1)] if short_entry else [])
            retest = (self.peak >= self.ref * (1 + p.run) and self.pb_low is not None
                      and self.pb_low <= self.peak * (1 - p.pullback) and self.pb_low > self.ref
                      and bar["long_add"])
            if retest:
                self.stop = max(self.stop or 0, self.pb_low * (1 - p.stop_buffer))
                self.ref, self.peak, self.pb_low = close, hi, None
                if self.entries < p.max_entries:
                    return [("add", 1)]
        else:
            self.best = close if self.best is None else min(self.best, close)
            if self.peak is None or lo <= self.peak:
                self.peak, self.pb_low = lo, None
            else:
                self.pb_low = hi if self.pb_low is None else max(self.pb_low, hi)
            if bar["short_exit"] or long_entry:
                return [("close",)] + ([("open", 1)] if long_entry else [])
            retest = (self.peak <= self.ref * (1 - p.run) and self.pb_low is not None
                      and self.pb_low >= self.peak * (1 + p.pullback) and self.pb_low < self.ref
                      and bar["short_add"])
            if retest:
                self.stop = min(self.stop or float("inf"), self.pb_low * (1 + p.stop_buffer))
                self.ref, self.peak, self.pb_low = close, lo, None
                if self.entries < p.max_entries:
                    return [("add", -1)]
        return []

    def after_fill(self, action: tuple, fill: float | None = None) -> None:
        if action[0] == "open":
            self._reset(action[1])
            self.ref = fill
        elif action[0] == "add":
            self.entries += 1
            self.ref = fill
        elif action[0] == "close":
            self._reset(0)

    def protection(self, contracts: float, avg: float, close: float) -> tuple[float | None, None]:
        if not contracts or not avg:
            return None, None
        p = self.p
        if contracts > 0:
            stops = [avg * (1 - p.sl)]
            if self.stop:
                stops.append(self.stop)
            if p.trail_atr and self.best and self.atr:
                stops.append(self.best - p.trail_atr * self.atr)
            return min(max(stops), close * 0.999), None
        stops = [avg * (1 + p.sl)]
        if self.stop:
            stops.append(self.stop)
        if p.trail_atr and self.best and self.atr:
            stops.append(self.best + p.trail_atr * self.atr)
        return max(min(stops), close * 1.001), None
