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
from .decide import execute, protect
from .notify import Telegram, wrap_log
from .sentiment import cached, describe, fear_greed
from . import events, orderflow, reference
from .strategy import get_strategy


class Engine:
    def __init__(self, cfg: Settings, log=lambda action, details, status="info": None, label: str = ""):
        self.cfg = cfg
        self.label = label
        tag = f"{label} " if label else ""
        self.telegram = Telegram(cfg.telegram_token, cfg.telegram_chat_id,
                                 prefix=f"[{tag}{cfg.mode.upper()} {cfg.data_symbol}] ")
        base_log = (lambda a, d, st="info": log(a, f"[{label}] {d}", st)) if label else log
        self.log = wrap_log(base_log, self.telegram, lambda: describe(cached()))
        self.strategy = get_strategy(cfg.strategy)
        self.state = self._load()
        self.data_ex = make_exchange(cfg)
        if cfg.live:
            self.broker = CoinbaseFutures(cfg, make_exchange(cfg, with_keys=True), self.state.get("live"))
        else:
            self.broker = PaperAccount(cfg, self.state.get("paper"))
            self.broker.integer_contracts = cfg.sizing != "pct_equity"  # trade like the live account
        self.manager = self.strategy.make_manager(self.state.get("manager"))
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
                same_market = (state.get("strategy"), state.get("timeframe"), state.get("symbol")) == \
                    (self.cfg.strategy, self.cfg.timeframe, self.cfg.trade_symbol)
                if same_market:
                    return state
                # Different coin/strategy: start a fresh paper account and signal memory.
                return {}
            except (OSError, ValueError):
                pass
        return {}

    def _save(self) -> None:
        self.state.update(strategy=self.cfg.strategy, timeframe=self.cfg.timeframe, symbol=self.cfg.trade_symbol,
                          manager=self.manager.to_state())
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
                self.manager.after_fill(("close",))
                self.log("Close", f"Manual close {side.upper()} {abs(pos):g} @ {fill:,.2f}", "info")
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
        fear_greed()  # refresh the display-only sentiment reading (cached 1h)
        reference.refresh(self.data_ex, self.cfg.data_symbol, list(self.cfg.ref_timeframes))  # display only
        if (self.cfg.event_alerts or self.cfg.event_pause) and not self.label:  # heads-up once per event, main bot only
            for e in events.heads_up(self.cfg.event_before_h):
                plan = (f"New entries paused from {self.cfg.event_before_h:g}h before to {self.cfg.event_after_h:g}h after. "
                        f"Open trades and their stops are not touched." if self.cfg.event_pause
                        else "Expect a bigger move than usual (Fed candles average ~60% wider). The bot keeps trading normally.")
                self.log("Event", f"🗓️ {e['title']} at {e['time_utc']}. {plan}")
        if self.cfg.orderflow:
            coin = self.cfg.data_symbol.split("/")[0]
            orderflow.refresh(coin)  # display + alerts only; also records hourly history
            if not self.label:  # one alert per coin, from the main bot only
                for msg in orderflow.new_alerts(coin):
                    self.log("Order flow", msg)
        last = df.iloc[-1]
        last_ts = int(last["ts"])
        if last_ts <= self.state.get("last_ts", 0):
            # Between candles: keep the stop sized to the position (ladder bids may have
            # filled) and drop resting bids if the position was stopped out.
            if self.cfg.live:
                if self.broker.position()["contracts"] == 0:
                    self.broker.cancel_limits()
                protect(self.broker, self.manager, float(last["close"]), self.log)
                self._save()
            return

        price = float(last["close"])
        new_bars = df[df["ts"] > self.state.get("last_ts", 0)].to_dict("records")
        if not self.cfg.live:
            # Paper: apply stop/take-profit for candles since the last check.
            for bar in new_bars:
                for f in self.broker.check_limits(bar):
                    self.log("Ladder", f"Paper bid filled: {f['contracts']:g} @ {f['fill']:,.4f}", "success")
                hit = self.broker.check_exits(bar)
                if hit:
                    self.manager.after_fill(("close",))
                    self.log("Exit", f"Paper {hit} @ {self.broker.trades[-1]['exit']:,.2f}",
                             "error" if hit == "stop" else "success")
                self.broker.accrue_funding(TIMEFRAME_MS[self.cfg.timeframe] / 3_600_000)
            self.broker.mark(price)
        else:
            self._live_take_profit(new_bars, price)

        pos = self.broker.position()["contracts"]
        if pos == 0:
            self.broker.cancel_stop()  # clear a stop left over from a stopped-out trade
            self.broker.cancel_limits()

        if self._daily_loss_hit():
            if pos:
                execute(self.broker, self.manager, [("close",)], price, self.cfg, last_ts, self.log)
            self.state["last_ts"] = last_ts
            self._save()
            return

        sig = self.strategy.compute(df).iloc[-1].to_dict()
        actions = self.manager.on_bar(sig, pos, self.cfg.allow_shorts, self.broker.position()["entry"])
        if self._drawdown_hit():
            # Kill switch: keep managing exits, but no new trades or adds until resumed.
            actions = [a for a in actions if a[0] in ("close", "reduce", "cancel_ladder")]
        event = events.active(self.cfg.event_before_h, self.cfg.event_after_h) if self.cfg.event_pause else None
        if event:
            # Big scheduled US event: skip new entries and adds only. Exits, stops and resting orders stay.
            skipped = [a for a in actions if a[0] not in ("close", "reduce", "cancel_ladder")]
            if skipped:
                self.log("Event", f"Skipped {', '.join(a[0] for a in skipped)}: {event['title']} at {event['time_utc']}")
            actions = [a for a in actions if a[0] in ("close", "reduce", "cancel_ladder")]
        if actions:
            execute(self.broker, self.manager, actions, price, self.cfg, last_ts, self.log)
        protect(self.broker, self.manager, price, self.log)
        self.state.update(last_ts=last_ts, last_signal={
            "candle": datetime.fromtimestamp(last_ts / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "close": price,
            "signal": "LONG" if sig["long_cond"] else "SHORT" if sig["short_cond"] else "none",
            "volume_spike": bool(sig["vol_spike"]),
            "ema": round(float(sig["ema"]), 2),
            "actions": [a[0] for a in actions]})
        self._save()

    def _live_take_profit(self, bars: list, price: float) -> None:
        """Coinbase holds the stop; the far-away take-profit is checked here on closed candles."""
        tp = getattr(self.broker, "tp", None)
        pos = self.broker.position()["contracts"]
        if not (tp and pos and bars):
            return
        hit = any(b["high"] >= tp for b in bars) if pos > 0 else any(b["low"] <= tp for b in bars)
        if hit:
            self.log("Exit", f"Take-profit {tp:,.2f} reached", "success")
            execute(self.broker, self.manager, [("close",)], price, self.cfg, None, self.log)

    def _drawdown_hit(self) -> bool:
        if not self.cfg.max_drawdown_pct:
            return False
        equity = self.broker.equity()
        peak = max(self.state.get("peak_equity") or equity, equity)
        self.state["peak_equity"] = peak
        if not self.state.get("killed") and equity < peak * (1 - self.cfg.max_drawdown_pct / 100):
            self.state["killed"] = True
            self.log("Risk", f"Kill switch: equity ${equity:,.2f} is {(1 - equity / peak) * 100:.1f}% below its peak "
                             f"${peak:,.2f}. No new trades until you press Resume; open positions keep their stops.",
                     "error")
        return bool(self.state.get("killed"))

    def resume(self) -> None:
        """Clear the kill switch and restart the drawdown count from today's equity."""
        self.state.update(killed=False, peak_equity=self.broker.equity())
        self._save()
        self.log("Risk", "Kill switch reset; new trades allowed again", "success")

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
            "label": self.label,
            "strategy": self.cfg.strategy + (f" ({self.cfg.entry_mode} entry, one entry, sells 1/3 at +8% and +16%, "
                                             f"{self.cfg.tp_stop * 100:g}% stop, {self.cfg.isolated_leverage:g}x isolated)"
                                             if self.cfg.strategy == "swing_tp" else "") + (f" ({self.cfg.entry_mode} entry"
                                             + (f", {self.cfg.ladder_levels}-bid ladder {self.cfg.ladder_depth * 100:g}% deep" if self.cfg.ladder else "")
                                             + ")" if self.cfg.strategy == "swing_retest" else ""),
            "timeframe": self.cfg.timeframe,
            "data_symbol": self.cfg.data_symbol,
            "trade_symbol": self.cfg.trade_symbol,
            "sizing": {
                "pct_equity": f"{self.cfg.pct_equity:g}% equity x{self.cfg.leverage:g} per entry",
                "usd": f"${self.cfg.order_usd:,.0f} per entry",
                "risk": f"first entry risks {self.cfg.risk_pct:g}% at its stop, adds x{self.cfg.add_mult:g}",
            }.get(self.cfg.sizing, f"{self.cfg.contracts} contract(s) per entry")
                + f" · max {self.cfg.max_leverage:g}x leverage",
            "entries": self.manager.entries,
            "max_entries": getattr(getattr(self.manager, "p", None), "max_entries", None)
                           or self.strategy.risk.max_entries,
            "allow_shorts": self.cfg.allow_shorts,
            "max_daily_loss": self.cfg.max_daily_loss,
            "halted_today": bool(self.state.get("halted")),
            "killed": bool(self.state.get("killed")),
            "max_drawdown_pct": self.cfg.max_drawdown_pct,
            "peak_equity": self.state.get("peak_equity"),
            "telegram": self.telegram.enabled,
            "fear_greed": cached(),
            "events": {"pause": self.cfg.event_pause, "alerts": self.cfg.event_alerts, "before_h": self.cfg.event_before_h, "after_h": self.cfg.event_after_h,
                       "active": events.active(self.cfg.event_before_h, self.cfg.event_after_h, evts=events._cache["events"] or [])
                       if self.cfg.event_pause else None,
                       "upcoming": events.upcoming(3, evts=events._cache["events"] or [])},
            "orderflow": orderflow.cached(self.cfg.data_symbol.split("/")[0]) if self.cfg.orderflow else None,
            "reference": reference.rows(self.cfg.data_symbol, list(self.cfg.ref_timeframes)),
            "last_signal": self.state.get("last_signal"),
            "last_error": self.last_error,
            "trades": self.broker.trades[-20:][::-1] if isinstance(self.broker, PaperAccount) else [],
        }
