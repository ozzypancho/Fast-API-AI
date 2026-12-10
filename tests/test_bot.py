import math
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from bot.backtest import run_backtest
from bot.broker import PaperAccount
from bot.config import Settings
from bot.data import closed_only, to_frame
from bot.decide import PositionManager, entry_size, execute
from bot.engine import Engine
from bot.strategy import Risk, get_strategy, linreg

HOUR = 3_600_000


@pytest.fixture
def cfg(tmp_path):
    return replace(Settings(), mode="paper", fee_pct=0.0, slippage_pct=0.0, contracts=1,
                   max_contracts=2, allow_shorts=True, max_daily_loss=1e9,
                   paper_starting_balance=1000, state_file=str(tmp_path / "state.json"))


def candles(closes, start=0):
    rows = []
    for i, c in enumerate(closes):
        rows.append([start + i * HOUR, c, c * 1.002, c * 0.998, c, 10.0])
    return to_frame(rows)


# --- Position manager (Pine rules) --------------------------------------------

def bar(close=100.0, long=False, short=False, mom_l=False, mom_s=False, clx_l=False, clx_s=False):
    return {"close": close, "long_cond": long, "short_cond": short, "mom_exit_long": mom_l,
            "mom_exit_short": mom_s, "climax_exit_long": clx_l, "climax_exit_short": clx_s}


def test_entry_then_dca_adds_up_to_limit():
    m = PositionManager(Risk(max_entries=3))
    assert m.on_bar(bar(long=True), 0) == [("open", 1)]
    m.after_fill(("open", 1))
    for n in (2, 3):
        assert m.on_bar(bar(long=True), 1) == [("add", 1)]
        m.after_fill(("add", 1))
        assert m.entries == n
    assert m.on_bar(bar(long=True), 3) == []  # pyramiding limit reached


def test_opposite_signal_flips():
    m = PositionManager(Risk(), {"dir": 1, "entries": 1})
    assert m.on_bar(bar(short=True), 1) == [("close",), ("open", -1)]


def test_momentum_and_climax_exits():
    m = PositionManager(Risk(), {"dir": 1, "entries": 1})
    assert m.on_bar(bar(mom_l=True), 1) == [("close",)]
    m = PositionManager(Risk(), {"dir": -1, "entries": 1})
    assert m.on_bar(bar(clx_s=True), -1) == [("close",)]
    m = PositionManager(Risk(use_momentum_exit=False), {"dir": 1, "entries": 1})
    assert m.on_bar(bar(mom_l=True), 1) == []


def test_trailing_giveback_from_best_close():
    m = PositionManager(Risk(trail=0.036), {"dir": 1, "entries": 1})
    assert m.on_bar(bar(100), 1) == []
    assert m.on_bar(bar(110), 1) == []
    assert m.on_bar(bar(107), 1) == []        # 2.7% below best
    assert m.on_bar(bar(106), 1) == [("close",)]  # 3.6% below best


def test_stopped_out_position_resets_tracking():
    m = PositionManager(Risk(), {"dir": 1, "entries": 4, "hi": 120})
    assert m.on_bar(bar(100), 0) == []
    assert m.entries == 0 and m.hi is None


def test_stop_tp_and_breakeven():
    m = PositionManager(Risk(sl=0.11, tp=0.571, be=0.05))
    assert m.protection(1, 100, 101) == pytest.approx((89, 157.1))
    assert m.protection(1, 100, 106)[0] == 100      # breakeven at +5%
    assert m.protection(1, 100, 103)[0] == pytest.approx(89)  # Pine: BE not sticky
    sticky = PositionManager(Risk(be_sticky=True))
    sticky.protection(1, 100, 106)
    assert sticky.protection(1, 100, 103)[0] == 100
    assert m.protection(-1, 100, 99) == pytest.approx((111, 42.9))


def test_shorts_disabled():
    m = PositionManager(Risk())
    assert m.on_bar(bar(short=True), 0, allow_shorts=False) == []


# --- Paper account -----------------------------------------------------------

def test_paper_long_pnl_with_fees(cfg):
    acct = PaperAccount(replace(cfg, fee_pct=0.1))
    acct.market("buy", 2, 50_000)
    acct.market("sell", 2, 51_000)
    # 0.02 BTC * $1000 = $20 profit, fees 0.1% of $1000 and $1020 notional
    assert acct.contracts == 0
    assert acct.balance == pytest.approx(1000 + 20 - 1.0 - 1.02)
    assert acct.trades[-1]["side"] == "long"


def test_paper_stop_fills_at_gap_open(cfg):
    acct = PaperAccount(cfg)
    acct.market("buy", 1, 50_000)
    acct.set_protection(1, 49_000, 70_000)
    hit = acct.check_exits({"ts": 1, "open": 48_000, "high": 48_500, "low": 47_500, "close": 48_200})
    assert hit == "stop" and acct.contracts == 0
    assert acct.trades[-1]["exit"] == 48_000  # gapped past the stop
    assert acct.trades[-1]["reason"] == "stop"


