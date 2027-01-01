import asyncio
import os
import time
import hmac
import hashlib
import json
import base64
import io
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, Request, Form, HTTPException, Response
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import httpx
import pyotp

import ai_team
import qrcode
from qrcode.main import QRCode

app = FastAPI(title="Bybit Trading Bot")

app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

BYBIT_API_KEY = os.getenv("BYBIT_API_KEY", "")
BYBIT_API_SECRET = os.getenv("BYBIT_API_SECRET", "")
WEBHOOK_PASSWORD = os.getenv("WEBHOOK_PASSWORD", "")
SESSION_SECRET = os.getenv("SESSION_SECRET", "")
TOTP_SECRET = os.getenv("TOTP_SECRET", "")

BYBIT_BASE_URL = "https://api.bybit.com"

webhook_logs = []
MAX_LOGS = 50
totp_setup_secret = None
PASSWORD_FILE = ".dashboard_password"


def load_dashboard_password() -> str:
    env_password = os.getenv("DASHBOARD_PASSWORD", "")
    if os.path.exists(PASSWORD_FILE):
        try:
            with open(PASSWORD_FILE, "r") as f:
                saved_password = f.read().strip()
                if saved_password:
                    return saved_password
        except Exception:
            pass
    return env_password


def save_dashboard_password(password: str) -> None:
    try:
        with open(PASSWORD_FILE, "w") as f:
            f.write(password)
    except Exception:
        pass


DASHBOARD_PASSWORD = load_dashboard_password()


def generate_bybit_signature(timestamp: str, api_key: str, recv_window: str, payload: str, secret: str) -> str:
    sign_str = f"{timestamp}{api_key}{recv_window}{payload}"
    return hmac.new(
        secret.encode("utf-8"),
        sign_str.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()


def get_session_token(password: str) -> str:
    if not SESSION_SECRET:
        raise ValueError("SESSION_SECRET environment variable is required")
    return hmac.new(
        SESSION_SECRET.encode("utf-8"),
        password.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()[:32]


def verify_session(request: Request) -> bool:
    token = request.cookies.get("session_token")
    if not token or not DASHBOARD_PASSWORD:
        return False
    expected = get_session_token(DASHBOARD_PASSWORD)
    return hmac.compare_digest(token, expected)


def add_log(action: str, details: str, status: str = "info"):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    webhook_logs.insert(0, {
        "timestamp": timestamp,
        "action": action,
        "details": details,
        "status": status
    })
    if len(webhook_logs) > MAX_LOGS:
        webhook_logs.pop()


def is_secure_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    forwarded_proto = request.headers.get("x-forwarded-proto", "")
    return forwarded_proto == "https"


async def place_bybit_order(
    symbol: str,
    side: str,
    qty: str,
    order_type: str = "Market",
    category: str = "linear"
) -> dict:
    if not BYBIT_API_KEY or not BYBIT_API_SECRET:
        return {"error": "Bybit API credentials not configured"}

    # Check current outbound IP
    try:
        ip_response = await httpx.AsyncClient().get("https://api.ipify.org", timeout=3.0)
        current_ip = ip_response.text.strip()
        print(f"DEBUG: Current outbound IP for Bybit request: {current_ip}")
    except:
        print("DEBUG: Could not determine outbound IP")

    timestamp = str(int(time.time() * 1000))
    recv_window = "5000"

    order_params = {
        "category": category,
        "symbol": symbol,
        "side": side,
        "orderType": order_type,
        "qty": qty,
        "timeInForce": "GTC"
    }

    payload_json = json.dumps(order_params, separators=(',', ':'))
    signature = generate_bybit_signature(timestamp, BYBIT_API_KEY, recv_window, payload_json, BYBIT_API_SECRET)
    
    print(f"DEBUG: Bybit order request - Symbol: {symbol}, Side: {side}, Qty: {qty}")
    print(f"DEBUG: API Key (first 5 chars): {BYBIT_API_KEY[:5] if BYBIT_API_KEY else 'NOT SET'}")
    print(f"DEBUG: Signature generated: {signature[:10]}...")

    headers = {
        "X-BAPI-API-KEY": BYBIT_API_KEY,
        "X-BAPI-TIMESTAMP": timestamp,
        "X-BAPI-RECV-WINDOW": recv_window,
        "X-BAPI-SIGN": signature,
        "Content-Type": "application/json"
    }

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(
                f"{BYBIT_BASE_URL}/v5/order/create",
                headers=headers,
                content=payload_json,
                timeout=10.0
            )
            if response.status_code != 200:
                error_msg = f"Bybit API error {response.status_code}"
                try:
                    error_data = response.json()
                    if "retMsg" in error_data:
                        error_msg = error_data.get("retMsg", error_msg)
                    elif "message" in error_data:
                        error_msg = error_data.get("message", error_msg)
                except:
                    # Log full response for debugging
                    resp_text = response.text[:300]
                    print(f"DEBUG: Non-JSON response from Bybit: {resp_text}")
                    if "<!DOCTYPE" in resp_text or "html" in resp_text.lower():
                        error_msg = f"Bybit returned HTML error {response.status_code} - likely IP restriction or authentication issue at gateway"
                    else:
                        error_msg = f"Bybit API error {response.status_code}: {resp_text}"
                return {"error": error_msg}
            return response.json()
        except (httpx.RequestError, json.JSONDecodeError) as e:
            return {"error": f"Request failed: {str(e)}"}


async def get_wallet_balance(account_type: str = "UNIFIED") -> dict:
    if not BYBIT_API_KEY or not BYBIT_API_SECRET:
        return {"error": "Bybit API credentials not configured"}

    timestamp = str(int(time.time() * 1000))
    recv_window = "5000"

    query_string = f"accountType={account_type}"
    signature = generate_bybit_signature(timestamp, BYBIT_API_KEY, recv_window, query_string, BYBIT_API_SECRET)

    headers = {
        "X-BAPI-API-KEY": BYBIT_API_KEY,
        "X-BAPI-TIMESTAMP": timestamp,
        "X-BAPI-RECV-WINDOW": recv_window,
        "X-BAPI-SIGN": signature
    }

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                f"{BYBIT_BASE_URL}/v5/account/wallet-balance?{query_string}",
                headers=headers,
                timeout=10.0
            )
            if response.status_code != 200:
                return {"error": f"API error: {response.status_code}"}
            return response.json()
        except (httpx.RequestError, json.JSONDecodeError) as e:
            return {"error": f"Request failed: {str(e)}"}


async def get_positions(category: str = "linear", symbol: Optional[str] = None) -> dict:
    if not BYBIT_API_KEY or not BYBIT_API_SECRET:
        return {"error": "Bybit API credentials not configured"}

    timestamp = str(int(time.time() * 1000))
    recv_window = "5000"

    query_params = {"category": category}
    if symbol:
        query_params["symbol"] = symbol

    query_string = "&".join([f"{k}={v}" for k, v in sorted(query_params.items())])
    signature = generate_bybit_signature(timestamp, BYBIT_API_KEY, recv_window, query_string, BYBIT_API_SECRET)

    headers = {
        "X-BAPI-API-KEY": BYBIT_API_KEY,
        "X-BAPI-TIMESTAMP": timestamp,
        "X-BAPI-RECV-WINDOW": recv_window,
        "X-BAPI-SIGN": signature
    }

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                f"{BYBIT_BASE_URL}/v5/position/list?{query_string}",
                headers=headers,
                timeout=10.0
            )
            if response.status_code != 200:
                return {"error": f"API error: {response.status_code}"}
            return response.json()
        except (httpx.RequestError, json.JSONDecodeError) as e:
            return {"error": f"Request failed: {str(e)}"}


