# Crypto Swing Bot (Coinbase Advanced)

## Overview
A self-contained BTC trading bot. The strategy runs inside this FastAPI app on
every closed candle and trades Coinbase Advanced futures directly. There is no
TradingView alert, webhook or relay in the loop.

```
Coinbase candles ─► strategy (bot/strategy.py) ─► decision rules (bot/decide.py)
                                                        │
                        dashboard ◄── engine (bot/engine.py) ──► paper account / Coinbase futures
```

## Strategy: Swing Retest (default, `STRATEGY=swing_retest`, `TIMEFRAME=6h`)
`bot/swing.py`. Few long-lasting trades that scale in on confirmed retests. Longs and shorts.
- **Trend regime:** price above a rising EMA(100) for longs, below a falling one for shorts.
- **Entry (`ENTRY_MODE`, default `early`):**
  - `early`: volume-reversal right after RSI was stretched (below 35 / above 65 in the last
    3 days): a candle with >= 2x average volume closing beyond the prior candle's high/low.
    Catches swings sooner; the trend exit only applies once price crossed the trend EMA.
  - `trend`: RSI(14) crosses 50 in the trend direction with volume > 1.5x average.
  - `both`: either.
- **Retest add (up to 4 adds):** after a 10% run from the last entry, a pullback of at least
  5% that holds above the last entry (higher low), then RSI turns back with volume.
  E.g. 0.70 entry -> 0.80 -> retest 0.73 -> add; 0.85 -> retest 0.80 -> add.
- **Stop (one for the whole position):** the highest of 8% below average price (`SWING_STOP_PCT`),
  1% under the latest retest low, and 6 x ATR under the best close.
- **Profit lock:** after the first add (or once the trade is +15%), the stop never sits
  below the average price + 0.5%. Each add is sized so the new average stays under the
  raised stop, so only the first entry can lose money (barring gaps through the stop).
- **Partial take-profit:** when the COIN has moved +30% past the average price (not 30% on
  margin; at 3x leverage that would be only a 10% coin move), half the contracts are sold
  and the stop is locked in profit. The rest rides the trail. Mirrored for shorts (coin -30%).
  Needs at least 2 contracts. Set in `SwingParams.take_profit` / `take_frac`.
- **Optional climax trim (off; `SwingParams.climax_tp`):** sell 25% on a candle whose body is
  >= 2 ATR and makes a new high (new low for shorts), then buy it back on the next confirmed
  retest. Backtests: no better on XRP, worse on BTC (big candles to new highs were usually
  continuation, not tops), so it stays off.
- **Fear & Greed Index:** shown on the dashboard and in Telegram alerts as context only.
  Backtests found no reliable edge from trading on it.
- **Exit:** stop, close back through the trend EMA, or an opposite entry (flip).
- **Optional 1-2-4-8 ladder (`LADDER=on`, off by default):** the first entry becomes 4 bids
  from the signal price down to `LADDER_DEPTH_PCT` (6%) below it, sized 1-2-4-8. The first
  fills at market, the rest rest as limit orders for 2 days. One stop 10% past the signal
  price covers them all; the ladder is sized so a full fill that hits the stop loses
  `RISK_PCT`. Backtests: higher win rate but smaller profits on XRP (strong moves don't
  dip, so only the small first bid fills); mixed on BTC.
- Defaults are a starting point; early backtests have small trade counts.

## Strategy: Crypto Volume Reaction Algo v6.2 (ported from Pine, `STRATEGY=vol_reaction`)
`bot/strategy.py` (signals) + `bot/decide.py` (position rules), same defaults as the Pine script:
- **Long entry:** volume > 2x its 10-bar average, green candle, move > 0.5 ATR(14),
  close above EMA(50), linear-regression(30) slope up. Short is the mirror image.
- **DCA:** repeat signals add to the position, up to 6 entries. Opposite signal flips.
- **Exits:** 11% stop from average price (moved to breakeven at +5%), 57.1% take-profit,
  3.6% trailing giveback from best close, momentum fade (close crosses EMA or slope
  turns), volume-climax candle against the position.
- Pine quirk kept for faithfulness: breakeven is re-evaluated every candle, so the stop
  can move back down if profit falls under 5%. `Risk(be_sticky=True)` keeps it at
  breakeven once hit.

## How it trades
- **One decision per closed candle.** The forming candle is ignored, so signals
  cannot repaint or fire repeatedly. This replaces the TradingView
  "Stopped — Too many triggering" alerts.
- **Protective stop on every position**, updated when the average price or breakeven
  changes. Placed on Coinbase as a stop-limit order, so it works even if the app is
  down. The take-profit is checked by the bot on each closed candle.
- **Daily loss limit:** flattens and pauses until the next UTC day.
- **Hard cap** on contracts (`MAX_CONTRACTS`).
- **Paper mode by default.** Real orders need `BOT_MODE=live`.