def test_paper_take_profit(cfg):
    acct = PaperAccount(cfg)
    acct.market("sell", 1, 50_000)
    acct.set_protection(-1, 55_000, 45_000)
    assert acct.check_exits({"ts": 1, "open": 46_000, "high": 46_500, "low": 44_000, "close": 44_500}) == "take-profit"
    assert acct.trades[-1]["exit"] == 45_000


def test_sizing_and_cap(cfg):
    assert entry_size(cfg, 1000, 50_000, 0, integer=True) == 1
    assert entry_size(replace(cfg, contracts=10, max_contracts=6), 1000, 50_000, 2, integer=True) == 4
    pct = replace(cfg, sizing="pct_equity", pct_equity=2, leverage=1, max_contracts=1e9)
    # 2% of $100 at $50k = 0.00004 BTC = 0.004 contracts (fractional in paper/backtest)
    assert entry_size(pct, 100, 50_000, 0, integer=False) == pytest.approx(0.004)
    assert entry_size(pct, 100, 50_000, 0, integer=True) == 0  # too small for a real contract
    usd = replace(cfg, sizing="usd", order_usd=1500, max_contracts=1e9)
    assert entry_size(usd, 100, 50_000, 0, integer=True) == 3  # $1,500 / $500 per contract


def test_execute_skips_entry_that_rounds_to_zero(cfg):
    class Live(PaperAccount):
        integer_contracts = True
    acct = Live(replace(cfg, sizing="pct_equity", pct_equity=2, leverage=1))
    m = PositionManager(Risk())
    execute(acct, m, [("open", 1)], 50_000, acct.cfg)
    assert acct.contracts == 0 and m.entries == 0


# --- Data --------------------------------------------------------------------

def test_closed_only_drops_forming_candle():
    df = candles([1, 2, 3])
    out = closed_only(df, "1h", now_ms=2 * HOUR + HOUR // 2)  # third candle still open
    assert list(out["close"]) == [1, 2]


# --- Strategy has no look-ahead ---------------------------------------------

def random_candles(n, seed):
    rng = np.random.default_rng(seed)
    closes = 50_000 + np.cumsum(rng.normal(0, 250, n))
    df = candles(list(closes))
    df["open"] = df["close"].shift(1).fillna(df["close"])
    df["high"] = df[["open", "close"]].max(axis=1) * 1.002
    df["low"] = df[["open", "close"]].min(axis=1) * 0.998
    df["volume"] = rng.lognormal(3, 0.8, n)
    return df


def test_strategy_signals_do_not_change_with_future_data():
    df = random_candles(800, 1)
    s = get_strategy("vol_reaction")
    full = s.compute(df)
    part = s.compute(df.iloc[:500].reset_index(drop=True))
    for col in ("long_cond", "short_cond", "mom_exit_long", "climax_exit_short"):
        assert (full[col].iloc[:500].values == part[col].values).all()
    assert full["long_cond"].sum() > 0 and full["short_cond"].sum() > 0


def test_linreg_matches_least_squares():
    s = pd.Series([1.0, 3.0, 2.0, 5.0, 4.0, 6.0])
    x = np.arange(4)
    k, b = np.polyfit(x, s.iloc[-4:].values, 1)
    assert linreg(s, 4).iloc[-1] == pytest.approx(b + k * 3)


# --- Backtest ----------------------------------------------------------------

def test_backtest_runs_and_balances(cfg):
    df = random_candles(3000, 7)
    r = run_backtest(df, replace(cfg, fee_pct=0.06, slippage_pct=0.02))
    assert r["trades"] > 0
    assert math.isclose(r["final_balance"] - r["starting_balance"], r["net_pnl"], abs_tol=0.01)


# --- Engine: one decision per closed candle ----------------------------------

class FakeExchange:
    def __init__(self, df):
        self.df = df

    def fetch_ohlcv(self, symbol, timeframe, since=None, params=None):
        return self.df.values.tolist()

    def fetch_ticker(self, symbol):
        return {"last": float(self.df["close"].iloc[-1])}


def test_engine_handles_each_candle_once(cfg, monkeypatch):
    import bot.engine as eng
    df = random_candles(600, 3)
    sig = get_strategy("vol_reaction").compute(df)
    # Cut the data right after a long signal so the last closed candle triggers an entry.
    i = int(sig.index[sig["long_cond"]][-1])
    df = df.iloc[: i + 1].reset_index(drop=True)
    now = int(df["ts"].iloc[-1]) + HOUR + 1
    monkeypatch.setattr(eng, "fetch_recent",
                        lambda ex, sym, tf, bars: closed_only(ex.df, tf, now).reset_index(drop=True))
    e = Engine(cfg)
    e.data_ex = FakeExchange(df)

    e.tick()
    assert e.broker.position()["contracts"] == 1
    assert e.broker.stop == pytest.approx(e.broker.entry * 0.89)
    for _ in range(5):
        e.tick()  # same candle again: nothing happens
    assert e.broker.position()["contracts"] == 1 and e.manager.entries == 1

    # State survives a restart.
    e2 = Engine(cfg)
    assert e2.manager.entries == 1 and e2.manager.dir == 1
    assert e2.broker.position()["contracts"] == 1
