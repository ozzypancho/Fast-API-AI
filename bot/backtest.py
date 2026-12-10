"""Backtester using the same strategy, decision rules and paper account as live trading.

Decisions are made at each candle's close and filled at the NEXT candle's open,
with fees and slippage. Stops fill intrabar (at the open if price gapped past).

Usage:  python -m bot.backtest --days 365 [--strategy ema_trend] [--timeframe 1h]
"""
import argparse
from dataclasses import replace

import pandas as pd

from .broker import PaperAccount
from .config import Settings, settings
from .data import fetch_history, make_exchange
from .decide import Decider, execute
from .strategy import get_strategy


def run_backtest(df: pd.DataFrame, cfg: Settings) -> dict:
    strat = get_strategy(cfg.strategy)
    sig = strat.compute(df).to_dict("records")
    acct = PaperAccount(cfg)
    decider = Decider(cfg)
    equity_curve = []
    pending = None  # (actions, stop) decided at previous close

    for i, bar in enumerate(sig):
        if pending:
            execute(acct, pending[0], bar["open"], pending[1], cfg, bar["ts"])
            pending = None
        acct.check_stop(bar)
        acct.mark(bar["close"])
        equity_curve.append(acct.equity())
        if i >= strat.warmup:
            actions = decider.step(int(bar["target"]), acct.position()["contracts"])
            if actions:
                pending = (actions, bar["stop"])

    # Close anything still open at the last price so results are realized.
    pos = acct.position()["contracts"]
    if pos:
        acct.market("sell" if pos > 0 else "buy", abs(pos), sig[-1]["close"], sig[-1]["ts"], "end")
    return summarize(acct, equity_curve, df, cfg)


def summarize(acct: PaperAccount, curve: list, df: pd.DataFrame, cfg: Settings) -> dict:
    trades = acct.trades
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    eq = pd.Series(curve) if curve else pd.Series([cfg.paper_starting_balance])
    drawdown = ((eq - eq.cummax()) / eq.cummax()).min() * 100
    start = cfg.paper_starting_balance
    first, last = df["close"].iloc[0], df["close"].iloc[-1]
    # Buy & hold with the same position size, for comparison.
    hold = (last - first) * cfg.contracts * cfg.contract_size
    return {
        "strategy": cfg.strategy,
        "timeframe": cfg.timeframe,
        "from": pd.to_datetime(df["ts"].iloc[0], unit="ms").strftime("%Y-%m-%d"),
        "to": pd.to_datetime(df["ts"].iloc[-1], unit="ms").strftime("%Y-%m-%d"),
        "candles": len(df),
        "contracts": cfg.contracts,
        "starting_balance": start,
        "final_balance": round(acct.balance, 2),
        "net_pnl": round(acct.balance - start, 2),
        "return_pct": round((acct.balance / start - 1) * 100, 2),
        "trades": len(trades),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 1) if trades else 0,
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else None,
        "avg_trade": round(sum(t["pnl"] for t in trades) / len(trades), 2) if trades else 0,
        "max_drawdown_pct": round(float(drawdown), 2),
        "stopped_out": sum(1 for t in trades if t["reason"] == "stop"),
        "buy_hold_pnl": round(hold, 2),
        "fees_pct_per_side": cfg.fee_pct,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=int, default=365)
    p.add_argument("--strategy", default=settings.strategy)
    p.add_argument("--timeframe", default=settings.timeframe)
    p.add_argument("--contracts", type=int, default=settings.contracts)
    a = p.parse_args()
    cfg = replace(settings, strategy=a.strategy, timeframe=a.timeframe,
                  contracts=a.contracts, max_contracts=max(a.contracts, settings.max_contracts))
    df = fetch_history(make_exchange(cfg), cfg.data_symbol, cfg.timeframe, a.days)
    for k, v in run_backtest(df, cfg).items():
        print(f"{k:>20}: {v}")


if __name__ == "__main__":
    main()
