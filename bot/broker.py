"""Order execution: a simulated paper account and the live Coinbase futures account.

Both expose the same methods so the engine does not care which one it drives:
    equity() -> float                     account value in USD
    position() -> dict                    {"contracts": signed int, "entry": float, "upnl": float}
    market(side, contracts, price) -> float   fill price
    set_protection(contracts, stop, tp) -> bool   place/replace stop + TP; True if changed
    cancel_stop()
    place_limit(side, contracts, price)   resting bid/offer (entry ladder)
    cancel_limits() -> int                cancel all resting entry orders; returns how many
    open_limits() -> int                  how many entry orders are still resting
"""
import time
import uuid

from .config import Settings


class PaperAccount:
    """Simulated futures account. Used for paper trading and for backtests.
    Allows fractional contracts so backtests can match TradingView's sizing."""

    integer_contracts = False

    def __init__(self, cfg: Settings, state: dict | None = None):
        self.cfg = cfg
        s = state or {}
        self.balance = s.get("balance", cfg.paper_starting_balance)
        self.contracts = s.get("contracts", 0)
        self.entry = s.get("entry", 0.0)
        self.stop = s.get("stop")
        self.tp = s.get("tp")
        self.trades = s.get("trades", [])
        self.last_price = s.get("last_price", 0.0)
        self.limits = s.get("limits", [])  # resting entry orders: {"side", "contracts", "price"}

    def to_state(self) -> dict:
        return {"balance": self.balance, "contracts": self.contracts, "entry": self.entry,
                "stop": self.stop, "tp": self.tp, "trades": self.trades[-500:], "last_price": self.last_price,
                "limits": self.limits}

    def _btc(self, contracts: int) -> float:
        return abs(contracts) * self.cfg.contract_size

    def equity(self) -> float:
        upnl = (self.last_price - self.entry) * self.contracts * self.cfg.contract_size if self.contracts else 0
        return self.balance + upnl

    def position(self) -> dict:
        upnl = (self.last_price - self.entry) * self.contracts * self.cfg.contract_size if self.contracts else 0.0
        return {"contracts": self.contracts, "entry": self.entry, "upnl": upnl}

    def mark(self, price: float) -> None:
        self.last_price = price

    def liquidation_price(self) -> float | None:
        """Price where equity falls to the maintenance margin (cross margin: the whole balance
        backs the position). Solves balance + (P - E) Q = mm |Q| P for P."""
        if not self.contracts or not self.cfg.maint_margin_pct:
            return None
        q = self.contracts * self.cfg.contract_size
        mm = self.cfg.maint_margin_pct / 100
        if self.cfg.isolated_leverage:
            # Isolated margin: only notional / leverage backs the position.
            move = 1 / self.cfg.isolated_leverage - mm
            return self.entry * (1 - move) if q > 0 else self.entry * (1 + move)
        p = (self.entry * q - self.balance) / (q - mm * abs(q))
        return p if p > 0 else None

    def leverage(self) -> float:
        eq = self.equity()
        return self._btc(self.contracts) * self.last_price / eq if self.contracts and eq > 0 else 0.0

    def accrue_funding(self, hours: float) -> float:
        """Charge perpetual-futures funding for holding the position this long.
        Longs pay FUNDING_LONG_APR % a year of notional, shorts pay FUNDING_SHORT_APR
        (negative = shorts receive). Returns the amount charged."""
        if not self.contracts or not self.last_price:
            return 0.0
        apr = self.cfg.funding_long_apr if self.contracts > 0 else self.cfg.funding_short_apr
        cost = self._btc(self.contracts) * self.last_price * apr / 100 * hours / 8760
        self.balance -= cost
        self.funding_paid = getattr(self, "funding_paid", 0.0) + cost
        return cost

    def market(self, side: str, contracts: int, price: float, ts: int | None = None, reason: str = "") -> float:
        slip = self.cfg.slippage_pct / 100
        fill = price * (1 + slip) if side == "buy" else price * (1 - slip)
        self._fill(side, contracts, fill, ts, reason)
        return fill

    def _fill(self, side: str, contracts: int, fill: float, ts, reason: str, maker: bool = False) -> None:
        delta = contracts if side == "buy" else -contracts
        fee = self._btc(contracts) * fill * (self.cfg.maker_fee_pct if maker else self.cfg.fee_pct) / 100
        self.balance -= fee
        if self.contracts and (self.contracts > 0) != (delta > 0):
            # Reducing/closing: realize PnL on the closed part.
            closed = min(abs(delta), abs(self.contracts))
            sign = 1 if self.contracts > 0 else -1
            pnl = (fill - self.entry) * sign * closed * self.cfg.contract_size
            self.balance += pnl
            self.trades.append({"ts": ts or int(time.time() * 1000), "side": "long" if sign > 0 else "short",
                                "entry": self.entry, "exit": fill, "contracts": closed,
                                "pnl": round(pnl - fee, 2), "reason": reason})
            self.contracts += delta
            if abs(self.contracts) < 1e-12:
                self.contracts, self.entry, self.stop, self.tp = 0, 0.0, None, None
        else:
            new = self.contracts + delta
            self.entry = (self.entry * abs(self.contracts) + fill * abs(delta)) / abs(new)
            self.contracts = new
        self.last_price = fill

    def set_protection(self, contracts: float, stop: float, tp: float) -> bool:
        changed = (stop, tp) != (self.stop, self.tp)
        self.stop, self.tp = stop, tp
        return changed

    def cancel_stop(self) -> None:
        self.stop = self.tp = None

    def place_limit(self, side: str, contracts: float, price: float) -> None:
        self.limits.append({"side": side, "contracts": contracts, "price": price})

    def cancel_limits(self) -> int:
        n, self.limits = len(self.limits), []
        return n

    def open_limits(self) -> int:
        return len(self.limits)

    def check_limits(self, bar: dict) -> list[dict]:
        """Fill resting entry orders the candle traded through (at the open if it gapped past)."""
        filled = []
        for o in list(self.limits):
            if o["side"] == "buy" and bar["low"] <= o["price"]:
                px = min(o["price"], bar["open"])
            elif o["side"] == "sell" and bar["high"] >= o["price"]:
                px = max(o["price"], bar["open"])
            else:
                continue
            self._fill(o["side"], o["contracts"], px, bar["ts"], "ladder", maker=True)
            self.limits.remove(o)
            filled.append(o | {"fill": px})
        return filled

    def check_exits(self, bar: dict) -> str | None:
        """Fill the stop or take-profit if this candle traded through it.
        If both are touched in one candle, the stop is assumed first (conservative)."""
        if not self.contracts:
            return None
        long = self.contracts > 0
        side, n = ("sell" if long else "buy"), abs(self.contracts)
        liq = self.liquidation_price()
        if liq is not None:
            touched = bar["low"] <= liq if long else bar["high"] >= liq
            gapped = bar["open"] <= liq if long else bar["open"] >= liq
            stop_first = self.stop is not None and (self.stop > liq if long else self.stop < liq)
            if touched and (gapped or not stop_first):
                price = min(liq, bar["open"]) if long else max(liq, bar["open"])
                self._fill(side, n, price, bar["ts"], "liquidation")
                self.balance -= self._btc(n) * price * self.cfg.liquidation_fee_pct / 100
                self.trades[-1]["pnl"] = round(self.trades[-1]["pnl"] - self._btc(n) * price * self.cfg.liquidation_fee_pct / 100, 2)
                return "liquidation"
        if self.stop is not None and (bar["low"] <= self.stop if long else bar["high"] >= self.stop):
            # A gap through the stop fills at the open, not the stop.
            price = min(self.stop, bar["open"]) if long else max(self.stop, bar["open"])
            self.market(side, n, price, bar["ts"], "stop")
            return "stop"
        if self.tp is not None and (bar["high"] >= self.tp if long else bar["low"] <= self.tp):
            price = max(self.tp, bar["open"]) if long else min(self.tp, bar["open"])
            self._fill(side, n, price, bar["ts"], "take-profit")  # limit order: no slippage
            return "take-profit"
        return None


