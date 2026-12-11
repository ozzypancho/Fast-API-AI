"""Scheduled US economic events (Fed decisions and speeches, CPI, jobs reports...).

By default the bot sends a Telegram heads-up a couple of hours before each high-impact US event.
With EVENT_PAUSE=true it also skips NEW entries and adds around the event. It never touches what is
already open: positions keep their stops, take-profits and exits, and resting orders stay.

Backtest (12 coins, 2020-2026, Fed decisions + jobs reports): the 6h candle holding a Fed decision
moves ~60% more than normal (5.4% vs 3.4% high-to-low), jobs reports ~25% more. But pausing entries
only skipped 1-5 trades per coin in 7 years and did not lower drawdown; on XRP it skipped a big
winner (swing +66% -> +37%). So pausing is opt-in.

Source: the free ForexFactory weekly calendar (nfs.faireconomy.media), fetched at most once an
hour as the feed asks. If the feed can't be reached, the last good copy is used; with no copy at
all the bot trades normally rather than stopping.
"""
import json
import time
import urllib.request
from datetime import datetime, timezone

URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
MAX_AGE = 3600
_cache: dict = {"t": 0.0, "events": None}
_warned: set = set()  # events already announced on Telegram


def _parse(raw: list, countries=("USD",), impacts=("High",)) -> list[dict]:
    out = []
    for e in raw:
        if e.get("country") not in countries or e.get("impact") not in impacts:
            continue
        try:
            ts = datetime.fromisoformat(e["date"]).timestamp()
        except (KeyError, ValueError):
            continue
        out.append({"title": e.get("title", "?"), "ts": ts,
                    "time_utc": datetime.fromtimestamp(ts, timezone.utc).strftime("%a %b %d %H:%M UTC")})
    return sorted(out, key=lambda e: e["ts"])


def events() -> list[dict]:
    """High-impact US events this week, cached for an hour."""
    if time.time() - _cache["t"] >= MAX_AGE:
        _cache["t"] = time.time()
        try:
            req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0 (crypto-swing-bot)"})
            with urllib.request.urlopen(req, timeout=10) as r:
                _cache["events"] = _parse(json.load(r))
        except Exception:
            pass  # keep the last good copy
    return _cache["events"] or []


def _group(evts: list[dict]) -> list[dict]:
    """Merge events at the same time (CPI m/m + y/y + core...) into one line."""
    out: list[dict] = []
    for e in evts:
        if out and out[-1]["ts"] == e["ts"]:
            out[-1]["title"] += ", " + e["title"]
        else:
            out.append(dict(e))
    return out


def active(before_h: float, after_h: float, now: float | None = None, evts=None) -> dict | None:
    """The event whose pause window (before_h hours before to after_h hours after) contains now."""
    now = time.time() if now is None else now
    for e in _group(events() if evts is None else evts):
        if e["ts"] - before_h * 3600 <= now <= e["ts"] + after_h * 3600:
            return e
    return None


def upcoming(n: int = 3, now: float | None = None, evts=None) -> list[dict]:
    now = time.time() if now is None else now
    return [e for e in _group(events() if evts is None else evts) if e["ts"] >= now][:n]


def heads_up(before_h: float, now: float | None = None, evts=None) -> list[dict]:
    """Events starting within before_h + 1 hours that haven't been announced yet."""
    now = time.time() if now is None else now
    out = []
    for e in _group(events() if evts is None else evts):
        key = (e["title"], e["ts"])
        if 0 <= e["ts"] - now <= (before_h + 1) * 3600 and key not in _warned:
            _warned.add(key)
            out.append(e)
    return out