Signals use Coinbase spot `BTC/USD` candles (like the TradingView BTCUSD chart).
Orders go to the Coinbase US perpetual-style BTC future `BTC/USD:USD`
(product `BIP-20DEC30-CDE`, 1 contract = 0.01 BTC).

## File structure
```
main.py              FastAPI app: login/2FA, dashboard, bot API
bot/config.py        settings from environment variables
bot/strategy.py      strategy signals + Pine-equivalent indicators (ema, rma, atr, linreg)
bot/decide.py        position rules: entries/DCA, exits, stop/TP, sizing (shared by live + backtest)
bot/broker.py        PaperAccount (paper + backtests) and CoinbaseFutures (live)
bot/engine.py        live loop, state persistence, daily loss limit
bot/backtest.py      backtester (CLI: python -m bot.backtest --days 365 [--tv])
bot/data.py          Coinbase candles
bot/swing.py         Swing Retest strategy + its position manager
bot/research.py      big-swing study (CLI: python -m bot.research --symbol XRP/USD --swing 30)
tests/test_bot.py    tests (python -m pytest tests)
templates/, static/  dashboard UI
```

## Endpoints
- `GET /`, `POST /login`, `GET /logout`, `GET /dashboard`: login and dashboard (2FA supported)
- `GET /api/bot/status`: bot state, last signal, paper trades
- `POST /api/bot/start` / `POST /api/bot/stop`: start or stop the loop (stop leaves the position open)
- `POST /api/bot/flatten`: close the position at market, cancel the stop, stop the loop
- `POST /api/bot/resume`: clear the drawdown kill switch
- `GET /api/balance`, `GET /api/positions`: account equity and open position
- `GET /api/backtest?days=180`: run a backtest with current settings
- `GET /api/logs`, `POST /api/change-password`, `/api/2fa/*`, `GET /health`

## Secrets / environment variables
**Dashboard login (live mode only):** `DASHBOARD_PASSWORD`, `SESSION_SECRET`; optional `TOTP_SECRET`. Paper mode opens without a password.

**Coinbase (live mode only):**
- `COINBASE_API_KEY`: CDP API key name (`organizations/.../apiKeys/...`)
- `COINBASE_API_SECRET`: the EC private key (`-----BEGIN EC PRIVATE KEY-----...`); `\n` escapes are fine
- Create it at Coinbase Developer Platform → API keys, with **View + Trade** permissions.
  Never enable Transfer/withdraw.
- The Coinbase account must have futures trading enabled and USD in the futures balance.

**Bot settings (all optional):**
| Variable | Default | Meaning |
|---|---|---|
| `BOT_MODE` | `paper` | `paper` or `live` |
| `STRATEGY` | `swing_retest` | `swing_retest` or `vol_reaction` |
| `ENTRY_MODE` | `early` | swing_retest entry: `early`, `trend` or `both` |
| `LADDER` | `off` | `on`: first entry as a 1-2-4-8 bid ladder |
| `LADDER_LEVELS` / `LADDER_DEPTH_PCT` | `4` / `6` | number of bids / deepest bid below the signal |
| `MAKER_FEE_PCT` | `0.03` | fee for filled ladder bids (paper + backtest) |
| `TIMEFRAME` | `6h` | candle size (Coinbase: 1m 5m 15m 30m 1h 2h 6h 1d) |
| `DATA_SYMBOL` / `TRADE_SYMBOL` | `XRP/USD` / `XRP/USD:USD` | BTC: `BTC/USD` / `BTC/USD:USD` |
| `CONTRACT_SIZE` | auto | coins per contract (BTC 0.01, XRP 500); checked against Coinbase live |
| `SIZING` | `risk` | `contracts` (fixed per entry), `pct_equity` (like Pine) or `usd` |
| `CONTRACTS` | `3` | contracts for the first entry when `SIZING=contracts` |
| `PCT_EQUITY` / `LEVERAGE` | `2` / `1` | per-entry size when `SIZING=pct_equity` |
| `ORDER_USD` | `50` | per-entry notional when `SIZING=usd` |
| `RISK_PCT` | `5` | `SIZING=risk`: % of equity lost if the first entry hits its stop |
| `ADD_MULT` | `1.0` | each add = this x the first entry (shrunk to keep the profit lock) |
| `MAX_LEVERAGE` | `3` | total position notional never exceeds this x equity |
| `MAX_CONTRACTS` | `15` | hard cap on the whole position |
| `ALLOW_SHORTS` | `true` | allow short positions |
| `MAX_DAILY_LOSS_USD` | `400` | daily loss limit |
| `MAINT_MARGIN_PCT` / `LIQUIDATION_FEE_PCT` | `5` / `1` | paper + backtest liquidation model (cross margin: liquidated when equity falls to this % of notional) |
| `SWING_STOP_PCT` | `8` | swing strategy stop distance from the average price |
| `REF_TIMEFRAMES` | `15m,1h,6h,1d` | Market Reference card on the dashboard (info only, never traded on) |
| `REQUIRE_LOGIN` | `false` | the dashboard needs a password only in live mode, or when this is `true` |
| `BOT_NAME` | `Crypto Swing Bot` | name shown on the dashboard |
| `MAX_DRAWDOWN_PCT` | `30` | kill switch: no new trades once equity is this far below its peak (exits still managed). Resume from the dashboard. `0` = off |
| `STOP_LIMIT_SLIPPAGE_PCT` | `2` | how far past the stop trigger the limit price sits (Coinbase has no stop-market orders; a wider buffer makes a fill on a fast move likelier) |
| `FUNDING_LONG_APR` / `FUNDING_SHORT_APR` | `10` / `0` | yearly funding cost (% of notional) charged in paper + backtest; negative = you receive it |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | empty | phone alerts (see below) |
| `FEE_PCT` / `SLIPPAGE_PCT` | `0.06` / `0.02` | costs used by paper + backtest |
| `PAPER_BALANCE` | `5000` | paper starting balance |
| `BOT_AUTOSTART` | `true` | start trading loop on boot |

