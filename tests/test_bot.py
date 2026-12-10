import math
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from bot.backtest import run_backtest
from bot.broker import PaperAccount
from bot.config import Settings
from bot.data import closed_only, to_frame
from bot.decide import Decider, execute
from bot.engine import Engine
from bot.strategy import get_strategy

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


# --- Decider -----------------------------------------------------------------

def test_first_signal_is_recorded_not_traded(cfg):
    d = Decider(cfg)
    assert d.step(1, 0) == []
    assert d.step(1, 0) == []


def test_flip_closes_then_opens(cfg):
    d = Decider(cfg, last_target=1)
    assert d.step(-1, 1) == [("close",), ("open", -1)]


def test_same_signal_never_retriggers(cfg):
    d = Decider(cfg, last_target=0)
    assert d.step(1, 0) == [("open", 1)]
    for _ in range(50):
        assert d.step(1, 1) == []


def test_no_reentry_after_stop_out(cfg):
    d = Decider(cfg, last_target=1)
    assert d.step(1, 0) == []  # stopped out, signal unchanged: stay flat


def test_shorts_disabled_only_closes(cfg):
    d = Decider(replace(cfg, allow_shorts=False), last_target=1)
    assert d.step(-1, 1) == [("close",)]
    assert d.step(1, 0) == [("open", 1)]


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
    acct.set_stop(1, 1, 49_000)
    stopped = acct.check_stop({"ts": 1, "open": 48_000, "high": 48_500, "low": 47_500, "close": 48_200})
    assert stopped and acct.contracts == 0
    assert acct.trades[-1]["exit"] == 48_000  # gapped past the stop
    assert acct.trades[-1]["reason"] == "stop"


def test_execute_skips_stop_on_wrong_side(cfg):
    acct = PaperAccount(cfg)
    execute(acct, [("open", 1)], 50_000, 51_000, cfg)
    assert acct.contracts == 1 and acct.stop is None


def test_execute_respects_max_contracts(cfg):
    acct = PaperAccount(replace(cfg, contracts=10, max_contracts=2))
    execute(acct, [("open", 1)], 50_000, 49_000, acct.cfg)
    assert acct.contracts == 2


# --- Data --------------------------------------------------------------------

def test_closed_only_drops_forming_candle():
    df = candles([1, 2, 3])
    out = closed_only(df, "1h", now_ms=2 * HOUR + HOUR // 2)  # third candle still open
    assert list(out["close"]) == [1, 2]


# --- Strategy has no look-ahead ---------------------------------------------

def test_strategy_signals_do_not_change_with_future_data():
    rng = np.random.default_rng(1)
    df = candles(list(50_000 + np.cumsum(rng.normal(0, 200, 600))))
    s = get_strategy("ema_trend")
    full = s.compute(df)
    part = s.compute(df.iloc[:400].reset_index(drop=True))
    assert (full["target"].iloc[:400].values == part["target"].values).all()


# --- Backtest ----------------------------------------------------------------

def test_backtest_runs_and_balances(cfg):
    rng = np.random.default_rng(7)
    df = candles(list(50_000 + np.cumsum(rng.normal(0, 300, 2000))))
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
    # Uptrend then sharp drop forces an EMA flip.
    closes = list(np.linspace(40_000, 60_000, 400)) + list(np.linspace(60_000, 45_000, 120))
    df = candles(closes)
    now = int(df["ts"].iloc[-1]) + HOUR + 1
    monkeypatch.setattr(eng, "fetch_recent",
                        lambda ex, sym, tf, bars: closed_only(ex.df, tf, now).tail(bars).reset_index(drop=True))
    e = Engine(cfg)
    e.data_ex = FakeExchange(df)
    e.decider.last_target = 1  # was long
    e.broker.market("buy", 1, 50_000)

    e.tick()
    assert e.broker.position()["contracts"] == -1  # flipped short
    trades_after_first = len(e.broker.trades)
    for _ in range(5):
        e.tick()  # same candle again: nothing happens
    assert len(e.broker.trades) == trades_after_first
    assert e.broker.position()["contracts"] == -1

    # State survives a restart.
    e2 = Engine(cfg)
    assert e2.decider.last_target == -1
    assert e2.broker.position()["contracts"] == -1