@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    if verify_session(request):
        return RedirectResponse(url="/dashboard", status_code=302)
    
    missing_config = not DASHBOARD_PASSWORD
    return templates.TemplateResponse("login.html", {
        "request": request,
        "error": "Dashboard password not configured. Set DASHBOARD_PASSWORD in secrets." if missing_config else None,
        "show_2fa": False
    })


@app.post("/login")
async def login(request: Request, password: str = Form(...), totp_code: str = Form(None)):
    if not DASHBOARD_PASSWORD:
        return templates.TemplateResponse("login.html", {
            "request": request,
            "error": "Dashboard password not configured",
            "show_2fa": False
        })
    
    if not hmac.compare_digest(password, DASHBOARD_PASSWORD):
        add_log("Login", "Failed login attempt", "error")
        return templates.TemplateResponse("login.html", {
            "request": request,
            "error": "Invalid password",
            "show_2fa": False
        })
    
    if TOTP_SECRET:
        if not totp_code:
            return templates.TemplateResponse("login.html", {
                "request": request,
                "error": None,
                "show_2fa": True,
                "password": password
            })
        
        totp = pyotp.TOTP(TOTP_SECRET)
        if not totp.verify(totp_code, valid_window=1):
            add_log("Login", "Invalid 2FA code", "error")
            return templates.TemplateResponse("login.html", {
                "request": request,
                "error": "Invalid 2FA code",
                "show_2fa": True,
                "password": password
            })
    
    response = RedirectResponse(url="/dashboard", status_code=302)
    token = get_session_token(DASHBOARD_PASSWORD)
    use_secure = is_secure_request(request)
    response.set_cookie(
        key="session_token",
        value=token,
        httponly=True,
        secure=use_secure,
        samesite="lax",
        max_age=86400
    )
    add_log("Login", "Successful dashboard login", "success")
    return response