## Telegram alerts (one-way, nothing to approve)
The bot never waits for you. Telegram only tells you what it already did: opens, adds,
profit taken, exits, stops, kill switch, errors. Setup:
1. In Telegram, message **@BotFather**, send `/newbot`, copy the token into the
   `TELEGRAM_BOT_TOKEN` secret.
2. Send your new bot any message, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the number in
   `"chat":{"id": ...}` into `TELEGRAM_CHAT_ID`. Restart the app.

## Deployment
Use a **Reserved VM** deployment (set in `.replit`). Autoscale deployments sleep
when idle and can run several copies at once, which would miss candles or
duplicate orders. Run a single process (no extra uvicorn workers).

## Going live checklist
1. Backtest (dashboard Backtest card or CLI) over 1–2 years, with fees. As ported,
   the strategy is slightly profitable before costs and loses money after them.
3. Paper trade it for at least 1–2 weeks and compare with expectations.
4. Add Coinbase keys, set `BOT_MODE=live`, `CONTRACTS=1`, and watch the first trades,
   including that the stop order appears on Coinbase.

## Strategy: Take-profit (`swing_tp`, second bot, paper only)
Runs next to the swing bot in the same app with its own $5,000 paper account; switch
between them with the buttons at the top of the dashboard. Same entry signals, one entry,
no adds, 8% stop (`TP_STOP_PCT`) at 5x isolated margin, sells 1/3 at +8% and half the
rest at +16%, then the stop goes to break-even and the last third rides the ATR trail.
`TP_BOT=false` turns it off. It stays paper-only: Coinbase keeps one net position per
coin, so two strategies can't both trade XRP live in one account.

### Research notes
Separate strategy from Swing Retest: one entry, no adds, bank profit in steps.
Backtests (XRP/BTC 6h, 2019-2026, fees + funding, isolated margin, stop at 80% of the way to liquidation):
- XRP, 5x, 8% stop, 5% risk, sell 1/3 at +8%, 1/3 at +16%, trail the rest: +214%, worst drawdown -19%
  (vs +116% / -24% for hold + adds with the same stop). Both test periods positive.
- 10x (4% stop) and 20x (2% stop) fail on 6h candles: stops are inside normal candle noise.
  Higher leverage would need a faster entry signal on shorter candles.
- BTC prefers holding; early profit-taking cut its winners.
Building blocks already in the code: `SwingParams.tp_ladder`, `max_entries=1`,
`ISOLATED_LEVERAGE` / `MAINT_MARGIN_PCT` liquidation model, `max_leverage_used` in backtests.

## Research notes: Flush Fade (1h, tested and rejected)
`bot/flush.py` (`STRATEGY=flush_fade`): fade 1h candles with RSI(14) < 20 / > 80 on 2.5-3x volume,
hold 1-4 hours, ATR stop. Tested on 12 Coinbase futures coins, 7 years of 1h data, settings
chosen on 2019-22 and checked on 2023-26: none of 48 settings made money out of sample
(0 of 12 coins profitable with the in-sample best). Without a stop and with maker fees it
was still negative in 2023-26. Kept for reference; not run as a bot. Other 1h ideas screened
(RSI(2) dips, 24h breakouts, US-open breakouts, BTC-leads-XRP) did not beat ~0.16% costs either.

