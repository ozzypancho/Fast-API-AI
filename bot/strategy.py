"""Trading strategies.

A strategy takes a DataFrame of CLOSED candles (columns: ts, open, high, low,
close, volume) and adds boolean signal columns computed from candles only:

    long_cond, short_cond              entry signals (also adds/DCA when already in)
    mom_exit_long, mom_exit_short      momentum-fade exit conditions
    climax_exit_long, climax_exit_short  climax-reversal exit conditions

Position-dependent rules (average price, stop/TP, breakeven, trailing giveback,
add limits) live in bot/decide.py so the live engine and the backtester share
them. compute() must only use past data (rolling/ewm/shift): never look ahead.
"""
from dataclasses import dataclass

import numpy as np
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


def linreg(s: pd.Series, n: int) -> pd.Series:  # ta.linreg(source, n, 0)
    """Value of the least-squares line at the newest bar of each n-bar window."""
    y = s.to_numpy(dtype=float)
    out = np.full(len(y), np.nan)
    if len(y) >= n:
        win = np.lib.stride_tricks.sliding_window_view(y, n)
        x = np.arange(n, dtype=float)
        xm = x.mean()
        slope = ((win - win.mean(axis=1, keepdims=True)) @ (x - xm)) / ((x - xm) ** 2).sum()
        intercept = win.mean(axis=1) - slope * xm
        out[n - 1:] = intercept + slope * (n - 1)
    return pd.Series(out, index=s.index)


# --- Strategies -------------------------------------------------------------

@dataclass
class Risk:
    """Position rules applied by bot/decide.py (fractions, not percent)."""
    sl: float = 0.11          # stop loss from average price
    tp: float = 0.571         # take profit from average price
    be: float = 0.05          # move stop to average price at this profit
    be_sticky: bool = False   # Pine recomputes BE every bar; True keeps it once hit
    trail: float = 0.036      # exit when close gives back this much from best close (0 = off)
    max_entries: int = 6      # Pine `pyramiding`
    bars_exit_max: int = 0    # 0 = no time limit
    use_momentum_exit: bool = True


class Strategy:
    name = "base"
    warmup = 100  # candles needed before signals are valid
    risk = Risk()

    def compute(self, df: pd.DataFrame) -> pd.DataFrame:
        raise NotImplementedError

    def make_manager(self, state: dict | None = None):
        """Position rules for this strategy (see bot/decide.py)."""
        from .decide import PositionManager
        return PositionManager(self.risk, state)


class VolumeReaction(Strategy):
    """Port of "Crypto Volume Reaction Algo v6.2" (Pine v6).

    Entry: volume spike + strong candle in the trend direction (EMA) with a
    matching linear-regression slope. Adds on repeat signals (DCA), flips on an
    opposite signal. Exits: % stop/TP from average price, breakeven at +5%,
    trailing giveback from best close, momentum fade, and volume-climax reversal.
    """
    name = "vol_reaction"

    def __init__(self, vol_len=10, vol_mult=2.0, atr_len=14, move_mult=0.5, ema_len=50,
                 use_reg_filter=True, reg_len=30, risk: Risk | None = None):
        self.vol_len, self.vol_mult = vol_len, vol_mult
        self.atr_len, self.move_mult = atr_len, move_mult
        self.ema_len = ema_len
        self.use_reg_filter, self.reg_len = use_reg_filter, reg_len
        self.risk = risk or Risk()
        self.warmup = max(ema_len * 3, reg_len + 1, atr_len * 5, vol_len + 1)

    def compute(self, df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        o, c, v = out["open"], out["close"], out["volume"]

        vol_ma = sma(v, self.vol_len)
        vol_spike = v > vol_ma * self.vol_mult
        atr_val = atr(out, self.atr_len)
        ema_fast = ema(c, self.ema_len)
        reg = linreg(c, self.reg_len)
        reg_slope = reg - reg.shift(1)
        up_move = c - c.shift(1)
        down_move = c.shift(1) - c

        long_base = vol_spike & (c > o) & (up_move > atr_val * self.move_mult) & (c > ema_fast)
        short_base = vol_spike & (c < o) & (down_move > atr_val * self.move_mult) & (c < ema_fast)
        if self.use_reg_filter:
            long_cond = long_base & (reg_slope > 0)
            short_cond = short_base & (reg_slope < 0)
        else:
            long_cond, short_cond = long_base, short_base

        reg_down = (reg_slope < 0) if self.use_reg_filter else False
        reg_up = (reg_slope > 0) if self.use_reg_filter else False

        warm = out.index >= self.warmup
        out["long_cond"] = long_cond & warm
        out["short_cond"] = short_cond & warm
        out["mom_exit_long"] = (c < ema_fast) | reg_down
        out["mom_exit_short"] = (c > ema_fast) | reg_up
        out["climax_exit_long"] = vol_spike & (c < o)
        out["climax_exit_short"] = vol_spike & (c > o)
        out["ema"] = ema_fast
        out["vol_spike"] = vol_spike
        return out


def get_strategy(name: str) -> Strategy:
    from .config import settings
    from .swing import SwingParams, SwingRetest, SwingTakeProfit, take_profit_params
    from .flush import FlushFade
    if name == FlushFade.name:
        return FlushFade()
    if name == SwingTakeProfit.name:
        return SwingTakeProfit(take_profit_params(entry_mode=settings.entry_mode, sl=settings.tp_stop))
    if name == SwingRetest.name:
        return SwingRetest(SwingParams(entry_mode=settings.entry_mode, sl=settings.swing_stop, ladder=settings.ladder,
                                       ladder_levels=settings.ladder_levels, ladder_depth=settings.ladder_depth))
    STRATEGIES = {cls.name: cls for cls in (VolumeReaction,)}
    if name not in STRATEGIES:
        raise ValueError(f"Unknown strategy '{name}'. Available: swing_retest, swing_tp, flush_fade, {', '.join(STRATEGIES)}")
    return STRATEGIES[name]()
