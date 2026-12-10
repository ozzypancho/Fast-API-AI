"""Study of past big swings: what did volume and RSI look like when they started?

Finds every swing of at least SWING% (zigzag on closes), then compares the first
days of each swing with ordinary times. If a feature shows up far more often at
the start of big runs than at random, it is a useful entry filter.

Usage:  python -m bot.research --symbol XRP/USD --days 2600 --swing 30
"""
import argparse

import numpy as np
import pandas as pd

from .config import settings
from .data import fetch_history, make_exchange
from .strategy import ema, sma
from .swing import rsi


def zigzag(close: pd.Series, pct: float) -> list[dict]:
    """Swings where price moved at least pct from a pivot before reversing by pct."""
    swings, piv_i, piv_p, direction = [], 0, close.iloc[0], 0
    ext_i, ext_p = 0, close.iloc[0]
    for i, c in enumerate(close):
        if direction >= 0 and c > ext_p or direction <= 0 and c < ext_p:
            ext_i, ext_p = i, c
        if direction == 0:
            if c >= piv_p * (1 + pct):
                direction, ext_i, ext_p = 1, i, c
            elif c <= piv_p * (1 - pct):
                direction, ext_i, ext_p = -1, i, c
            continue
        reversed_ = c <= ext_p * (1 - pct) if direction > 0 else c >= ext_p * (1 + pct)
        if reversed_:
            swings.append({"dir": direction, "start": piv_i, "end": ext_i,
                           "move": ext_p / piv_p - 1})
            piv_i, piv_p, direction, ext_i, ext_p = ext_i, ext_p, -direction, i, c
    return swings


def features(df: pd.DataFrame) -> pd.DataFrame:
    c, v = df["close"], df["volume"]
    trend = ema(c, 100)
    out = pd.DataFrame(index=df.index)
    out["vol_ratio"] = v / sma(v, 20).shift(1)
    out["rsi"] = rsi(c, 14)
    out["above_trend"] = c > trend
    out["trend_rising"] = trend > trend.shift(10)
    return out


def study(df: pd.DataFrame, swing_pct: float, window: int) -> dict:
    f = features(df)
    swings = [s for s in zigzag(df["close"], swing_pct) if s["start"] > 120]

    def first_days(s):
        w = f.iloc[s["start"]: s["start"] + window]
        up = s["dir"] > 0
        return {
            "vol_spike_2x": (w["vol_ratio"] >= 2).any(),
            "vol_spike_3x": (w["vol_ratio"] >= 3).any(),
            "rsi_cross_50": ((w["rsi"] > 50) if up else (w["rsi"] < 50)).any(),
            "rsi_extreme_start": (f["rsi"].iloc[s["start"]] < 35) if up else (f["rsi"].iloc[s["start"]] > 65),
            "trend_aligned": ((w["above_trend"] & w["trend_rising"]) if up
                              else (~w["above_trend"] & ~w["trend_rising"])).any(),
        }

    rows = [first_days(s) | {"dir": s["dir"], "move": s["move"],
                             "bars": s["end"] - s["start"]} for s in swings]
    # Baseline: the same windows started at random bars.
    rng = np.random.default_rng(0)
    base = []
    for i in rng.integers(120, len(df) - window, 400):
        w = f.iloc[i: i + window]
        base.append({"vol_spike_2x": (w["vol_ratio"] >= 2).any(),
                     "vol_spike_3x": (w["vol_ratio"] >= 3).any(),
                     "rsi_extreme_start": f["rsi"].iloc[i] < 35 or f["rsi"].iloc[i] > 65})
    return {"swings": pd.DataFrame(rows), "baseline": pd.DataFrame(base)}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--symbol", default=settings.data_symbol)
    p.add_argument("--timeframe", default="6h")
    p.add_argument("--days", type=int, default=2600)
    p.add_argument("--swing", type=float, default=30, help="minimum swing size in %%")
    p.add_argument("--window", type=int, default=8, help="candles at the start of a swing to inspect")
    a = p.parse_args()
    df = fetch_history(make_exchange(settings), a.symbol, a.timeframe, a.days)
    r = study(df, a.swing / 100, a.window)
    s, b = r["swings"], r["baseline"]
    days = pd.to_timedelta(s["bars"] * {"6h": 6, "1d": 24, "1h": 1}.get(a.timeframe, 6), unit="h").dt.days
    print(f"{a.symbol} {a.timeframe}: {len(df)} candles, {len(s)} swings of {a.swing:g}%+ "
          f"({(s['dir'] > 0).sum()} up, {(s['dir'] < 0).sum()} down)")
    print(f"  median swing {s['move'].abs().median() * 100:.0f}%, median length {days.median():.0f} days")
    print(f"  in the first {a.window} candles of a big swing vs at random times:")
    for k in ("vol_spike_2x", "vol_spike_3x", "rsi_extreme_start"):
        print(f"    {k:20} {s[k].mean() * 100:5.0f}% of swings vs {b[k].mean() * 100:5.0f}% at random")
    for k in ("rsi_cross_50", "trend_aligned"):
        print(f"    {k:20} {s[k].mean() * 100:5.0f}% of swings")


if __name__ == "__main__":
    main()
