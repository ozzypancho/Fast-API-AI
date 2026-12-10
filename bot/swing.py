"""Swing Retest: few, long-lasting trades that scale in on confirmed retests.

Idea (long side; shorts are the mirror image):
  1. Trend regime: price above a slow EMA that is itself rising.
  2. Entry (ENTRY_MODE):
       "trend": RSI crosses above 50 on a green candle with above-average volume.
       "early": reversal right after RSI was stretched (< 35 in the last few days):
                a green candle with >= 2x average volume that closes above the prior
                candle's high. Doesn't wait for the trend, so it catches swings sooner
                (past 30%+ XRP swings mostly started with a 2x volume spike).
       "both":  either one.
  3. Retest add: after the trade runs up at least RUN% from the last entry, price
     pulls back at least PULLBACK% from the high but holds ABOVE the last entry
     (a higher low), then RSI turns back up with volume. Add to the position.
     Example: enter 0.70 -> runs to 0.80 -> retests 0.73 -> bounce: add.
              -> runs to 0.85 -> retests 0.80 -> bounce: add again.
  4. Protection: one stop for the whole position, the highest of
       - SL% below the average price (hard cap on the loss),
       - just under the latest retest low (raised after every retest),
       - an ATR trailing stop under the best close (lets big swings run),
       - once the position has been added to, or is BE_AT% in profit: at least the
         average price + GREEN%, so only the first entry can ever lose money.
     Each add is sized so the new average stays below the raised stop, which is
     what keeps the whole position in profit at its stop.
  Optional ladder (LADDER=on): the first entry becomes bids at 0, 1/3, 2/3 and 3/3 of
     LADDER_DEPTH past the signal price, sized 1-2-4-8. The first fills at market so
     there is always some exposure; deeper bids only fill on a flush, which lowers the
     average price. One stop SL% past the signal price covers them all, and the ladder
     is sized so a full fill that hits the stop loses RISK_PCT. Unfilled bids expire.
  Partial profit: when the coin trades TAKE_PROFIT% past the average price (measured
     on the coin, not the leveraged account), sell TAKE_FRAC of the position at the
     candle close and lock the stop in profit; the rest rides as a runner.
  5. Exit: stop hit, trend regime breaks (close through the slow EMA), or an
     opposite entry signal (flip).
"""
import math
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
    sl: float = 0.08            # max loss from average price (backtests: 7-8% beat 10% on XRP and BTC)
    run: float = 0.10           # move needed from the last entry before a retest counts
    pullback: float = 0.05      # pullback from the high that counts as a retest
    stop_buffer: float = 0.01   # stop sits this far under the retest low
    trail_atr: float = 6.0      # ATR trailing stop under the best close (0 = off)
    max_entries: int = 5        # first entry + up to 4 retest adds
    be_at: float = 0.15         # lock the stop into profit once this far in profit (0 = off)
    green: float = 0.005        # locked stop sits this far past the average price (covers fees)
    entry_mode: str = "early"   # "trend", "early" or "both"
    early_vol_mult: float = 2.0 # volume spike for an early reversal entry
    early_rsi: float = 35.0     # RSI must have been below this (above 100 - this for shorts)
    early_lookback: int = 12    # ... within this many candles (12 x 6h = 3 days)
    take_profit: float = 0.30   # take partial profit when the COIN is this far past the average price (0 = off)
    take_frac: float = 0.5      # ... selling this share of the position; the rest rides as a runner
    tp_ladder: tuple = ()       # take profit in steps: ((coin gain, share of what's left), ...); replaces take_profit
    climax_tp: bool = False     # trim on big candles that make a new high (new low for shorts)
    climax_atr: float = 2.0     # ... candle body at least this many ATRs in the trade's direction
    climax_frac: float = 0.25   # ... selling this share of the position each time
    climax_vol: bool = False    # ... and only on a volume spike
    refill: bool = True         # buy the trimmed contracts back on the next confirmed retest
    ladder: bool = False        # build the first entry as a 1-2-4-8 bid ladder
    ladder_levels: int = 4      # bids, sized 1, 2, 4, 8 ... (the first fills at market)
    ladder_depth: float = 0.06  # deepest bid this far past the signal price
    ladder_bars: int = 8        # unfilled bids are cancelled after this many candles (2 days)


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

        trend_long = (c > trend) & rising & r_up & (c > o) & (v > vol_avg * p.vol_mult)
        trend_short = (c < trend) & falling & r_dn & (c < o) & (v > vol_avg * p.vol_mult)
        spike = v > vol_avg.shift(1) * p.early_vol_mult
        early_long = (r.rolling(p.early_lookback).min() < p.early_rsi) & spike & (c > o) & (c > out["high"].shift(1))
        early_short = ((r.rolling(p.early_lookback).max() > 100 - p.early_rsi) & spike & (c < o)
                       & (c < out["low"].shift(1)))
        if p.entry_mode == "early":
            long_sig, short_sig = early_long, early_short
        elif p.entry_mode == "both":
            long_sig, short_sig = trend_long | early_long, trend_short | early_short
        else:
            long_sig, short_sig = trend_long, trend_short
        out["long_entry"] = warm & long_sig
        out["short_entry"] = warm & short_sig & ~long_sig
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


