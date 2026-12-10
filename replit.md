# BTC Trading Bot (Coinbase Advanced)

## Overview
A self-contained BTC trading bot. The strategy runs inside this FastAPI app on
every closed candle and trades Coinbase Advanced futures directly. There is no
TradingView alert, webhook or relay in the loop.

```
Coinbase candles ─► strategy (bot/strategy.py) ─► decision rules (bot/decide.py)
                                                        │
                        dashboard ◄── engine (bot/engine.py) ──► paper account / Coinbase futures
```

## How it trades
- **One decision per closed candle.** The forming candle is ignored, so signals
  cannot repaint or fire repeatedly. This replaces the TradingView
  "Stopped — Too many triggering" alerts.
- **Acts only when the signal changes.** Flip long→short closes the long then
  opens the short. Same signal again does nothing.
- **Protective stop on every entry.** Placed on Coinbase as a stop-limit order, so
  it works even if the app is down.
- **No re-entry after a stop-out** until the signal changes.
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
bot/strategy.py      strategies + Pine-equivalent indicators (ema, rma, atr…)
bot/decide.py        signal → orders rules (shared by live + backtest)
bot/broker.py        PaperAccount (paper + backtests) and CoinbaseFutures (live)
bot/engine.py        live loop, state persistence, daily loss limit
bot/backtest.py      backtester (CLI: python -m bot.backtest --days 365)
bot/data.py          Coinbase candles
tests/test_bot.py    tests (python -m pytest tests)
templates/, static/  dashboard UI
```

## Endpoints
- `GET /`, `POST /login`, `GET /logout`, `GET /dashboard`: login and dashboard (2FA supported)
- `GET /api/bot/status`: bot state, last signal, paper trades
- `POST /api/bot/start` / `POST /api/bot/stop`: start or stop the loop (stop leaves the position open)
- `POST /api/bot/flatten`: close the position at market, cancel the stop, stop the loop
- `GET /api/balance`, `GET /api/positions`: account equity and open position
- `GET /api/backtest?days=180`: run a backtest with current settings
- `GET /api/logs`, `POST /api/change-password`, `/api/2fa/*`, `GET /health`

## Secrets / environment variables
**Dashboard (required):** `DASHBOARD_PASSWORD`, `SESSION_SECRET`; optional `TOTP_SECRET`.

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
| `STRATEGY` | `ema_trend` | strategy name in `bot/strategy.py` |
| `TIMEFRAME` | `1h` | candle size |
| `CONTRACTS` | `1` | contracts per trade (0.01 BTC each) |
| `MAX_CONTRACTS` | `2` | hard cap |
| `ALLOW_SHORTS` | `true` | allow short positions |
| `MAX_DAILY_LOSS_USD` | `100` | daily loss limit |
| `STOP_LIMIT_SLIPPAGE_PCT` | `0.5` | how far past the stop trigger the limit price sits |
| `FEE_PCT` / `SLIPPAGE_PCT` | `0.06` / `0.02` | costs used by paper + backtest |
| `PAPER_BALANCE` | `1000` | paper starting balance |
| `BOT_AUTOSTART` | `true` | start trading loop on boot |

## Deployment
Use a **Reserved VM** deployment (set in `.replit`). Autoscale deployments sleep
when idle and can run several copies at once, which would miss candles or
duplicate orders. Run a single process (no extra uvicorn workers).

## Going live checklist
1. Port the real strategy into `bot/strategy.py` (current `ema_trend` is a placeholder).
2. Backtest it (dashboard Backtest card or CLI) over 1–2 years.
3. Paper trade it for at least 1–2 weeks and compare with expectations.
4. Add Coinbase keys, set `BOT_MODE=live`, `CONTRACTS=1`, and watch the first trades,
   including that the stop order appears on Coinbase.
