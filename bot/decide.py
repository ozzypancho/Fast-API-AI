"""Turns strategy targets into orders. Shared by the live engine and the backtester.

Rules:
- Act only when the strategy's target CHANGES between closed candles. One decision
  per candle means the bot cannot over-trigger.
- After a stop-out the bot stays flat until the signal changes again (no
  instant re-entry into the same move).
- On first start it records the current signal and waits for the next change
  rather than jumping into a trend part-way through.
"""
import math

from .config import Settings


class Decider:
    def __init__(self, cfg: Settings, last_target: int | None = None):
        self.cfg = cfg
        self.last_target = last_target

    def step(self, target: int, position: int) -> list[tuple]:
        if target < 0 and not self.cfg.allow_shorts:
            target = 0
        if self.last_target is None or target == self.last_target:
            self.last_target = target
            return []
        self.last_target = target
        sign = (position > 0) - (position < 0)
        actions = []
        if sign and sign != target:
            actions.append(("close",))
        if target and sign != target:
            actions.append(("open", target))
        return actions


def execute(broker, actions: list[tuple], price: float, stop: float, cfg: Settings,
            ts: int | None = None, log=lambda *a: None) -> None:
    for action in actions:
        if action[0] == "close":
            pos = broker.position()["contracts"]
            if pos:
                broker.cancel_stop()
                side = "sell" if pos > 0 else "buy"
                fill = broker.market(side, abs(pos), price, ts, "signal")
                log("Close", f"{side.upper()} {abs(pos)} contracts @ {fill:,.2f}", "info")
        elif action[0] == "open":
            target = action[1]
            n = min(cfg.contracts, cfg.max_contracts)
            side = "buy" if target > 0 else "sell"
            fill = broker.market(side, n, price, ts, "signal")
            log("Open", f"{'LONG' if target > 0 else 'SHORT'} {n} contracts @ {fill:,.2f}", "success")
            valid = stop is not None and not math.isnan(stop) and (
                (target > 0 and stop < fill) or (target < 0 and stop > fill))
            if valid:
                broker.set_stop(target, n, stop)
                log("Stop", f"Protective stop at {stop:,.2f}", "info")
            else:
                log("Stop", f"Stop {stop} is on the wrong side of fill {fill:,.2f}; none placed", "error")
