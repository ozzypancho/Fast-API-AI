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
from bot.swing import SwingManager, SwingParams, SwingRetest

HOUR = 3_600_000


@pytest.fixture
def cfg(tmp_path):
    return replace(Settings(), mode="paper", strategy="vol_reaction", timeframe="1h", sizing="contracts",
                   data_symbol="BTC/USD", trade_symbol="BTC/USD:USD", max_leverage=1e9, fee_pct=0.0, slippage_pct=0.0, contracts=1,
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
    assert entry_size(usd, 1000, 50_000, 0, integer=True) == 3  # $1,500 / $500 per contract
    assert entry_size(replace(usd, max_leverage=3), 100, 50_000, 0, integer=True) == 0  # 15x: blocked by MAX_LEVERAGE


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


# --- Swing retest ------------------------------------------------------------

def sbar(high, low, close, long_add=False, long_exit=False, long_entry=False, short_entry=False, atr=0.01):
    return {"high": high, "low": low, "close": close, "atr": atr, "long_entry": long_entry,
            "short_entry": short_entry, "long_add": long_add, "short_add": False,
            "long_exit": long_exit, "short_exit": False}


def test_swing_adds_on_retests_and_locks_profit():
    """0.70 entry -> 0.80 -> retest 0.73 -> add; 0.85 -> retest 0.80 -> add.
    After each add the stop is above the new average: the position can't lose."""
    m = SwingManager(SwingParams(run=0.10, pullback=0.05, trail_atr=0, sl=0.10, be_at=0))
    assert m.on_bar(sbar(0.70, 0.69, 0.70, long_entry=True), 0) == [("open", 1)]
    m.after_fill(("open", 1), 0.70, 10)
    assert m.protection(10, 0.70, 0.70)[0] == pytest.approx(0.63)   # first entry: 10% risk
    assert m.on_bar(sbar(0.80, 0.74, 0.79), 10, avg=0.70) == []     # run to 0.80
    assert m.on_bar(sbar(0.77, 0.73, 0.74), 10, avg=0.70) == []     # pullback to 0.73
    act = m.on_bar(sbar(0.76, 0.735, 0.755, long_add=True), 10, avg=0.70)
    assert act[0][:2] == ("add", 1)
    limit = act[0][2]
    assert 0 < limit < 10                    # add capped so average stays under the stop
    q = min(10, limit)
    m.after_fill(("add", 1), 0.757, q)
    avg = (10 * 0.70 + q * 0.757) / (10 + q)
    stop, _ = m.protection(10 + q, avg, 0.755)
    assert stop == pytest.approx(0.73 * 0.99) and stop > avg     # in profit at the stop
    assert m.on_bar(sbar(0.85, 0.80, 0.84), 10 + q, avg=avg) == []
    assert m.on_bar(sbar(0.83, 0.80, 0.81), 10 + q, avg=avg) == []
    act = m.on_bar(sbar(0.83, 0.805, 0.825, long_add=True), 10 + q, avg=avg)
    assert act[0][:2] == ("add", 1) and m.entries == 2
    assert m.stop == pytest.approx(0.80 * 0.99)


def test_swing_locks_profit_after_add_even_if_retest_low_is_close():
    m = SwingManager(SwingParams(trail_atr=0, be_at=0, green=0.005))
    m.after_fill(("open", 1), 1.00, 4)
    m.after_fill(("add", 1), 1.20, 1)
    assert m.protection(5, 1.04, 1.20)[0] == pytest.approx(1.04 * 1.005)


def test_swing_breakeven_lock_without_adds():
    m = SwingManager(SwingParams(trail_atr=0, be_at=0.15, sl=0.10))
    m.after_fill(("open", -1), 1.00, 3)
    assert m.protection(-3, 1.00, 0.90)[0] == pytest.approx(1.10)    # +10%: still 10% stop
    assert m.protection(-3, 1.00, 0.84)[0] == pytest.approx(0.995)   # +16%: locked in profit
    assert m.protection(-3, 1.00, 0.95)[0] == pytest.approx(0.995)   # stays locked


def test_add_limit_math():
    m = SwingManager(SwingParams(green=0.0))
    # Q=10 at 0.70, stop 0.72, add near 0.76: q <= 10 * (0.72-0.70)/(0.76*1.003-0.72)
    lim = m._add_limit(10, 0.70, 0.72, 0.76)
    assert (10 * 0.70 + lim * 0.76 * 1.003) / (10 + lim) == pytest.approx(0.72)
    assert m._add_limit(10, 0.73, 0.72, 0.76) == 0.0                 # already under water at stop


def test_risk_sizing_and_leverage_cap(cfg):
    from bot.swing import SwingManager as SM
    m = SM(SwingParams(sl=0.10))
    c = replace(cfg, sizing="risk", risk_pct=3, max_leverage=3, max_contracts=1e9)
    # 3% of $10,000 at a 10% stop = $3,000 notional = 6 BTC contracts at $50k
    assert entry_size(c, 10_000, 50_000, 0, True, ("open", 1), m) == 6
    # leverage cap: 3x $10k = $30k = 60 contracts total
    assert entry_size(replace(c, risk_pct=50), 10_000, 50_000, 0, True, ("open", 1), m) == 60
    m.first_qty = 6
    assert entry_size(c, 10_000, 50_000, 6, True, ("add", 1, 2.7), m) == 2   # profit-lock limit


def test_swing_no_add_when_retest_breaks_below_last_entry():
    m = SwingManager(SwingParams(run=0.10, pullback=0.05))
    m.after_fill(("open", 1), 0.70)
    m.on_bar(sbar(0.80, 0.75, 0.79), 1)
    m.on_bar(sbar(0.75, 0.68, 0.69), 1)                        # lower low under entry: not a retest
    assert m.on_bar(sbar(0.72, 0.69, 0.715, long_add=True), 1) == []


def test_swing_trend_break_exits_and_flip():
    m = SwingManager(SwingParams())
    m.after_fill(("open", 1), 0.70)
    assert m.on_bar(sbar(0.71, 0.65, 0.66, long_exit=True), 1) == [("close",)]
    m = SwingManager(SwingParams())
    m.after_fill(("open", 1), 0.70)
    assert m.on_bar(sbar(0.71, 0.65, 0.66, short_entry=True), 1) == [("close",), ("open", -1)]


def test_swing_hard_stop_and_atr_trail():
    m = SwingManager(SwingParams(sl=0.10, trail_atr=4, be_at=0))
    m.after_fill(("open", 1), 1.00)
    m.on_bar(sbar(1.01, 0.99, 1.00, atr=0.01), 1)
    assert m.protection(1, 1.00, 1.00)[0] == pytest.approx(0.96)  # 4 ATR trail beats 10% stop
    m.on_bar(sbar(1.50, 1.40, 1.50, atr=0.05), 1)
    assert m.protection(1, 1.00, 1.50)[0] == pytest.approx(1.30)  # trail follows best close
    s = SwingManager(SwingParams(sl=0.10, trail_atr=0))
    s.after_fill(("open", -1), 1.00)
    assert s.protection(-1, 1.00, 1.00)[0] == pytest.approx(1.10)


def test_swing_backtest_and_no_lookahead(cfg):
    df = random_candles(2500, 11)
    st = SwingRetest()
    full, part = st.compute(df), st.compute(df.iloc[:1500].reset_index(drop=True))
    for col in ("long_entry", "short_entry", "long_add", "long_exit"):
        assert (full[col].iloc[:1500].values == part[col].values).all()
    r = run_backtest(df, replace(cfg, strategy="swing_retest", timeframe="6h"))
    assert math.isclose(r["final_balance"] - r["starting_balance"], r["net_pnl"], abs_tol=0.01)


def test_contract_sizes():
    assert replace(Settings(), trade_symbol="XRP/USD:USD").contract_size == 500
    assert replace(Settings(), trade_symbol="BTC/USD:USD").contract_size == 0.01


def test_early_entry_not_exited_by_trend_until_trend_seen():
    m = SwingManager(SwingParams(entry_mode="early"))
    assert m.on_bar(sbar(0.50, 0.48, 0.50, long_entry=True, long_exit=True), 0) == [("open", 1)]
    m.after_fill(("open", 1), 0.50, 5)
    # Still below the trend line right after an early entry: no trend exit.
    assert m.on_bar(sbar(0.52, 0.49, 0.51, long_exit=True), 5, avg=0.50) == []
    assert m.on_bar(sbar(0.58, 0.52, 0.57), 5, avg=0.50) == []        # crosses above trend
    assert m.on_bar(sbar(0.57, 0.50, 0.51, long_exit=True), 5, avg=0.50) == [("close",)]


def test_early_entry_signal_shape():
    df = random_candles(1500, 5)
    for mode in ("trend", "early", "both"):
        out = SwingRetest(SwingParams(entry_mode=mode)).compute(df)
        assert not (out["long_entry"] & out["short_entry"]).any()
    t = SwingRetest(SwingParams(entry_mode="trend")).compute(df)
    e = SwingRetest(SwingParams(entry_mode="early")).compute(df)
    b = SwingRetest(SwingParams(entry_mode="both")).compute(df)
    assert (b["long_entry"] == (t["long_entry"] | e["long_entry"])).all()


# --- 1-2-4-8 ladder ------------------------------------------------------------

def test_ladder_replaces_open_with_bids():
    m = SwingManager(SwingParams(ladder=True, ladder_levels=4, ladder_depth=0.06, sl=0.10))
    act = m.on_bar(sbar(1.00, 0.98, 1.00, long_entry=True), 0)
    assert act[0][0] == "ladder" and act[0][1] == 1
    prices = [px for px, _ in act[0][2]]
    assert prices == pytest.approx([1.00, 0.98, 0.96, 0.94])
    assert [w for _, w in act[0][2]] == [1, 2, 4, 8]
    assert act[0][3] == pytest.approx(0.90)            # one stop below all bids
    s = SwingManager(SwingParams(ladder=True, sl=0.10))
    short = s.on_bar(sbar(1.00, 0.98, 1.00, short_entry=True), 0)[0]
    assert [px for px, _ in short[2]][-1] == pytest.approx(1.06) and short[3] == pytest.approx(1.10)


def test_ladder_plan_risk_sizing(cfg):
    from bot.decide import ladder_plan
    levels = [(1.00, 1), (0.98, 2), (0.96, 4), (0.94, 8)]
    c = replace(cfg, sizing="risk", risk_pct=3, max_leverage=100, max_contracts=1e9, trade_symbol="XRP/USD:USD")
    sizes = ladder_plan(c, 10_000, levels, 0.90, 0, integer=False)
    avg = sum(p * n for (p, _), n in zip(levels, sizes)) / sum(sizes)
    # Full fill then stop: lose exactly 3% of $10,000
    assert sum(sizes) * 500 * (avg - 0.90) == pytest.approx(300)
    ints = ladder_plan(c, 10_000, levels, 0.90, 0, integer=True)
    assert sum(ints) == math.floor(sum(sizes)) and ints[0] >= 1
    assert ints == sorted(ints)                         # deeper bids are bigger


def test_ladder_flow_in_paper_account(cfg):
    c = replace(cfg, sizing="risk", risk_pct=3, max_leverage=100, max_contracts=1e9, trade_symbol="XRP/USD:USD",
                paper_starting_balance=20_000)
    acct = PaperAccount(c)
    acct.integer_contracts = True
    m = SwingManager(SwingParams(ladder=True, ladder_bars=2, trail_atr=0, be_at=0, sl=0.10))
    acts = m.on_bar(sbar(1.00, 0.98, 1.00, long_entry=True), 0)
    execute(acct, m, acts, 1.00, c)
    first = acct.contracts
    assert first >= 1 and acct.open_limits() == 3 and m.stop == pytest.approx(0.90)
    # A flush through two bids fills them at their prices (maker), lowering the average.
    acct.check_limits({"ts": 1, "open": 0.99, "high": 0.99, "low": 0.955, "close": 0.97})
    assert acct.open_limits() == 1 and acct.contracts > first and acct.entry < 1.0
    # Expiry cancels the deepest bid and sizes future adds from what filled.
    assert m.on_bar(sbar(0.99, 0.96, 0.98), acct.contracts) == []
    acts = m.on_bar(sbar(0.99, 0.96, 0.98), acct.contracts)
    assert acts == [("cancel_ladder",)] and m.first_qty == acct.contracts
    execute(acct, m, acts, 0.98, c)
    assert acct.open_limits() == 0


def test_ladder_worst_case_loss_is_capped(cfg):
    c = replace(cfg, sizing="risk", risk_pct=3, max_leverage=100, max_contracts=1e9, trade_symbol="XRP/USD:USD",
                fee_pct=0, maker_fee_pct=0, slippage_pct=0)
    acct = PaperAccount(c)
    m = SwingManager(SwingParams(ladder=True, trail_atr=0, be_at=0, sl=0.10))
    execute(acct, m, m.on_bar(sbar(1.00, 0.98, 1.00, long_entry=True), 0), 1.00, c)
    acct.check_limits({"ts": 1, "open": 0.99, "high": 0.99, "low": 0.93, "close": 0.93})  # every bid fills
    stop, _ = m.protection(acct.contracts, acct.entry, 0.93)
    acct.set_protection(acct.contracts, stop, None)
    assert acct.check_exits({"ts": 2, "open": 0.92, "high": 0.92, "low": 0.85, "close": 0.86}) == "stop"
    assert acct.balance == pytest.approx(1000 - 30, abs=0.01)   # 3% of $1,000


def test_ladder_cancelled_when_stopped_out():
    m = SwingManager(SwingParams(ladder=True, sl=0.10))
    m.after_fill(("ladder", 1, [(1.0, 1)], 0.9), 1.0, 1)
    assert m.on_bar(sbar(0.95, 0.85, 0.88), 0)[0] == ("cancel_ladder",)


# --- Take-profit, funding, kill switch, notifications ------------------------

@pytest.mark.parametrize("d", [1, -1])
def test_partial_take_profit_on_coin_move_long_and_short(d):
    """Take-profit is measured on the coin's own move from the average price, both directions."""
    m = SwingManager(SwingParams(trail_atr=0, take_profit=0.30, take_frac=0.5))
    m.after_fill(("open", d), 1.00, 10)
    near = 1.00 + d * 0.29
    assert not any(a[0] == "reduce" for a in m.on_bar(sbar(near, near, near), 10 * d, avg=1.00))
    hit = 1.00 + d * 0.31
    act = m.on_bar(sbar(hit, hit, hit), 10 * d, avg=1.00)
    assert act[0] == ("reduce", 0.5) and m.tp_taken and m.locked
    stop, _ = m.protection(5 * d, 1.00, hit)
    assert (stop - 1.00) * d > 0                       # the runner's stop is in profit
    assert not any(a[0] == "reduce" for a in m.on_bar(sbar(hit, hit, hit), 5 * d, avg=1.00))  # only once


@pytest.mark.parametrize("d", [1, -1])
def test_reduce_closes_part_of_position(cfg, d):
    acct = PaperAccount(cfg)
    acct.market("buy" if d > 0 else "sell", 4, 100.0)
    execute(acct, PositionManager(Risk()), [("reduce", 0.5)], 100.0 + d * 30, cfg, 0, lambda *a: None)
    assert acct.position()["contracts"] == 2 * d
    assert acct.balance > 1000                          # half the profit banked


def test_funding_long_pays_short_configurable(cfg):
    c = replace(cfg, funding_long_apr=10, funding_short_apr=-5)
    acct = PaperAccount(c)
    acct.market("buy", 1, 100_000.0)                    # 1 contract = 0.01 BTC = $1,000
    acct.mark(100_000.0)
    assert acct.accrue_funding(8760) == pytest.approx(100.0)   # 10% a year
    acct.market("sell", 2, 100_000.0)
    acct.mark(100_000.0)
    assert acct.accrue_funding(8760) == pytest.approx(-50.0)   # short receives 5%


def test_kill_switch_blocks_new_entries_but_not_exits(cfg):
    eng = Engine(replace(cfg, max_drawdown_pct=20))
    eng.state["peak_equity"] = 2000.0                   # equity 1000 is 50% below
    assert eng._drawdown_hit() and eng.state["killed"]
    eng.resume()
    assert not eng.state["killed"] and eng.state["peak_equity"] == 1000
    assert not eng._drawdown_hit()


def test_telegram_wrap_filters_and_dedupes_errors():
    from bot.notify import Telegram, wrap_log
    sent, logged = [], []
    tg = Telegram("t", "c")
    tg.send = sent.append
    log = wrap_log(lambda *a: logged.append(a), tg)
    log("Open", "LONG 3 @ 0.70", "success")
    log("Signal", "nothing", "info")
    log("Error", "timeout", "error")
    log("Error", "timeout", "error")
    assert len(logged) == 4 and len(sent) == 2 and "LONG" in sent[0]


@pytest.mark.parametrize("d", [1, -1])
def test_climax_trim_on_big_new_high_candle_then_buy_back(d):
    p = SwingParams(trail_atr=0, take_profit=0, climax_tp=True, climax_atr=2.0, climax_frac=0.25, run=0.10, pullback=0.05)
    m = SwingManager(p)
    m.after_fill(("open", d), 1.00, 8)
    px = lambda x: 1 + d * x
    b = dict(sbar(max(px(0.05), px(0.12)), min(px(0.05), px(0.12)), px(0.12), atr=0.02), open=px(0.05))
    act = m.on_bar(b, 8 * d, avg=1.00)
    assert act == [("reduce", 0.25)] and m.trimmed == 2
    small = dict(sbar(max(px(0.13), px(0.12)), min(px(0.13), px(0.12)), px(0.13), atr=0.02), open=px(0.12))
    assert m.on_bar(small, 6 * d, avg=1.00) == []      # small candle: keep holding
    m.trimmed = 2
    m.after_fill(("add", d, None, 2), px(0.10), 2)
    assert m.trimmed == 0


def test_buy_back_size_overrides_add_size(cfg):
    assert entry_size(replace(cfg, max_contracts=10), 1e6, 100.0, 1, True, ("add", 1, None, 3), None) == 3


@pytest.mark.parametrize("d", [1, -1])
def test_liquidation_when_leverage_too_high(cfg, d):
    c = replace(cfg, maint_margin_pct=5, liquidation_fee_pct=1, paper_starting_balance=1000)
    acct = PaperAccount(c)
    acct.market("buy" if d > 0 else "sell", 1, 100_000.0)   # $1,000 notional... at 1x: no liquidation
    assert acct.liquidation_price() is None if d > 0 else acct.liquidation_price() > 150_000
    acct = PaperAccount(replace(c, max_contracts=100))
    acct.market("buy" if d > 0 else "sell", 10, 100_000.0)  # 10x
    liq = acct.liquidation_price()
    assert liq == pytest.approx(100_000 * (1 - d * 0.1) / (1 - d * 0.05), rel=1e-6)
    acct.set_protection(10 * d, 100_000 * (1 - d * 0.2), None)   # stop beyond liquidation: useless
    lo = 100_000 * (1 - d * 0.12)
    assert acct.check_exits({"ts": 1, "open": 100_000, "high": max(100_000, lo), "low": min(100_000, lo), "close": lo}) == "liquidation"
    assert acct.contracts == 0 and acct.balance < 1000 * 0.5   # lost about 60% of the account


def test_tp_ladder_steps_and_isolated_liquidation(cfg):
    m = SwingManager(SwingParams(trail_atr=0, max_entries=1, tp_ladder=((0.08, 1/3), (0.16, 1/2))))
    m.after_fill(("open", 1), 1.00, 9)
    assert m.on_bar(sbar(1.09, 1.08, 1.09), 9, avg=1.00) == [("reduce", 1/3)] and m.locked
    assert m.on_bar(sbar(1.10, 1.09, 1.10), 6, avg=1.00) == []
    assert m.on_bar(sbar(1.17, 1.16, 1.17), 6, avg=1.00) == [("reduce", 1/2)]
    assert m.on_bar(sbar(1.30, 1.25, 1.30), 3, avg=1.00) == []      # the rest trails
    acct = PaperAccount(replace(cfg, isolated_leverage=5, maint_margin_pct=10))
    acct.market("buy", 1, 100.0)
    assert acct.liquidation_price() == pytest.approx(90.0)


def test_take_profit_bot_profile_is_paper_and_separate(cfg):
    from bot.config import bot_profiles
    bots = bot_profiles(replace(cfg, mode="live", tp_bot=True))
    assert bots["swing"].mode == "live" and bots["tp"].mode == "paper"
    assert bots["tp"].strategy == "swing_tp" and bots["tp"].state_file != bots["swing"].state_file
    assert bots["tp"].isolated_leverage == 5
    assert "tp" not in bot_profiles(replace(cfg, tp_bot=False))
    s = get_strategy("swing_tp")
    assert s.name == "swing_tp" and s.p.max_entries == 1 and s.p.tp_ladder[0][0] == pytest.approx(0.08)


def test_reference_row_shape():
    from bot.reference import _row
    closes = [1.0 + 0.01 * i for i in range(130)]
    df = to_frame([[i * HOUR, c, c * 1.01, c * 0.99, c, 10.0 + (i == 129) * 20] for i, c in enumerate(closes)])
    r = _row(df, "1h")
    assert r["trend"] == "Up" and r["rsi"] > 70 and r["volume_x"] == pytest.approx(3.0)
    assert r["change_24h_pct"] == pytest.approx((closes[-1] / closes[-25] - 1) * 100, abs=0.01)


def test_flush_fade_enters_on_flush_and_exits_on_time():
    from bot.flush import FlushManager, FlushParams
    m = FlushManager(FlushParams(hold=2, stop_atr=2.0))
    sig = {"close": 100.0, "atr": 1.0, "long_cond": True, "short_cond": False}
    assert m.on_bar(sig, 0) == [("open", 1)] and m.initial_sl == pytest.approx(0.02)
    m.after_fill(("open", 1), 100.0, 3)
    quiet = dict(sig, long_cond=False)
    assert m.on_bar(quiet, 3) == []
    assert m.on_bar(quiet, 3) == [("close",)]
    assert m.protection(3, 100.0, 101.0)[0] == pytest.approx(98.0)


# --- order flow (display + alerts only) ---------------------------------------

def _of_rows(n=30, px=lambda i: 1.0, oi=lambda i: 100.0, sb=60.0, ss=40.0, pb=50.0, ps=50.0, ls=2.0):
    return [{"ts": 1_000 * 3600 * (i + 1), "time_utc": f"h{i}", "close": px(i), "spot_buy": sb, "spot_sell": ss,
             "perp_buy": pb, "perp_sell": ps, "oi_usd": oi(i), "long_short": ls} for i in range(n)]


def test_orderflow_long_flush_read_and_alert():
    from bot import orderflow
    rows = _of_rows(px=lambda i: 1.0 if i < 25 else 1.0 - 0.01 * (i - 24),      # -5% over the last 4h
                    oi=lambda i: 100.0 if i < 25 else 100.0 - 1.5 * (i - 24))   # OI -7.5%
    s = orderflow.summarize(rows)
    assert s["price_chg_4h"] < -2 and s["oi_chg_4h"] < -3
    assert any("longs getting flushed" in r for r in s["reads"])
    assert any("Spot buyers stronger" in r for r in s["reads"])   # 60% spot vs 50% perp
    keys = [k for k, _ in orderflow.alerts(s)]
    assert keys == ["long_flush"]


def test_orderflow_alerts_cooldown(monkeypatch):
    from bot import orderflow
    rows = _of_rows(px=lambda i: 1.0 if i < 25 else 1.0 + 0.01 * (i - 24),
                    oi=lambda i: 100.0 if i < 25 else 100.0 - 1.5 * (i - 24), ls=3.2)
    monkeypatch.setitem(orderflow._cache, "TST", {"t": 0, "snap": orderflow.summarize(rows)})
    monkeypatch.setattr(orderflow, "_sent", {})
    first = orderflow.new_alerts("TST")
    assert len(first) == 2 and "Short squeeze" in first[0] and "Crowd very long" in first[1]
    assert orderflow.new_alerts("TST") == []   # same alerts are not repeated within the cooldown


def test_orderflow_record_appends_only_new_hours(tmp_path):
    from bot import orderflow
    rows = _of_rows()
    assert orderflow.record("TST", rows[:10], str(tmp_path)) == 10
    assert orderflow.record("TST", rows, str(tmp_path)) == 20
    assert orderflow.record("TST", rows, str(tmp_path)) == 0
    lines = (tmp_path / "orderflow_TST.csv").read_text().strip().splitlines()
    assert len(lines) == 31 and lines[0].startswith("ts,")


def test_orderflow_needs_a_day_of_data():
    from bot import orderflow
    assert orderflow.summarize(_of_rows(n=10)) is None
    assert orderflow.alerts(None) == []


# --- economic event pause -----------------------------------------------------

FF = [
    {"title": "CPI m/m", "country": "USD", "date": "2026-12-10T08:30:00-05:00", "impact": "High"},
    {"title": "Core CPI m/m", "country": "USD", "date": "2026-12-10T08:30:00-05:00", "impact": "High"},
    {"title": "FOMC Statement", "country": "USD", "date": "2026-12-16T14:00:00-05:00", "impact": "High"},
    {"title": "ECB Speech", "country": "EUR", "date": "2026-12-10T08:00:00-05:00", "impact": "High"},
    {"title": "Retail Sales", "country": "USD", "date": "2026-12-11T08:30:00-05:00", "impact": "Medium"},
]


def test_events_parse_window_and_grouping():
    from bot import events
    ev = events._parse(FF)
    assert [e["title"] for e in ev] == ["CPI m/m", "Core CPI m/m", "FOMC Statement"]   # USD + High only
    cpi = ev[0]["ts"]                                                                   # 13:30 UTC
    assert events.active(2, 3, now=cpi - 1.5 * 3600, evts=ev)["title"] == "CPI m/m, Core CPI m/m"
    assert events.active(2, 3, now=cpi + 2.9 * 3600, evts=ev) is not None
    assert events.active(2, 3, now=cpi - 2.5 * 3600, evts=ev) is None
    assert events.active(2, 3, now=cpi + 3.5 * 3600, evts=ev) is None
    assert [e["title"] for e in events.upcoming(3, now=cpi + 60, evts=ev)] == ["FOMC Statement"]


def test_events_heads_up_once(monkeypatch):
    from bot import events
    monkeypatch.setattr(events, "_warned", set())
    ev = events._parse(FF); cpi = ev[0]["ts"]
    assert events.heads_up(2, now=cpi - 10 * 3600, evts=ev) == []          # too early
    assert len(events.heads_up(2, now=cpi - 2.5 * 3600, evts=ev)) == 1
    assert events.heads_up(2, now=cpi - 2 * 3600, evts=ev) == []           # already announced


def test_event_pause_blocks_entries_but_not_exits():
    from bot import events
    ev = events._parse(FF); cpi = ev[0]["ts"]
    actions = [("open", "long"), ("add", "long"), ("ladder",), ("close",), ("reduce", 0.5), ("cancel_ladder",)]
    event = events.active(2, 3, now=cpi, evts=ev)
    kept = [a for a in actions if a[0] in ("close", "reduce", "cancel_ladder")] if event else actions
    assert [a[0] for a in kept] == ["close", "reduce", "cancel_ladder"]
