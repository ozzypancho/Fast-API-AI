"""The live trading loop. Runs inside the FastAPI process: no TradingView, no webhooks.

Once per closed candle it fetches candles from Coinbase, runs the strategy,
compares the signal with the real position, and places or closes orders.
"""
import asyncio
import json
import os
import time
from datetime import datetime, timezone

from .broker import CoinbaseFutures, PaperAccount
from .config import Settings
from .data import TIMEFRAME_MS, fetch_recent, make_exchange
from .decide import Decider, execute
from .strategy import get_strategy


class Engine:
    def __init__(self, cfg: Settings, log=lambda action, details, status="info": None):
        self.cfg = cfg
        self.log = log
        self.strategy = get_strategy(cfg.strategy)
        self.state = self._load()
        self.data_ex = make_exchange(cfg)
        if cfg.live:
            self.broker = CoinbaseFutures(cfg, make_exchange(cfg, with_keys=True), self.state.get("live"))
        else:
            self.broker = PaperAccount(cfg, self.state.get("paper"))
        self.decider = Decider(cfg, self.state.get("last_target"))
        self.task: asyncio.Task | None = None
        self.lock = asyncio.Lock()
        self.last_error: str | None = None

    # --- persistence -------------------------------------------------------

    def _load(self) -> dict:
        if os.path.exists(self.cfg.state_file):
            try:
                with open(self.cfg.state_file) as f:
                    state = json.load(f)
                # Signal memory only carries over for the same strategy/timeframe.
                if state.get("strategy") == self.cfg.strategy and state.get("timeframe") == self.cfg.timeframe:
                    return state
                return {"paper": state.get("paper")}
            except (OSError, ValueError):
                pass
        return {}

    def _save(self) -> None:
        self.state.update(strategy=self.cfg.strategy, timeframe=self.cfg.timeframe,
                          last_target=self.decider.last_target)
        self.state["live" if self.cfg.live else "paper"] = self.broker.to_state()
        tmp = self.cfg.state_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.cfg.state_file)

    # --- control -----------------------------------------------------------

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def start(self) -> None:
        if not self.running:
            self.task = asyncio.create_task(self._loop())
            self.log("Bot", f"Started ({self.cfg.mode.upper()}, {self.cfg.strategy}, {self.cfg.timeframe})", "success")

    async def stop(self) -> None:
        if self.running:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.log("Bot", "Stopped. Open positions and stop orders are left in place.", "info")

    async def flatten(self) -> None:
        """Close the position, cancel the stop and stop the loop."""
        await self.stop()
        async with self.lock:
            pos = (await asyncio.to_thread(self.broker.position))["contracts"]
            await asyncio.to_thread(self.broker.cancel_stop)
            if pos:
                price = await asyncio.to_thread(self._price)
                side = "sell" if pos > 0 else "buy"
                fill = await asyncio.to_thread(self.broker.market, side, abs(pos), price, None, "manual")
                self.log("Close", f"Manual close {side.upper()} {abs(pos)} @ {fill:,.2f}", "info")
            self._save()

    def _price(self) -> float:
        return float(self.data_ex.fetch_ticker(self.cfg.data_symbol)["last"])

    # --- loop --------------------------------------------------------------

    async def _loop(self) -> None:
        tf = TIMEFRAME_MS[self.cfg.timeframe]
        while True:
            try:
                async with self.lock:
                    await asyncio.to_thread(self.tick)
                self.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as e:  # keep running; surface the error on the dashboard
                self.last_error = f"{type(e).__name__}: {e}"
                self.log("Error", self.last_error, "error")
            # Wake shortly after the next candle closes (and at least every 5 min to retry errors).
            now = int(time.time() * 1000)
            next_close = (now // tf + 1) * tf + 10_000
            await asyncio.sleep(min((next_close - now) / 1000, 300))

    def tick(self) -> None:
        df = fetch_recent(self.data_ex, self.cfg.data_symbol, self.cfg.timeframe,
                          bars=self.strategy.warmup + 50)
        if len(df) <= self.strategy.warmup:
            raise RuntimeError(f"Only {len(df)} candles available, need > {self.strategy.warmup}")
        last = df.iloc[-1]
        last_ts = int(last["ts"])
        if last_ts <= self.state.get("last_ts", 0):
            return  # this candle was already handled

        price = float(last["close"])
        if not self.cfg.live:
            # Paper: apply stops for candles since the last check, then mark to market.
            for bar in df[df["ts"] > self.state.get("last_ts", 0)].to_dict("records"):
                if self.broker.check_stop(bar):
                    self.log("Stop", f"Paper stop hit @ {self.broker.trades[-1]['exit']:,.2f}", "error")
            self.broker.mark(price)

        pos = self.broker.position()["contracts"]
        if pos == 0:
            self.broker.cancel_stop()  # clear a stop left over from a stopped-out trade

        if self._daily_loss_hit():
            if pos:
                execute(self.broker, [("close",)], price, None, self.cfg, last_ts, self.log)
            self.state["last_ts"] = last_ts
            self._save()
            return

        sig = self.strategy.compute(df).iloc[-1]
        target, stop = int(sig["target"]), float(sig["stop"])
        actions = self.decider.step(target, pos)
        self.state.update(last_ts=last_ts, last_signal={
            "candle": datetime.fromtimestamp(last_ts / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "target": target, "close": price, "stop": None if stop != stop else round(stop, 2),
            "actions": [a[0] for a in actions]})
        if actions:
            execute(self.broker, actions, price, stop, self.cfg, last_ts, self.log)
        self._save()

    def _daily_loss_hit(self) -> bool:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        equity = self.broker.equity()
        if self.state.get("day") != today:
            self.state.update(day=today, day_start_equity=equity, halted=False)
        if self.state.get("halted"):
            return True
        if equity < self.state["day_start_equity"] - self.cfg.max_daily_loss:
            self.state["halted"] = True
            self.log("Risk", f"Daily loss limit ${self.cfg.max_daily_loss:.0f} hit; flat until tomorrow (UTC)", "error")
            return True
        return False

    # --- dashboard ---------------------------------------------------------

    def status(self) -> dict:
        return {
            "running": self.running,
            "mode": self.cfg.mode,
            "strategy": self.cfg.strategy,
            "timeframe": self.cfg.timeframe,
            "data_symbol": self.cfg.data_symbol,
            "trade_symbol": self.cfg.trade_symbol,
            "contracts": self.cfg.contracts,
            "allow_shorts": self.cfg.allow_shorts,
            "max_daily_loss": self.cfg.max_daily_loss,
            "halted_today": bool(self.state.get("halted")),
            "last_signal": self.state.get("last_signal"),
            "last_error": self.last_error,
            "trades": self.broker.trades[-20:][::-1] if isinstance(self.broker, PaperAccount) else [],
        }
