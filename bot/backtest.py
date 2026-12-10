"""Backtester using the same strategy, position rules and paper account as live trading.

Timing matches TradingView's default (process_orders_on_close = false):
decisions are made at each candle's close and market orders fill at the NEXT
candle's open. Stop/take-profit orders fill intrabar (at the open if price
gapped past them). Fees and slippage are applied to every fill.

Usage:
    python -m bot.backtest --days 365
    python -m bot.backtest --days 365 --tv          # TradingView settings: $100, 2%/entry, no fees
"""
import argparse
from dataclasses import replace

import pandas as pd

from .broker import PaperAccount
from .config import Settings, settings
from .data import TIMEFRAME_MS, fetch_history, make_exchange
from .decide import execute, protect
from .strategy import get_strategy


def run_backtest(df: pd.DataFrame, cfg: Settings, strategy=None, integer: bool | None = None) -> dict:
    """integer: trade whole contracts like the live account (default unless sizing is pct_equity)."""
    strat = strategy or get_strategy(cfg.strategy)
    bars = strat.compute(df).to_dict("records")
    acct = PaperAccount(cfg)
    acct.integer_contracts = (cfg.sizing != "pct_equity") if integer is None else integer
    mgr = strat.make_manager()
    equity_curve, entries = [], 0
    pending, prev_close = None, None

    bar_hours = TIMEFRAME_MS[cfg.timeframe] / 3_600_000
    for bar in bars:
        if pending:
            entries += sum(1 for a in pending if a[0] in ("open", "add"))
            execute(acct, mgr, pending, bar["open"], cfg, bar["ts"])
            protect(acct, mgr, prev_close)
            pending = None
        acct.check_limits(bar)
        if acct.check_exits(bar):
            acct.cancel_limits()
        acct.mark(bar["close"])
        acct.accrue_funding(bar_hours)
        acct.max_lev = max(getattr(acct, "max_lev", 0.0), acct.leverage())
        equity_curve.append(acct.equity())
        pos = acct.position()
        actions = mgr.on_bar(bar, pos["contracts"], cfg.allow_shorts, pos["entry"])
        protect(acct, mgr, bar["close"])
        pending = actions or None
        prev_close = bar["close"]

    # Close anything still open at the last price so results are realized.
    pos = acct.position()["contracts"]
    if pos:
        acct.market("sell" if pos > 0 else "buy", abs(pos), bars[-1]["close"], bars[-1]["ts"], "end")
    return summarize(acct, equity_curve, df, cfg, strat, entries)


def summarize(acct: PaperAccount, curve: list, df: pd.DataFrame, cfg: Settings, strat, entries: int) -> dict:
    trades = acct.trades
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    eq = pd.Series(curve) if curve else pd.Series([cfg.paper_starting_balance])
    drawdown = ((eq - eq.cummax()) / eq.cummax()).min() * 100
    start = cfg.paper_starting_balance
    first, last = df["close"].iloc[0], df["close"].iloc[-1]
    reasons = {}
    for t in trades:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1
    return {
        "strategy": strat.name,
        "timeframe": cfg.timeframe,
        "from": pd.to_datetime(df["ts"].iloc[0], unit="ms").strftime("%Y-%m-%d"),
        "to": pd.to_datetime(df["ts"].iloc[-1], unit="ms").strftime("%Y-%m-%d"),
        "candles": len(df),
        "sizing": (f"{cfg.pct_equity:g}% equity x{cfg.leverage:g} per entry" if cfg.sizing == "pct_equity"
                   else f"{cfg.contracts} contract(s) per entry"),
        "starting_balance": start,
        "final_balance": round(acct.balance, 2),
        "net_pnl": round(acct.balance - start, 2),
        "return_pct": round((acct.balance / start - 1) * 100, 2),
        "trades": len(trades),
        "entries_incl_adds": entries,
        "win_rate_pct": round(len(wins) / len(trades) * 100, 1) if trades else 0,
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else None,
        "avg_trade": round(sum(t["pnl"] for t in trades) / len(trades), 2) if trades else 0,
        "max_drawdown_pct": round(float(drawdown), 2),
        "exits": reasons,
        "btc_change_pct": round((last / first - 1) * 100, 2),
        "fees_pct_per_side": cfg.fee_pct,
        "funding_paid": round(getattr(acct, "funding_paid", 0.0), 2),
        "max_leverage_used": round(getattr(acct, "max_lev", 0.0), 2),
        "liquidations": reasons.get("liquidation", 0),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=int, default=365)
    p.add_argument("--strategy", default=settings.strategy)
    p.add_argument("--timeframe", default=settings.timeframe)
    p.add_argument("--tv", action="store_true",
                   help="match the Pine script's Strategy Tester settings: $100 capital, 2%% equity "
                        "per entry, fractional size, no fees or slippage")
    p.add_argument("--fee", type=float, help="fee %% per side (overrides)")
    a = p.parse_args()
    cfg = replace(settings, strategy=a.strategy, timeframe=a.timeframe)
    if a.tv:
        cfg = replace(cfg, paper_starting_balance=100, sizing="pct_equity", pct_equity=2, leverage=1,
                      max_contracts=1e9, max_leverage=1e9, fee_pct=0.0, slippage_pct=0.0)
    if a.fee is not None:
        cfg = replace(cfg, fee_pct=a.fee)
    df = fetch_history(make_exchange(cfg), cfg.data_symbol, cfg.timeframe, a.days)
    for k, v in run_backtest(df, cfg).items():
        print(f"{k:>20}: {v}")


if __name__ == "__main__":
    main()