@app.get("/logout")
async def logout():
    response = RedirectResponse(url="/", status_code=302)
    response.delete_cookie("session_token")
    return response


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    if not verify_session(request):
        return RedirectResponse(url="/", status_code=302)
    
    response = templates.TemplateResponse("dashboard.html", {
        "request": request,
        "logs": webhook_logs[:10],
        "api_configured": bool(BYBIT_API_KEY and BYBIT_API_SECRET)
    })
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@app.post("/tv-webhook")
async def tradingview_webhook(request: Request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        add_log("Webhook", "Invalid JSON payload", "error")
        raise HTTPException(status_code=400, detail="Invalid JSON")

    password = body.get("password", "")
    if not WEBHOOK_PASSWORD or not hmac.compare_digest(password, WEBHOOK_PASSWORD):
        add_log("Webhook", "Unauthorized webhook attempt", "error")
        raise HTTPException(status_code=401, detail="Unauthorized")

    symbol = body.get("symbol", "BTCUSDT")
    side = body.get("side", "").capitalize()
    qty = body.get("qty", "0.001")
    order_type = body.get("order_type", "Market")

    if side not in ["Buy", "Sell"]:
        add_log("Webhook", f"Invalid side: {side}", "error")
        raise HTTPException(status_code=400, detail="Invalid side parameter")

    add_log("Webhook", f"Received signal: {side} {qty} {symbol}", "info")

    result = await place_bybit_order(
        symbol=symbol,
        side=side,
        qty=str(qty),
        order_type=order_type
    )

    if "error" in result:
        add_log("Order", f"Failed: {result['error']}", "error")
        return JSONResponse({"status": "error", "message": result["error"]})

    ret_code = result.get("retCode", -1)
    if ret_code == 0:
        order_id = result.get("result", {}).get("orderId", "unknown")
        add_log("Order", f"Success: {side} {qty} {symbol} (ID: {order_id})", "success")
        return JSONResponse({"status": "success", "result": result})
    else:
        msg = result.get("retMsg", "Unknown error")
        add_log("Order", f"Bybit error: {msg}", "error")
        return JSONResponse({"status": "error", "message": msg})


@app.post("/api/send-signal")
async def send_test_signal(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"status": "error", "message": "Invalid JSON"}, status_code=400)
    
    symbol = body.get("symbol", "BTCUSDT")
    side = body.get("side", "").lower()
    qty = body.get("qty", "0.001")
    order_type = body.get("order_type", "Market")
    
    if side not in ["buy", "sell"]:
        return JSONResponse({"status": "error", "message": "Invalid side (must be buy or sell)"}, status_code=400)
    
    result = await place_bybit_order(
        symbol=symbol,
        side=side.capitalize(),
        qty=str(qty),
        order_type=order_type
    )
    
    if "error" in result:
        add_log("Test Signal", f"Failed: {result['error']}", "error")
        return JSONResponse({"status": "error", "message": result["error"]})
    
    ret_code = result.get("retCode", -1)
    if ret_code == 0:
        order_id = result.get("result", {}).get("orderId", "unknown")
        add_log("Test Signal", f"Success: {side.upper()} {qty} {symbol} (ID: {order_id})", "success")
        return JSONResponse({"status": "success", "message": f"Signal sent: {side.upper()} {qty} {symbol}"})
    else:
        msg = result.get("retMsg", "Unknown error")
        add_log("Test Signal", f"Bybit error: {msg}", "error")
        return JSONResponse({"status": "error", "message": msg})