class SwingTakeProfit(SwingRetest):
    """Same entries as SwingRetest, but one entry and no adds: bank profit in steps instead.

    Built for isolated margin at ~5x: an 8% stop sits inside the ~10% liquidation distance.
    Sells 1/3 at +8% and half of the rest at +16% (coin move from entry); after the first
    sale the stop moves to break-even + fees, and the last third rides the ATR trail.
    Backtest (XRP 6h, 2019-2026, 5% risk): +214%, worst drawdown -19%.
    """
    name = "swing_tp"


def take_profit_params(**kw) -> SwingParams:
    base = dict(sl=0.08, max_entries=1, take_profit=0.0, tp_ladder=((0.08, 1 / 3), (0.16, 1 / 2)))
    return SwingParams(**(base | kw))


class SwingManager:
    """Position state for SwingRetest. Same interface as decide.PositionManager."""

    FIELDS = ("dir", "entries", "ref", "peak", "pb_low", "stop", "best", "first_qty", "locked", "trend_seen",
              "ladder_left", "tp_taken", "trimmed", "tp_step")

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
        self.first_qty = s.get("first_qty")  # size of the first entry (adds scale from it)
        self.locked = s.get("locked", False)  # stop is locked in profit
        self.trend_seen = s.get("trend_seen", False)  # price has been on the trend's side
        self.ladder_left = s.get("ladder_left", 0)    # candles until unfilled ladder bids expire
        self.tp_taken = s.get("tp_taken", False)      # partial profit already taken
        self.trimmed = s.get("trimmed", 0)            # contracts sold on climax candles, not yet bought back
        self.tp_step = s.get("tp_step", 1 if self.tp_taken else 0)  # profit-taking steps done
        self.atr = s.get("atr")

    @property
    def initial_sl(self) -> float:
        return self.p.sl

    def to_state(self) -> dict:
        return {k: getattr(self, k) for k in self.FIELDS} | {"atr": self.atr}

    def _reset(self, d: int = 0) -> None:
        self.dir, self.entries = d, (1 if d else 0)
        self.ref = self.peak = self.pb_low = self.stop = self.best = self.first_qty = None
        self.locked = self.trend_seen = self.tp_taken = False
        self.ladder_left = 0
        self.trimmed = self.tp_step = 0

    def _add_limit(self, contracts: float, avg: float | None, stop: float, close: float) -> float | None:
        """Largest add that keeps the new average price on the profit side of the stop.
        Position Q at average A, add q at price P: new average (QA + qP) / (Q + q)
        must stay at or below the target T (just under the stop), so q <= Q (T - A) / (P - T)."""
        if not avg or not contracts:
            return None
        q = abs(contracts)
        if contracts > 0:
            t, px = stop * (1 - self.p.green), close * 1.003  # allow for slippage to the next open
            return q * (t - avg) / (px - t) if (t > avg and px > t) else 0.0
        t, px = stop * (1 + self.p.green), close * 0.997
        return q * (avg - t) / (t - px) if (avg > t and t > px) else 0.0

    def on_bar(self, bar: dict, contracts: float, allow_shorts: bool = True, avg: float | None = None) -> list[tuple]:
        d = (contracts > 0) - (contracts < 0)
        pre = []
        if self.ladder_left:
            if d != self.dir:                       # stopped out while bids were resting
                pre, self.ladder_left = [("cancel_ladder",)], 0
            else:
                self.ladder_left -= 1
                if self.ladder_left == 0:           # bids expired: size adds from what filled
                    pre, self.first_qty = [("cancel_ladder",)], abs(contracts)
        actions = self._decide(bar, contracts, allow_shorts, avg)
        p = self.p
        levels = p.tp_ladder or (((p.take_profit, p.take_frac),) if p.take_profit else ())
        if (self.tp_step < len(levels) and d and d == self.dir and avg
                and not any(a[0] in ("close", "open") for a in actions)
                and (bar["close"] / avg - 1) * d >= levels[self.tp_step][0]):
            frac = levels[self.tp_step][1]
            self.tp_step += 1
            self.tp_taken, self.locked = True, True
            actions = [("reduce", frac)] + [a for a in actions if a[0] != "add"]
        elif p.climax_tp and d and d == self.dir and avg and self._climax(bar, d, avg) \
                and not any(a[0] in ("close", "open") for a in actions):
            # Big candle to a new high: bank part of it, buy it back on the next retest.
            self.locked = True
            self.trimmed += math.floor(abs(contracts) * p.climax_frac) or (1 if abs(contracts) >= 2 else 0)
            actions = [("reduce", p.climax_frac)] + [a for a in actions if a[0] != "add"]
        if p.climax_tp and p.refill and self.trimmed:
            actions = [a + (self.trimmed,) if a[0] == "add" else a for a in actions]
        if self.ladder_left and any(a[0] in ("close", "add") for a in actions):
            pre.append(("cancel_ladder",))
            self.ladder_left, self.first_qty = 0, abs(contracts)
        if self.p.ladder:
            actions = [self._ladder(a, bar["close"]) if a[0] == "open" else a for a in actions]
        return pre + actions

    def _climax(self, bar: dict, d: int, avg: float) -> bool:
        p = self.p
        body = (bar["close"] - bar["open"]) * d
        new_extreme = self.peak is not None and self.pb_low is None and (
            bar["high"] >= self.peak if d > 0 else bar["low"] <= self.peak)
        return (bool(self.atr) and body >= p.climax_atr * self.atr and new_extreme
                and (bar["close"] / avg - 1) * d > 0 and (not p.climax_vol or bool(bar.get("vol_spike"))))

    def _ladder(self, action: tuple, close: float) -> tuple:
        """("ladder", dir, [(price, weight), ...], stop) replacing a plain open."""
        p, d = self.p, action[1]
        n = max(p.ladder_levels, 1)
        levels = [(close * (1 - d * p.ladder_depth * i / max(n - 1, 1)), 2 ** i) for i in range(n)]
        return ("ladder", d, levels, close * (1 - d * p.sl))

    def _decide(self, bar: dict, contracts: float, allow_shorts: bool, avg: float | None) -> list[tuple]:
        p = self.p
        d = (contracts > 0) - (contracts < 0)
        if d != self.dir:
            self._reset(d)  # went flat (stopped out) or position changed outside the bot
        self.atr = bar["atr"]
        long_entry = bool(bar["long_entry"])
        short_entry = bool(bar["short_entry"]) and allow_shorts

        if d == 0:
            if long_entry:
                self._trend_at_entry = not bar["long_exit"]
                return [("open", 1)]
            if short_entry:
                self._trend_at_entry = not bar["short_exit"]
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
            if not bar["long_exit"]:
                self.trend_seen = True
            # An early entry starts below the trend: the trend exit applies once price got above it.
            if (bar["long_exit"] and self.trend_seen) or short_entry:
                return [("close",)] + ([("open", -1)] if short_entry else [])
            retest = (self.peak >= self.ref * (1 + p.run) and self.pb_low is not None
                      and self.pb_low <= self.peak * (1 - p.pullback) and self.pb_low > self.ref
                      and bar["long_add"])
            if retest:
                self.stop = max(self.stop or 0, self.pb_low * (1 - p.stop_buffer))
                self.ref, self.peak, self.pb_low = close, hi, None
                if self.entries < p.max_entries:
                    limit = self._add_limit(contracts, avg, self.stop, close)
                    if limit is None or limit > 0:
                        return [("add", 1, limit)]
        else:
            self.best = close if self.best is None else min(self.best, close)
            if self.peak is None or lo <= self.peak:
                self.peak, self.pb_low = lo, None
            else:
                self.pb_low = hi if self.pb_low is None else max(self.pb_low, hi)
            if not bar["short_exit"]:
                self.trend_seen = True
            if (bar["short_exit"] and self.trend_seen) or long_entry:
                return [("close",)] + ([("open", 1)] if long_entry else [])
            retest = (self.peak <= self.ref * (1 - p.run) and self.pb_low is not None
                      and self.pb_low >= self.peak * (1 + p.pullback) and self.pb_low < self.ref
                      and bar["short_add"])
            if retest:
                self.stop = min(self.stop or float("inf"), self.pb_low * (1 + p.stop_buffer))
                self.ref, self.peak, self.pb_low = close, lo, None
                if self.entries < p.max_entries:
                    limit = self._add_limit(contracts, avg, self.stop, close)
                    if limit is None or limit > 0:
                        return [("add", -1, limit)]
        return []

    def after_fill(self, action: tuple, fill: float | None = None, qty: float | None = None) -> None:
        if action[0] in ("open", "ladder"):
            self._reset(action[1])
            self.ref, self.first_qty = fill, qty
            self.trend_seen = getattr(self, "_trend_at_entry", True)
            if action[0] == "ladder":
                self.stop, self.ladder_left = action[3], self.p.ladder_bars
        elif action[0] == "add":
            if len(action) > 3 and qty:
                self.trimmed = max(0, self.trimmed - qty)
            self.entries += 1
            self.ref = fill
            self.locked = True
        elif action[0] == "close":
            self._reset(0)

    def protection(self, contracts: float, avg: float, close: float) -> tuple[float | None, None]:
        if not contracts or not avg:
            return None, None
        p = self.p
        long = contracts > 0
        if p.be_at and (close / avg - 1 if long else 1 - close / avg) >= p.be_at:
            self.locked = True
        if long:
            stops = [avg * (1 - p.sl)]
            if self.stop:
                stops.append(self.stop)
            if p.trail_atr and self.best and self.atr:
                stops.append(self.best - p.trail_atr * self.atr)
            if self.locked:
                stops.append(avg * (1 + p.green))
            return min(max(stops), close * 0.999), None
        stops = [avg * (1 + p.sl)]
        if self.stop:
            stops.append(self.stop)
        if p.trail_atr and self.best and self.atr:
            stops.append(self.best + p.trail_atr * self.atr)
        if self.locked:
            stops.append(avg * (1 - p.green))
        return max(min(stops), close * 1.001), None
