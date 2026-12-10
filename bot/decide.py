"""Position rules from the Pine strategy. Shared by the live engine and the backtester.

Called once per CLOSED candle, so the bot makes at most one decision per candle
and cannot over-trigger.

Per candle (mirrors the Pine script):
- long_cond: close a short if any, then open/add a long (up to max_entries).
- short_cond: the mirror image.
- While in a position, exit at market on momentum fade, volume climax against
  the position, trailing giveback from the best close, or the time limit.
- Otherwise keep a protective stop at avg -/+ SL% (moved to the average price
  once profit >= BE%) and a take-profit at avg +/- TP%.

Exits are placed before entries, so an exit and a fresh signal on the same
candle close the old position and open a new one.
"""
import math

from .config import Settings
from .strategy import Risk


class PositionManager:
    def __init__(self, risk: Risk, state: dict | None = None):
        self.risk = risk
        s = state or {}
        self.entries = s.get("entries", 0)
        self.hi = s.get("hi")
        self.lo = s.get("lo")
        self.bars = s.get("bars", 0)
        self.be_hit = s.get("be_hit", False)
        self.dir = s.get("dir", 0)

    def to_state(self) -> dict:
        return {"entries": self.entries, "hi": self.hi, "lo": self.lo, "bars": self.bars,
                "be_hit": self.be_hit, "dir": self.dir}

    def _sync(self, contracts: float) -> int:
        """Reset trade tracking when the position went flat or flipped (e.g. stopped out)."""
        d = (contracts > 0) - (contracts < 0)
        if d != self.dir:
            self.entries = 1 if d else 0
            self.hi = self.lo = None
            self.bars = 0
            self.be_hit = False
            self.dir = d
        return d

    def on_bar(self, bar: dict, contracts: float, allow_shorts: bool = True) -> list[tuple]:
        r = self.risk
        d = self._sync(contracts)
        close = bar["close"]
        if d:
            self.bars += 1
        if d > 0:
            self.hi = close if self.hi is None else max(self.hi, close)
        if d < 0:
            self.lo = close if self.lo is None else min(self.lo, close)

        exit_now = False
        if d > 0:
            trail = r.trail > 0 and (self.hi - close) / self.hi >= r.trail
            exit_now = ((r.use_momentum_exit and bar["mom_exit_long"]) or bar["climax_exit_long"]
                        or trail or (r.bars_exit_max and self.bars >= r.bars_exit_max))
        elif d < 0:
            trail = r.trail > 0 and (close - self.lo) / self.lo >= r.trail
            exit_now = ((r.use_momentum_exit and bar["mom_exit_short"]) or bar["climax_exit_short"]
                        or trail or (r.bars_exit_max and self.bars >= r.bars_exit_max))

        long_cond, short_cond = bool(bar["long_cond"]), bool(bar["short_cond"]) and allow_shorts
        closing = exit_now or (d < 0 and long_cond) or (d > 0 and short_cond)
        actions = [("close",)] if (d and closing) else []
        if long_cond:
            if closing or d <= 0:
                actions.append(("open", 1))
            elif self.entries < r.max_entries:
                actions.append(("add", 1))
        elif short_cond:
            if closing or d >= 0:
                actions.append(("open", -1))
            elif self.entries < r.max_entries:
                actions.append(("add", -1))
        return actions

    def after_fill(self, action: tuple, fill: float | None = None) -> None:
        if action[0] == "open":
            self.dir, self.entries, self.bars, self.be_hit = action[1], 1, 0, False
            self.hi = self.lo = None
        elif action[0] == "add":
            self.entries += 1
        elif action[0] == "close":
            self.dir, self.entries, self.bars, self.be_hit = 0, 0, 0, False
            self.hi = self.lo = None

    def protection(self, contracts: float, avg: float, close: float) -> tuple[float | None, float | None]:
        """Stop and take-profit prices for the current position."""
        if not contracts or not avg:
            return None, None
        r = self.risk
        if contracts > 0:
            profit = close / avg - 1
            if profit >= r.be:
                self.be_hit = True
            stop = avg if (profit >= r.be or (r.be_sticky and self.be_hit)) else avg * (1 - r.sl)
            return stop, avg * (1 + r.tp)
        profit = 1 - close / avg
        if profit >= r.be:
            self.be_hit = True
        stop = avg if (profit >= r.be or (r.be_sticky and self.be_hit)) else avg * (1 + r.sl)
        return stop, avg * (1 - r.tp)


def entry_size(cfg: Settings, equity: float, price: float, current: float, integer: bool) -> float:
    """Contracts for one entry, capped so the whole position stays within max_contracts."""
    if cfg.sizing == "pct_equity":
        n = cfg.pct_equity / 100 * cfg.leverage * equity / (price * cfg.contract_size)
    elif cfg.sizing == "usd":
        n = cfg.order_usd / (price * cfg.contract_size)
    else:
        n = float(cfg.contracts)
    n = min(n, cfg.max_contracts - abs(current))
    return math.floor(n) if integer else max(n, 0.0)


def execute(broker, manager, actions: list[tuple], price: float, cfg: Settings,
            ts: int | None = None, log=lambda *a: None) -> None:
    integer = getattr(broker, "integer_contracts", False)
    for action in actions:
        pos = broker.position()["contracts"]
        if action[0] == "close":
            if pos:
                side = "sell" if pos > 0 else "buy"
                broker.cancel_stop()
                fill = broker.market(side, abs(pos), price, ts, "signal")
                log("Close", f"{side.upper()} {abs(pos):g} contracts @ {fill:,.4f}", "info")
            manager.after_fill(action)
            continue
        direction = action[1]
        n = entry_size(cfg, broker.equity(), price, pos, integer)
        if n <= 0:
            log("Skip", f"{action[0]} {'long' if direction > 0 else 'short'}: size rounds to 0 "
                        f"or MAX_CONTRACTS={cfg.max_contracts} reached", "error")
            continue
        side = "buy" if direction > 0 else "sell"
        fill = broker.market(side, n, price, ts, "signal")
        manager.after_fill(action, fill)
        label = "Open" if action[0] == "open" else f"Add #{manager.entries}"
        log(label, f"{'LONG' if direction > 0 else 'SHORT'} {n:g} contracts @ {fill:,.4f}", "success")


def protect(broker, manager, close: float, log=lambda *a: None) -> None:
    """Place or update the stop/TP for whatever position is open now."""
    pos = broker.position()
    if not pos["contracts"]:
        broker.cancel_stop()
        return
    stop, tp = manager.protection(pos["contracts"], pos["entry"], close)
    if broker.set_protection(pos["contracts"], stop, tp):
        log("Stop", f"Stop {stop:,.4f}" + (f" · take-profit {tp:,.4f}" if tp else ""), "info")
