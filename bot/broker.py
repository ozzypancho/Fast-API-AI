"""Order execution: a simulated paper account and the live Coinbase futures account.

Both expose the same methods so the engine does not care which one it drives:
    equity() -> float                     account value in USD
    position() -> dict                    {"contracts": signed int, "entry": float, "upnl": float}
    market(side, contracts, price) -> float   fill price
    set_stop(pos_sign, contracts, stop)   replace the protective stop
    cancel_stop()
"""
import time
import uuid

from .config import Settings


class PaperAccount:
    """Simulated futures account. Used for paper trading and for backtests."""

    def __init__(self, cfg: Settings, state: dict | None = None):
        self.cfg = cfg
        s = state or {}
        self.balance = s.get("balance", cfg.paper_starting_balance)
        self.contracts = s.get("contracts", 0)
        self.entry = s.get("entry", 0.0)
        self.stop = s.get("stop")
        self.trades = s.get("trades", [])
        self.last_price = s.get("last_price", 0.0)

    def to_state(self) -> dict:
        return {"balance": self.balance, "contracts": self.contracts, "entry": self.entry,
                "stop": self.stop, "trades": self.trades[-500:], "last_price": self.last_price}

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

    def market(self, side: str, contracts: int, price: float, ts: int | None = None, reason: str = "") -> float:
        slip = self.cfg.slippage_pct / 100
        fill = price * (1 + slip) if side == "buy" else price * (1 - slip)
        self._fill(side, contracts, fill, ts, reason)
        return fill

    def _fill(self, side: str, contracts: int, fill: float, ts, reason: str) -> None:
        delta = contracts if side == "buy" else -contracts
        fee = self._btc(contracts) * fill * self.cfg.fee_pct / 100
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
            if self.contracts == 0:
                self.entry, self.stop = 0.0, None
        else:
            new = self.contracts + delta
            self.entry = (self.entry * abs(self.contracts) + fill * abs(delta)) / abs(new)
            self.contracts = new
        self.last_price = fill

    def set_stop(self, pos_sign: int, contracts: int, stop: float) -> None:
        self.stop = stop

    def cancel_stop(self) -> None:
        self.stop = None

    def check_stop(self, bar: dict) -> bool:
        """Fill the stop if this candle traded through it. Returns True if stopped out."""
        if not self.contracts or self.stop is None:
            return False
        if self.contracts > 0 and bar["low"] <= self.stop:
            # Gap down through the stop fills at the open, not the stop.
            price = min(self.stop, bar["open"])
            self.market("sell", self.contracts, price, bar["ts"], "stop")
            return True
        if self.contracts < 0 and bar["high"] >= self.stop:
            price = max(self.stop, bar["open"])
            self.market("buy", -self.contracts, price, bar["ts"], "stop")
            return True
        return False


class CoinbaseFutures:
    """Live Coinbase Advanced futures account (US, via Coinbase Financial Markets)."""

    def __init__(self, cfg: Settings, exchange, state: dict | None = None):
        self.cfg = cfg
        self.ex = exchange
        self.stop_order_id = (state or {}).get("stop_order_id")

    def to_state(self) -> dict:
        return {"stop_order_id": self.stop_order_id}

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

    def market(self, side: str, contracts: int, price: float, ts=None, reason: str = "") -> float:
        if contracts > self.cfg.max_contracts:
            raise ValueError(f"Order of {contracts} contracts exceeds MAX_CONTRACTS={self.cfg.max_contracts}")
        # For Coinbase futures the order size is a number of contracts.
        order = self.ex.create_order(self.cfg.trade_symbol, "market", side, contracts,
                                     params={"clientOrderId": f"bot-{uuid.uuid4().hex[:20]}"})
        return float(order.get("average") or order.get("price") or price)

    def set_stop(self, pos_sign: int, contracts: int, stop: float) -> None:
        self.cancel_stop()
        side = "sell" if pos_sign > 0 else "buy"
        slip = self.cfg.stop_limit_slippage_pct / 100
        limit = stop * (1 - slip) if side == "sell" else stop * (1 + slip)
        order = self.ex.create_order(
            self.cfg.trade_symbol, "limit", side, contracts, limit,
            params={"stopPrice": stop,
                    "stop_direction": "STOP_DIRECTION_STOP_DOWN" if side == "sell" else "STOP_DIRECTION_STOP_UP",
                    "clientOrderId": f"stop-{uuid.uuid4().hex[:20]}"})
        self.stop_order_id = order["id"]

    def cancel_stop(self) -> None:
        if self.stop_order_id:
            try:
                self.ex.cancel_order(self.stop_order_id, self.cfg.trade_symbol)
            except Exception:
                pass  # already filled or cancelled
            self.stop_order_id = None
