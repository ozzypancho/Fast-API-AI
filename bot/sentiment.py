"""Crypto Fear & Greed Index (alternative.me, free). Display only: the bot never trades on it.

Backtests (2018-2026, XRP and BTC) showed no reliable edge from using it to enter,
exit or size trades, so it is shown on the dashboard and in Telegram alerts as context.
"""
import json
import time
import urllib.request

URL = "https://api.alternative.me/fng/?limit=1"
_cache = {"t": 0.0, "value": None}


def fear_greed(max_age: float = 3600) -> dict | None:
    """{"value": 5, "label": "Extreme Fear"} or None if unavailable. Cached for an hour."""
    if time.time() - _cache["t"] < max_age:
        return _cache["value"]
    try:
        with urllib.request.urlopen(URL, timeout=10) as r:
            d = json.load(r)["data"][0]
        _cache["value"] = {"value": int(d["value"]), "label": d["value_classification"]}
    except Exception:
        pass  # keep the last known value; never break trading over this
    _cache["t"] = time.time()
    return _cache["value"]


def describe(fg: dict | None) -> str:
    return f"Fear & Greed {fg['value']} ({fg['label']})" if fg else ""


def cached() -> dict | None:
    """Last fetched value without any network call (safe from async request handlers)."""
    return _cache["value"]
