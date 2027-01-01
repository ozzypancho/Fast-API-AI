# Bybit Trading Bot

## Overview
A FastAPI-based automated trading bot that receives webhook signals from TradingView and executes trades on Bybit futures exchange.

## Current State
- **Status**: MVP complete
- **Last Updated**: December 2024

## Project Architecture

### File Structure
```
main.py              # FastAPI backend with Bybit API integration
templates/
    login.html       # Login page with modern styling
    dashboard.html   # Trading dashboard with position viewer
static/
    style.css        # Shared CSS styles
```

### Endpoints
- `GET /` - Login page (redirects to dashboard if authenticated)
- `POST /login` - Handle login form submission (supports 2FA)
- `GET /logout` - Logout and clear session
- `GET /dashboard` - Main trading dashboard
- `POST /tv-webhook` - TradingView webhook endpoint for trading signals
- `GET /api/balance` - Get Bybit wallet balance
- `GET /api/positions` - Get open positions
- `GET /api/logs` - Get recent activity logs
- `POST /api/change-password` - Change dashboard password
- `GET /api/2fa/status` - Check if 2FA is enabled
- `POST /api/2fa/setup` - Generate QR code for 2FA setup
- `POST /api/2fa/verify-setup` - Verify and enable 2FA
- `POST /api/2fa/disable` - Disable 2FA (requires password)
- `GET /health` - Health check endpoint
- `GET /ai-team` - AI Team page: morning stand-up from four Claude agents
- `GET /api/ai-team/briefing` - Latest briefing and run status
- `POST /api/ai-team/run` - Start a stand-up now

### Environment Variables Required

**Required for dashboard access:**
- `DASHBOARD_PASSWORD` - Password to access the web dashboard (required)
- `SESSION_SECRET` - Secret for session token generation (recommended)
- `TOTP_SECRET` - TOTP secret for 2FA (optional, generated via settings UI)

**Required for trading:**
- `BYBIT_API_KEY` - Bybit API key (secret)
- `BYBIT_API_SECRET` - Bybit API secret (secret)
- `WEBHOOK_PASSWORD` - Password for authenticating webhook requests (secret)

**Optional, for the AI Team (`ai_team.py`):**
- `ANTHROPIC_API_KEY` - Enables the AI Team (secret)
- `AI_TEAM_DAILY_TIME` - Daily stand-up time, HH:MM (default `08:10`; empty disables)
- `AI_TEAM_TIMEZONE` - Time zone for the schedule (default `America/Chicago`)

## AI Team
Four Claude agents hold a morning stand-up. Email Agent (bot activity log) and Researcher
(web search on your open symbols) run in parallel, then Strategist (risk review of balance and
positions), then Editor (writes the briefing). They are read-only and cannot place trades.
The daily run only fires while the app is awake (use a Reserved VM / Always On deployment).

## Security Features
- HTTP-only cookies for session management
- Automatic HTTPS detection for secure cookies
- Bybit V5 HMAC signature verification
- Webhook password protection for trading signals
- No default passwords - all credentials must be configured
- Optional TOTP-based two-factor authentication (2FA)
  - Enable via Settings in dashboard
  - Scan QR code with authenticator app (Google Authenticator, Authy, etc.)
  - Save TOTP_SECRET to secrets for persistence across restarts

## Webhook Payload Format
```json
{
  "password": "your_webhook_password",
  "symbol": "BTCUSDT",
  "side": "buy",
  "qty": "0.001",
  "order_type": "Market"
}
```

## Running the Application
The application runs on port 5000 using uvicorn.

## User Preferences
- Modern, clean UI design with dark theme
- Lightweight dependencies
- Production-ready code

## Recent Changes
- Initial project setup with FastAPI backend
- Created modern login and dashboard UI
- Integrated Bybit V5 API for futures trading with correct signing
- Added position monitoring and activity logs
- Fixed cookie security for HTTP/HTTPS environments
- Removed insecure default passwords
- Added password change functionality in settings
- Added TOTP-based two-factor authentication (2FA) support with QR code setup