## Research notes: resting "wick catcher" orders (tested and rejected)
Idea: since flush bounces happen inside the hour, place limit orders ahead of time and let the
wick fill them. Levels tested: 3% / 5% from price, 24h / 72h swing lows/highs, and estimated
liquidation clusters (volume-weighted entries x 10/25/50/100x leverage). Simulated on 5-minute
candles (Dec 2024 - Dec 2026, XRP BTC ETH SOL DOGE LINK) with maker entries, 2-4% stops, 2-4% targets.
- Swing-low/high and liquidation-cluster levels lost money even in the best-case fill ordering:
  when price reaches those obvious levels it usually keeps going.
- Bids 5% away were slightly positive per trade (+0.07% to +0.18% worst case), only 3-4 of 6 coins
  profitable, roughly break-even at 1% risk per trade. Too thin to trade.

## Research notes: "read the last N candles" model (tested and rejected)
A logistic model trained on the last 15 6h candles of 12 coins (return, range, close position and volume of
each candle, plus RSI/EMA context) predicting the next 24h. Retrained each year on earlier data only.
- **As an entry filter on the swing bots:** no consistent gain. Requiring agreement cut XRP returns
  (+72% → +18%) and hurt BTC. Vetoing only strong disagreement lifted XRP but raised drawdown (−24% → −40%)
  and lost on BTC.
- **As its own strategy** (trade only the most confident 1% of calls, 2% risk, 12–24h hold, 12 coins,
  2021–2026): about +2% per coin over the whole period. Top 3% lost money.
- **100 candles instead of 15:** worse (AUC 0.519 vs 0.522; −2% to −5% per coin). A 100-candle summary
  (trend, range position, volume trend) was also worse. More history added noise, not signal.

## Order Flow card + Telegram alerts (info only)
`bot/orderflow.py` pulls free OKX data every 5 minutes: spot vs futures taker buying, open interest
(OI), the long/short account ratio and funding. It shows them on the dashboard with a plain-English read,
sends sharp setups to Telegram (each kind at most once per 6h per coin) and appends every hour to
`data/orderflow_<COIN>.csv` so a longer history builds up. The bot does not trade on any of it.
Turn off with `ORDERFLOW=false`. Binance and Bybit block US connections, so OKX is used.

Alerts (last 4h): price ≤-2% with OI ≤-3% = longs flushed; price ≤-2% with OI ≥+3% = shorts piling in;
price ≥+2% with OI ≤-3% = short squeeze; price ≥+2% with OI ≥+3% = longs piling in; long/short ≥3.

Test on 180 days of daily OKX data, 12 coins (Jun-Dec 2026):
- Big flush (price and OI both down ≥5% in a day): 24 events on 11 days, next day +4.6% avg, up 83%.
  $250 long per signal day on a $500 account: +$65 holding 1 day (9 of 11 days won), +$109 holding 3 days.
  The Dec 4 crash alone is about half of that.
- Smaller flushes (≥3%) lose holding 1 day (−$42). Squeezes, crowd ratio and spot-vs-futures gaps showed
  no reliable edge on their own.

## Big US events: heads-up (pause opt-in)
`bot/events.py` reads the free ForexFactory weekly calendar (hourly) for high-impact US events:
Fed decisions/press conferences/speeches, CPI, jobs reports. About 2h before each one Telegram gets
a heads-up and the dashboard shows the next events. `EVENT_PAUSE=true` also skips new entries and
adds from `EVENT_BEFORE_HOURS` (2) before to `EVENT_AFTER_HOURS` (3) after; open trades, stops,
take-profits and resting orders are never touched. `EVENT_ALERTS=false` turns the heads-up off.

Backtest, 12 coins, 2020-2026, Fed decisions + jobs reports (CPI dates not available historically):
- The 6h candle holding a Fed decision ranges 5.4% high-to-low vs 3.4% normally; jobs reports 4.2%.
- Pausing skipped only 1-5 trades per coin over 7 years. Drawdown unchanged (−48.5% vs −48.4% avg).
  XRP swing +66% → +37%, take-profit +144% → +94% (skipped winners). 5 coins better, 6 worse.
- So the pause is off by default; the alert stays on.

## Research notes: spot volume share and extreme funding (tested, no edge)
- **Spot share of volume** (OKX spot ÷ spot+perp, daily, BTC/XRP/ETH/SOL 2020-2026, 9,500 days): the idea
  that a down day with spot share above its 30-day average means a breakdown did not hold. Those days
  bounced more (+1.3% over 3 days) than down days with spot share below average (+0.3%). Big drops
  continued 5%+ within 3 days 44% vs 47% of the time. No usable difference.
- **Extreme funding** (Hyperliquid, 12 coins, mid-2023 to Dec 2026): very negative funding (bottom 5% of
  the past 6 months) did not lead to short squeezes (next 3 days −0.2%). Very high funding kept rising
  (+2.5% over 3 days), mostly in 2024; in 2025-26 the effect was close to zero.
