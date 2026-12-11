"""Telegram notifications. One-way: the bot never waits for an answer.

Setup: message @BotFather on Telegram, /newbot, copy the token into the
TELEGRAM_BOT_TOKEN secret. Then send your new bot any message, open
https://api.telegram.org/bot<TOKEN>/getUpdates and copy "chat":{"id": ...}
into TELEGRAM_CHAT_ID.
"""
import json
import threading
import urllib.request

# Log actions worth a phone notification. Everything else stays on the dashboard.
NOTIFY = {"Open", "Close", "Profit", "Exit", "Stop hit", "Risk", "Error", "Bot", "Ladder", "Order flow", "Event"}


class Telegram:
    def __init__(self, token: str, chat_id: str, prefix: str = ""):
        self.token, self.chat_id, self.prefix = token, chat_id, prefix

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str) -> None:
        if not self.enabled:
            return
        threading.Thread(target=self._post, args=(self.prefix + text,), daemon=True).start()

    def _post(self, text: str) -> None:
        body = json.dumps({"chat_id": self.chat_id, "text": text[:4000]}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{self.token}/sendMessage", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass  # notifications must never break trading


def wrap_log(log, tg: Telegram, context=lambda: ""):
    """Log to the dashboard, and to Telegram for important events."""
    last_error = [None]

    def _log(action: str, details: str, status: str = "info"):
        log(action, details, status)
        if action == "Error":
            if details == last_error[0]:
                return  # the loop retries every 5 min; don't repeat the same error
            last_error[0] = details
        if action in NOTIFY or action.startswith("Add"):
            icon = {"success": "✅", "error": "⚠️"}.get(status, "ℹ️")
            extra = ""
            if action in ("Open", "Close", "Profit", "Exit") or action.startswith("Add"):
                try:
                    extra = context()
                except Exception:
                    extra = ""
            tg.send(f"{icon} {action}: {details}" + (f"\n{extra}" if extra else ""))
    return _log
