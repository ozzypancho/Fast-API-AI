"""Bot settings, read from environment variables (Replit Secrets)."""
import os
from dataclasses import dataclass, replace


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# Coinbase US perpetual-style futures (nano contracts): coin per contract.
CONTRACT_SIZES = {"BTC": 0.01, "ETH": 0.1, "XRP": 500.0, "SOL": 5.0, "DOGE": 5000.0, "LTC": 5.0, "ADA": 1000.0,
                  "AVAX": 10.0, "LINK": 50.0, "DOT": 100.0, "BCH": 1.0, "XLM": 5000.0, "SUI": 500.0, "HBAR": 5000.0,
                  "SHIB": 10000.0, "PEPE": 100000.0, "AAVE": 5.0, "NEAR": 500.0, "BNB": 1.0, "ZEC": 1.0}


@dataclass
class Settings:
    # "paper" simulates fills locally; "live" sends real orders to Coinbase.
    mode: str = os.getenv("BOT_MODE", "paper").lower()
    # Candles the strategy reads (Coinbase spot). For XRP: DATA_SYMBOL=XRP/USD, TRADE_SYMBOL=XRP/USD:USD.
    data_symbol: str = os.getenv("DATA_SYMBOL", "XRP/USD")
    # What gets traded: Coinbase US perpetual-style future (BTC: 0.01 BTC/contract, XRP: 500 XRP).
    trade_symbol: str = os.getenv("TRADE_SYMBOL", "XRP/USD:USD")
    timeframe: str = os.getenv("TIMEFRAME", "6h")
    # "swing_retest" (few long swing trades, adds on retests) or "vol_reaction" (the Pine port)
    strategy: str = os.getenv("STRATEGY", "swing_retest")
    # swing_retest entry: "trend", "early" (volume reversal) or "both"
    entry_mode: str = os.getenv("ENTRY_MODE", "early")
    # First entry as a 1-2-4-8 bid ladder (LADDER=on) instead of one market order.
    ladder: bool = _bool("LADDER", False)
    ladder_levels: int = int(os.getenv("LADDER_LEVELS", "4"))
    swing_stop: float = float(os.getenv("SWING_STOP_PCT", "8")) / 100  # swing strategy: max loss from average price
    orderflow: bool = os.getenv("ORDERFLOW", "true").lower() == "true"  # OKX order-flow card, hourly recording and Telegram alerts (info only)
    # Big US events (Fed, jobs, CPI). Heads-up on Telegram by default; pausing entries is opt-in because the
    # 2020-2026 backtest showed it skipped a few trades (some big XRP winners) without lowering drawdown.
    event_alerts: bool = os.getenv("EVENT_ALERTS", "true").lower() == "true"
    event_pause: bool = os.getenv("EVENT_PAUSE", "false").lower() == "true"  # no new entries around big US events
    event_before_h: float = float(os.getenv("EVENT_BEFORE_HOURS", "2"))
    event_after_h: float = float(os.getenv("EVENT_AFTER_HOURS", "3"))
    ref_timeframes: tuple = tuple(t.strip() for t in os.getenv("REF_TIMEFRAMES", "15m,1h,6h,1d").split(",") if t.strip())  # dashboard reference only
    tp_stop: float = float(os.getenv("TP_STOP_PCT", "8")) / 100        # take-profit strategy stop
    tp_bot: bool = _bool("TP_BOT", True)                               # run the take-profit strategy alongside (paper)
    ladder_depth: float = float(os.getenv("LADDER_DEPTH_PCT", "6")) / 100

    # Size of EACH entry (the strategy can add up to 6 times):
    #   "contracts":  fixed CONTRACTS per entry
    #   "pct_equity": PCT_EQUITY % of equity x LEVERAGE per entry (like the Pine script)
    #   "usd":        ORDER_USD notional per entry (like TradingView's "Default order size" in USDT)
    #   "risk":       first entry sized so hitting its stop loses RISK_PCT % of equity
    # Adds are ADD_MULT x the first entry, shrunk if needed so the whole position
    # stays in profit at the raised stop (swing_retest).
    sizing: str = os.getenv("SIZING", "risk")
    contracts: int = int(os.getenv("CONTRACTS", "3"))
    order_usd: float = float(os.getenv("ORDER_USD", "50"))
    risk_pct: float = float(os.getenv("RISK_PCT", "5"))
    add_mult: float = float(os.getenv("ADD_MULT", "1.0"))
    # Total position notional never exceeds MAX_LEVERAGE x equity.
    max_leverage: float = float(os.getenv("MAX_LEVERAGE", "3"))
    pct_equity: float = float(os.getenv("PCT_EQUITY", "2"))
    leverage: float = float(os.getenv("LEVERAGE", "1"))
    # Hard cap on the whole position, across all adds.
    max_contracts: float = float(os.getenv("MAX_CONTRACTS", "15"))
    allow_shorts: bool = _bool("ALLOW_SHORTS", True)

    # Stop the bot for the day if realized+unrealized loss since UTC midnight exceeds this (USD).
    max_daily_loss: float = float(os.getenv("MAX_DAILY_LOSS_USD", "400"))
    # Coinbase only offers stop-LIMIT orders. Once triggered the order fills at the best
    # available price down to this far past the trigger; wider = more likely to fill in a crash.
    stop_limit_slippage_pct: float = float(os.getenv("STOP_LIMIT_SLIPPAGE_PCT", "2"))

    # Costs used by paper trading and backtests.
    fee_pct: float = float(os.getenv("FEE_PCT", "0.06"))
    maker_fee_pct: float = float(os.getenv("MAKER_FEE_PCT", "0.03"))  # resting limit orders
    # Perpetual funding (paper + backtest). Coinbase doesn't publish history to the bot,
    # so this is an assumption: longs usually pay in bull markets. Conservative default:
    # longs pay 10%/yr of position value, shorts get no credit.
    funding_long_apr: float = float(os.getenv("FUNDING_LONG_APR", "10"))
    funding_short_apr: float = float(os.getenv("FUNDING_SHORT_APR", "0"))
    # Account kill switch: no new entries once equity is this far below its peak.
    maint_margin_pct: float = float(os.getenv("MAINT_MARGIN_PCT", "5"))         # paper/backtest liquidation model
    isolated_leverage: float = float(os.getenv("ISOLATED_LEVERAGE", "0"))      # backtest: isolated margin at this leverage (0 = cross)
    liquidation_fee_pct: float = float(os.getenv("LIQUIDATION_FEE_PCT", "1"))  # extra cost when liquidated
    max_drawdown_pct: float = float(os.getenv("MAX_DRAWDOWN_PCT", "30"))
    # Telegram notifications (optional; the bot never waits for a reply).
    telegram_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    telegram_chat_id: str = os.getenv("TELEGRAM_CHAT_ID", "")
    slippage_pct: float = float(os.getenv("SLIPPAGE_PCT", "0.02"))
    paper_starting_balance: float = float(os.getenv("PAPER_BALANCE", "5000"))

    # Start the trading loop automatically when the server boots.
    autostart: bool = _bool("BOT_AUTOSTART", True)

    api_key: str = os.getenv("COINBASE_API_KEY", "")
    # CDP keys are an EC private key; Replit Secrets often store newlines as "\n".
    api_secret: str = os.getenv("COINBASE_API_SECRET", "").replace("\\n", "\n")

    state_file: str = os.getenv("BOT_STATE_FILE", ".bot_state.json")

    @property
    def live(self) -> bool:
        return self.mode == "live"

    @property
    def contract_size(self) -> float:
        """Coins per futures contract. Coinbase: BTC 0.01, XRP 500. Checked against
        the exchange when trading live; set CONTRACT_SIZE for other coins."""
        if os.getenv("CONTRACT_SIZE"):
            return float(os.getenv("CONTRACT_SIZE"))
        base = self.trade_symbol.split("/")[0]
        if base not in CONTRACT_SIZES:
            raise ValueError(f"Unknown contract size for {base}; set CONTRACT_SIZE")
        return CONTRACT_SIZES[base]


settings = Settings()


def bot_profiles(base: "Settings") -> dict:
    """The bots this app runs, each with its own settings and paper account.
    "swing" is the main bot (paper or live per BOT_MODE). "tp" is the take-profit
    strategy: always paper for now, because Coinbase keeps one net position per coin
    and two strategies trading XRP live would cancel each other out."""
    bots = {"swing": base}
    if base.tp_bot:
        root, ext = os.path.splitext(base.state_file)
        bots["tp"] = replace(base, strategy="swing_tp", mode="paper", state_file=f"{root}_tp{ext or '.json'}",
                             isolated_leverage=5, maint_margin_pct=10, max_leverage=5)
    return bots
