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
- `POST /login` - Handle login form submission
- `GET /logout` - Logout and clear session
- `GET /dashboard` - Main trading dashboard
- `POST /tv-webhook` - TradingView webhook endpoint for trading signals
- `GET /api/balance` - Get Bybit wallet balance
- `GET /api/positions` - Get open positions
- `GET /api/logs` - Get recent activity logs
- `GET /health` - Health check endpoint

### Environment Variables Required
- `BYBIT_API_KEY` - Bybit API key (secret)
- `BYBIT_API_SECRET` - Bybit API secret (secret)
- `WEBHOOK_PASSWORD` - Password for authenticating webhook requests (secret)
- `DASHBOARD_PASSWORD` - Password to access the web dashboard
- `SESSION_SECRET` - Secret for session token generation

## Security Features
- HTTP-only cookies for session management
- HMAC signature verification for Bybit API calls
- Webhook password protection for trading signals
- Secure session token generation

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
- Integrated Bybit V5 API for futures trading
- Added position monitoring and activity logs
