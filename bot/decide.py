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

    def on_bar(self, bar: dict, contracts: float, allow_shorts: bool = True, avg: float | None = None) -> list[tuple]:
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

    @property
    def initial_sl(self) -> float:
        return self.risk.sl

    first_qty = None  # Pine sizing: every entry uses the normal size

    def after_fill(self, action: tuple, fill: float | None = None, qty: float | None = None) -> None:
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


def entry_size(cfg: Settings, equity: float, price: float, current: float, integer: bool,
               action: tuple = ("open", 1), manager=None) -> float:
    """Contracts for one entry or add.

    Caps, in order: the add's own limit from the manager (keeps the position in
    profit at its stop), MAX_LEVERAGE x equity in total notional, MAX_CONTRACTS.
    """
    cs = cfg.contract_size
    first = getattr(manager, "first_qty", None)
    if action[0] == "add" and len(action) > 3 and action[3]:
        n = action[3]  # buy back contracts trimmed on a climax candle
    elif action[0] == "add" and first:
        n = first * cfg.add_mult
    elif cfg.sizing == "pct_equity":
        n = cfg.pct_equity / 100 * cfg.leverage * equity / (price * cs)
    elif cfg.sizing == "usd":
        n = cfg.order_usd / (price * cs)
    elif cfg.sizing == "risk":
        sl = getattr(manager, "initial_sl", None) or 0.10
        n = cfg.risk_pct / 100 * equity / (price * sl * cs)
    else:
        n = float(cfg.contracts)
    if len(action) > 2 and action[2] is not None:
        n = min(n, action[2])
    n = min(n, cfg.max_leverage * equity / (price * cs) - abs(current), cfg.max_contracts - abs(current))
    return math.floor(n + 1e-9) if integer else max(n, 0.0)


def ladder_plan(cfg: Settings, equity: float, levels: list[tuple], stop: float, current: float,
                integer: bool, manager=None) -> list[float]:
    """Contracts per ladder level, weights 1-2-4-8...

    Total size: with SIZING=risk, a full fill that then hits the stop loses RISK_PCT of
    equity (the full-fill average is the worst case). Other sizing modes treat their
    normal entry size as the ladder total. Capped by MAX_LEVERAGE / MAX_CONTRACTS at the
    full-fill average. With whole contracts the first level gets at least one."""
    cs = cfg.contract_size
    w = sum(wt for _, wt in levels)
    avg = sum(px * wt for px, wt in levels) / w
    if cfg.sizing == "risk":
        total = cfg.risk_pct / 100 * equity / (abs(avg - stop) * cs)
    else:
        total = entry_size(cfg, equity, avg, current, False, ("open", 1), manager)
    total = min(total, cfg.max_leverage * equity / (avg * cs) - abs(current), cfg.max_contracts - abs(current))
    if total <= 0:
        return [0.0] * len(levels)
    raw = [total * wt / w for _, wt in levels]
    if not integer:
        return raw
    n_total = math.floor(total + 1e-9)
    if n_total < 1:
        return [0] * len(levels)
    out = [math.floor(x) for x in raw]
    # Largest remainder for what's left, then make sure the market level gets one.
    for i in sorted(range(len(raw)), key=lambda i: raw[i] - out[i], reverse=True)[: n_total - sum(out)]:
        out[i] += 1
    if out[0] == 0:
        j = max(range(len(out)), key=lambda i: out[i])
        out[j] -= 1
        out[0] = 1
    return out


def execute(broker, manager, actions: list[tuple], price: float, cfg: Settings,
            ts: int | None = None, log=lambda *a: None) -> None:
    integer = getattr(broker, "integer_contracts", False)
    for action in actions:
        pos = broker.position()["contracts"]
        if action[0] == "cancel_ladder":
            if broker.cancel_limits():
                log("Ladder", "Unfilled ladder bids cancelled", "info")
            continue
        if action[0] == "ladder":
            direction, levels, stop = action[1], action[2], action[3]
            sizes = ladder_plan(cfg, broker.equity(), levels, stop, pos, integer, manager)
            if not sizes[0]:
                log("Skip", "ladder: size rounds to 0 contracts (account too small, MAX_LEVERAGE "
                            "or MAX_CONTRACTS)", "info")
                continue
            side = "buy" if direction > 0 else "sell"
            fill = broker.market(side, sizes[0], price, ts, "signal")
            for (px, _), n in zip(levels[1:], sizes[1:]):
                if n > 0:
                    broker.place_limit(side, n, px)
            manager.after_fill(action, fill, sizes[0])
            bids = ", ".join(f"{n:g} @ {px:,.4f}" for (px, _), n in zip(levels[1:], sizes[1:]) if n > 0)
            log("Open", f"{'LONG' if direction > 0 else 'SHORT'} ladder: {sizes[0]:g} @ {fill:,.4f}"
                        + (f", bids {bids}" if bids else "") + f", stop {stop:,.4f}", "success")
            continue
        if action[0] == "reduce":
            if pos:
                n = abs(pos) * action[1]
                n = math.floor(n) if integer else n
                if integer and n < 1 <= abs(pos) - 1:
                    n = 1
                if n > 0:
                    side = "sell" if pos > 0 else "buy"
                    fill = broker.market(side, n, price, ts, "take-profit")
                    log("Profit", f"Took profit on {n:g} of {abs(pos):g} contracts @ {fill:,.4f}; "
                                  f"the rest rides with the stop locked in profit", "success")
            continue
        if action[0] == "close":
            broker.cancel_limits()
            if pos:
                side = "sell" if pos > 0 else "buy"
                broker.cancel_stop()
                fill = broker.market(side, abs(pos), price, ts, "signal")
                log("Close", f"{side.upper()} {abs(pos):g} contracts @ {fill:,.4f}", "info")
            manager.after_fill(action)
            continue
        direction = action[1]
        n = entry_size(cfg, broker.equity(), price, pos, integer, action, manager)
        if n <= 0:
            log("Skip", f"{action[0]} {'long' if direction > 0 else 'short'}: size rounds to 0 contracts "
                        f"(profit-lock limit, MAX_LEVERAGE or MAX_CONTRACTS)", "info")
            continue
        side = "buy" if direction > 0 else "sell"
        fill = broker.market(side, n, price, ts, "signal")
        manager.after_fill(action, fill, n)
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
