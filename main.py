import os
import hmac
import hashlib
import json
import base64
import io
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime

from fastapi import FastAPI, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import pyotp
from qrcode.main import QRCode

from bot.backtest import run_backtest
from bot.config import bot_profiles, settings
from bot.data import fetch_history
from bot.engine import Engine

SESSION_SECRET = os.getenv("SESSION_SECRET", "")
TOTP_SECRET = os.getenv("TOTP_SECRET", "")

BOTS = bot_profiles(settings)
BOT_LABELS = {"swing": "Swing (hold + add)", "tp": "Take-profit (5x)"}
engines: dict[str, Engine] = {}


def get_engine(bot: str) -> Engine:
    if bot not in engines:
        raise HTTPException(status_code=404, detail=f"Unknown bot '{bot}'")
    return engines[bot]


@asynccontextmanager
async def lifespan(app: FastAPI):
    for name, cfg in BOTS.items():
        eng = engines[name] = Engine(cfg, log=add_log, label="" if name == "swing" else name.upper())
        if cfg.live and not (cfg.api_key and cfg.api_secret):
            add_log("Bot", "BOT_MODE=live but Coinbase API keys are missing; not starting", "error")
        elif cfg.autostart:
            eng.start()
    yield
    for eng in engines.values():
        await eng.stop()


app = FastAPI(title="Crypto Swing Bot", lifespan=lifespan)

app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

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


def get_session_token(password: str) -> str:
    if not SESSION_SECRET:
        raise ValueError("SESSION_SECRET environment variable is required")
    return hmac.new(
        SESSION_SECRET.encode("utf-8"),
        password.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()[:32]


# Login is only required for live trading (or when REQUIRE_LOGIN=true).
# Paper trading can't lose money, so the dashboard opens without a password.
AUTH_REQUIRED = settings.live or os.getenv("REQUIRE_LOGIN", "").lower() in ("1", "true", "yes", "on")
BOT_NAME = os.getenv("BOT_NAME", "Crypto Swing Bot")
templates.env.globals["bot_name"] = BOT_NAME
templates.env.globals["auth_required"] = AUTH_REQUIRED


def verify_session(request: Request) -> bool:
    if not AUTH_REQUIRED:
        return True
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


@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    if verify_session(request):
        return RedirectResponse(url="/dashboard", status_code=302)
    
    missing_config = not DASHBOARD_PASSWORD
    return templates.TemplateResponse(request, "login.html", {
        "error": "Dashboard password not configured. Set DASHBOARD_PASSWORD in secrets." if missing_config else None,
        "show_2fa": False
    })


@app.post("/login")
async def login(request: Request, password: str = Form(...), totp_code: str = Form(None)):
    if not DASHBOARD_PASSWORD:
        return templates.TemplateResponse(request, "login.html", {
            "error": "Dashboard password not configured",
            "show_2fa": False
        })
    
    if not hmac.compare_digest(password, DASHBOARD_PASSWORD):
        add_log("Login", "Failed login attempt", "error")
        return templates.TemplateResponse(request, "login.html", {
            "error": "Invalid password",
            "show_2fa": False
        })
    
    if TOTP_SECRET:
        if not totp_code:
            return templates.TemplateResponse(request, "login.html", {
                "error": None,
                "show_2fa": True,
                "password": password
            })
        
        totp = pyotp.TOTP(TOTP_SECRET)
        if not totp.verify(totp_code, valid_window=1):
            add_log("Login", "Invalid 2FA code", "error")
            return templates.TemplateResponse(request, "login.html", {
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
    
    response = templates.TemplateResponse(request, "dashboard.html", {
        "logs": webhook_logs[:10],
        "api_configured": bool(settings.api_key and settings.api_secret),
        "mode": settings.mode
    })
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


def require_session(request: Request) -> None:
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Unauthorized")


@app.get("/api/bots")
async def api_bots(request: Request):
    require_session(request)
    return JSONResponse({"bots": [{"id": k, "label": BOT_LABELS.get(k, k), "mode": e.cfg.mode, "running": e.running}
                                  for k, e in engines.items()]})


@app.get("/api/bot/status")
async def api_bot_status(request: Request, bot: str = "swing"):
    require_session(request)
    return JSONResponse(get_engine(bot).status())


@app.post("/api/bot/start")
async def api_bot_start(request: Request, bot: str = "swing"):
    engine = get_engine(bot)
    require_session(request)
    if engine.cfg.live and not (engine.cfg.api_key and engine.cfg.api_secret):
        return JSONResponse({"status": "error", "message": "Coinbase API keys not configured"}, status_code=400)
    engine.start()
    return JSONResponse({"status": "success", "message": "Bot started"})


@app.post("/api/bot/stop")
async def api_bot_stop(request: Request, bot: str = "swing"):
    engine = get_engine(bot)
    require_session(request)
    await engine.stop()
    return JSONResponse({"status": "success", "message": "Bot stopped (position left open)"})


@app.post("/api/bot/flatten")
async def api_bot_flatten(request: Request, bot: str = "swing"):
    engine = get_engine(bot)
    require_session(request)
    try:
        await engine.flatten()
    except Exception as e:
        add_log("Error", f"Close position failed: {e}", "error")
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)
    return JSONResponse({"status": "success", "message": "Position closed and bot stopped"})


@app.post("/api/bot/resume")
async def api_bot_resume(request: Request, bot: str = "swing"):
    engine = get_engine(bot)
    require_session(request)
    async with engine.lock:
        await asyncio.to_thread(engine.resume)
    return JSONResponse({"status": "success", "message": "Kill switch reset; new trades allowed"})


@app.get("/api/balance")
async def api_balance(request: Request, bot: str = "swing"):
    engine = get_engine(bot)
    require_session(request)
    try:
        equity = await asyncio.to_thread(engine.broker.equity)
    except Exception as e:
        return JSONResponse({"error": str(e)})
    return JSONResponse({"equity": round(equity, 2), "mode": engine.cfg.mode})


@app.get("/api/positions")
async def api_positions(request: Request, bot: str = "swing"):
    engine = get_engine(bot)
    require_session(request)
    try:
        pos = await asyncio.to_thread(engine.broker.position)
    except Exception as e:
        return JSONResponse({"error": str(e)})
    positions = []
    if pos["contracts"]:
        positions.append({
            "symbol": engine.cfg.trade_symbol,
            "side": "Long" if pos["contracts"] > 0 else "Short",
            "contracts": abs(pos["contracts"]),
            "btc": abs(pos["contracts"]) * engine.cfg.contract_size,
            "entry": pos["entry"],
            "upnl": pos["upnl"],
            "stop": getattr(engine.broker, "stop", None),
            "tp": getattr(engine.broker, "tp", None),
        })
    return JSONResponse({"positions": positions})


@app.get("/api/backtest")
async def api_backtest(request: Request, days: int = 180, bot: str = "swing"):
    require_session(request)
    engine = get_engine(bot)
    days = max(7, min(days, 1095))
    cfg = replace(engine.cfg)
    try:
        df = await asyncio.to_thread(fetch_history, engine.data_ex, cfg.data_symbol, cfg.timeframe, days)
        result = await asyncio.to_thread(run_backtest, df, cfg)
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)
    return JSONResponse({"status": "success", "result": result})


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
    provisioning_uri = totp.provisioning_uri(name="Dashboard", issuer_name="BTC Trading Bot")
    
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


@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now().isoformat()}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=5000)