@app.get("/api/balance")
async def api_balance(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    result = await get_wallet_balance()
    return JSONResponse(result)


@app.get("/api/positions")
async def api_positions(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    result = await get_positions()
    return JSONResponse(result)


@app.get("/api/logs")
async def api_logs(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return JSONResponse({"logs": webhook_logs[:20]})


@app.post("/api/change-password")
async def change_password(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"status": "error", "message": "Invalid JSON"}, status_code=400)
    
    current_password = body.get("current_password", "")
    new_password = body.get("new_password", "")
    
    if not current_password or not new_password:
        return JSONResponse({"status": "error", "message": "Both current and new password required"}, status_code=400)
    
    if len(new_password) < 6:
        return JSONResponse({"status": "error", "message": "New password must be at least 6 characters"}, status_code=400)
    
    global DASHBOARD_PASSWORD
    if not hmac.compare_digest(current_password, DASHBOARD_PASSWORD):
        return JSONResponse({"status": "error", "message": "Current password is incorrect"}, status_code=400)
    
    DASHBOARD_PASSWORD = new_password
    save_dashboard_password(new_password)
    add_log("Settings", "Dashboard password changed", "success")
    
    response = JSONResponse({"status": "success", "message": "Password changed successfully"})
    token = get_session_token(new_password)
    use_secure = is_secure_request(request)
    response.set_cookie(
        key="session_token",
        value=token,
        httponly=True,
        secure=use_secure,
        samesite="lax",
        max_age=86400
    )
    return response


@app.get("/api/2fa/status")
async def get_2fa_status(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return JSONResponse({"enabled": bool(TOTP_SECRET)})


@app.post("/api/2fa/setup")
async def setup_2fa(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    
    global totp_setup_secret
    totp_setup_secret = pyotp.random_base32()
    totp = pyotp.TOTP(totp_setup_secret)
    provisioning_uri = totp.provisioning_uri(name="Dashboard", issuer_name="Bybit Trading Bot")
    
    qr = QRCode(version=1, box_size=10, border=5)
    qr.add_data(provisioning_uri)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    buffer.seek(0)
    qr_base64 = base64.b64encode(buffer.getvalue()).decode()
    
    return JSONResponse({
        "status": "success",
        "secret": totp_setup_secret,
        "qr_code": f"data:image/png;base64,{qr_base64}"
    })


@app.post("/api/2fa/verify-setup")
async def verify_2fa_setup(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    
    global TOTP_SECRET, totp_setup_secret
    
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"status": "error", "message": "Invalid JSON"}, status_code=400)
    
    code = body.get("code", "")
    
    if not totp_setup_secret:
        return JSONResponse({"status": "error", "message": "No 2FA setup in progress"}, status_code=400)
    
    totp = pyotp.TOTP(totp_setup_secret)
    if totp.verify(code, valid_window=1):
        TOTP_SECRET = totp_setup_secret
        totp_setup_secret = None
        add_log("Settings", "2FA enabled successfully", "success")
        return JSONResponse({
            "status": "success",
            "message": "2FA enabled! Add TOTP_SECRET to your secrets to persist: " + TOTP_SECRET
        })
    else:
        return JSONResponse({"status": "error", "message": "Invalid code"}, status_code=400)


@app.post("/api/2fa/disable")
async def disable_2fa(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"status": "error", "message": "Invalid JSON"}, status_code=400)
    
    password = body.get("password", "")
    
    global TOTP_SECRET
    if not hmac.compare_digest(password, DASHBOARD_PASSWORD):
        return JSONResponse({"status": "error", "message": "Invalid password"}, status_code=400)
    
    TOTP_SECRET = ""
    add_log("Settings", "2FA disabled", "info")
    return JSONResponse({"status": "success", "message": "2FA disabled. Remove TOTP_SECRET from secrets to persist."})


async def _run_ai_team(trigger: str = "manual") -> dict:
    briefing = await ai_team.run_standup(get_wallet_balance, get_positions, webhook_logs, trigger)
    add_log("AI Team", f"Morning stand-up complete ({trigger})", "success")
    return briefing


@app.on_event("startup")
async def start_ai_team_scheduler():
    ai_team.load_saved_briefing()
    asyncio.create_task(ai_team.daily_scheduler(lambda: _run_ai_team("scheduled")))


@app.get("/ai-team", response_class=HTMLResponse)
async def ai_team_page(request: Request):
    if not verify_session(request):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(request=request, name="ai_team.html", context={
        "configured": ai_team.is_configured(),
        "daily_time": ai_team.DAILY_TIME,
        "timezone": str(ai_team.TIMEZONE),
    })


@app.get("/api/ai-team/briefing")
async def api_ai_team_briefing(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return JSONResponse({
        "running": ai_team.state["running"],
        "current": ai_team.state["current"],
        "error": ai_team.state["error"],
        "briefing": ai_team.state["briefing"],
    })


@app.post("/api/ai-team/run")
async def api_ai_team_run(request: Request):
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not ai_team.is_configured():
        return JSONResponse({"status": "error", "message": "Set ANTHROPIC_API_KEY in your secrets first."}, status_code=400)
    if ai_team.state["running"]:
        return JSONResponse({"status": "error", "message": "A stand-up is already running."}, status_code=409)

    async def runner():
        try:
            await _run_ai_team("manual")
        except Exception:
            add_log("AI Team", ai_team.state.get("error") or "Stand-up failed", "error")

    asyncio.create_task(runner())
    return JSONResponse({"status": "started"})


@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now().isoformat()}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=5000)