class CoinbaseFutures:
    """Live Coinbase Advanced futures account (US, via Coinbase Financial Markets).

    The stop-loss is a real stop-limit order on Coinbase, so it works even if this
    app is down. The take-profit (57% away by default) is checked by the engine on
    each closed candle instead of resting on the exchange.
    """

    integer_contracts = True

    def __init__(self, cfg: Settings, exchange, state: dict | None = None):
        self.cfg = cfg
        self.ex = exchange
        market = exchange.load_markets()[cfg.trade_symbol]
        if float(market.get("contractSize") or 0) != cfg.contract_size:
            raise ValueError(f"{cfg.trade_symbol} contract size is {market.get('contractSize')} on Coinbase, "
                             f"bot assumes {cfg.contract_size}: set CONTRACT_SIZE")
        s = state or {}
        self.stop_order_id = s.get("stop_order_id")
        self.stop = s.get("stop")
        self.stop_contracts = s.get("stop_contracts")
        self.tp = s.get("tp")
        self.limit_ids = s.get("limit_ids", [])

    def to_state(self) -> dict:
        return {"stop_order_id": self.stop_order_id, "stop": self.stop,
                "stop_contracts": self.stop_contracts, "tp": self.tp, "limit_ids": self.limit_ids}

    def place_limit(self, side: str, contracts: float, price: float) -> None:
        order = self.ex.create_order(self.cfg.trade_symbol, "limit", side, int(contracts),
                                     float(self.ex.price_to_precision(self.cfg.trade_symbol, price)),
                                     params={"clientOrderId": f"ladder-{uuid.uuid4().hex[:20]}"})
        self.limit_ids.append(order["id"])

    def open_limits(self) -> int:
        still = []
        for oid in self.limit_ids:
            try:
                if self.ex.fetch_order(oid, self.cfg.trade_symbol).get("status") == "open":
                    still.append(oid)
            except Exception:
                still.append(oid)  # unknown: keep tracking so it gets cancelled
        self.limit_ids = still
        return len(still)

    def cancel_limits(self) -> int:
        n = 0
        for oid in self.limit_ids:
            try:
                self.ex.cancel_order(oid, self.cfg.trade_symbol)
                n += 1
            except Exception:
                pass  # already filled or cancelled
        self.limit_ids = []
        return n

    def equity(self) -> float:
        res = self.ex.v3PrivateGetBrokerageCfmBalanceSummary()
        summary = res.get("balance_summary", {})
        return float(summary.get("total_usd_balance", {}).get("value", 0))

    def position(self) -> dict:
        for p in self.ex.fetch_positions([self.cfg.trade_symbol]):
            n = int(p.get("contracts") or 0)
            if n:
                sign = -1 if p.get("side") == "short" else 1
                return {"contracts": sign * n, "entry": p.get("entryPrice") or 0.0,
                        "upnl": p.get("unrealizedPnl") or 0.0}
        return {"contracts": 0, "entry": 0.0, "upnl": 0.0}

    def mark(self, price: float) -> None:
        pass

    def market(self, side: str, contracts: float, price: float, ts=None, reason: str = "") -> float:
        contracts = int(contracts)
        if contracts > self.cfg.max_contracts:
            raise ValueError(f"Order of {contracts} contracts exceeds MAX_CONTRACTS={self.cfg.max_contracts}")
        # For Coinbase futures the order size is a number of contracts.
        order = self.ex.create_order(self.cfg.trade_symbol, "market", side, contracts,
                                     params={"clientOrderId": f"bot-{uuid.uuid4().hex[:20]}"})
        return float(order.get("average") or order.get("price") or price)

    def set_protection(self, contracts: float, stop: float, tp: float) -> bool:
        self.tp = tp
        n = abs(int(contracts))
        stop = float(self.ex.price_to_precision(self.cfg.trade_symbol, stop))
        if self.stop_order_id and stop == self.stop and n == self.stop_contracts:
            return False  # unchanged: leave the resting order alone
        self.cancel_stop()
        side = "sell" if contracts > 0 else "buy"
        slip = self.cfg.stop_limit_slippage_pct / 100
        limit = stop * (1 - slip) if side == "sell" else stop * (1 + slip)
        order = self.ex.create_order(
            self.cfg.trade_symbol, "limit", side, n, limit,
            params={"stopPrice": stop,
                    "stop_direction": "STOP_DIRECTION_STOP_DOWN" if side == "sell" else "STOP_DIRECTION_STOP_UP",
                    "clientOrderId": f"stop-{uuid.uuid4().hex[:20]}"})
        self.stop_order_id, self.stop, self.stop_contracts = order["id"], stop, n
        return True

    def cancel_stop(self) -> None:
        if self.stop_order_id:
            try:
                self.ex.cancel_order(self.stop_order_id, self.cfg.trade_symbol)
            except Exception:
                pass  # already filled or cancelled
        self.stop_order_id = self.stop = self.stop_contracts = None
