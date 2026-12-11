"""Live order flow from OKX's free public data. Display only: the bot never trades on it.

What it shows, per coin, from the last closed hours:
  - spot vs perpetual taker buying (who is hitting the market harder: spot or futures traders)
  - open interest change (new positions opening vs positions closing / getting liquidated)
  - the long/short account ratio (how crowded one side is) and the current funding rate

Price falling while open interest falls usually means longs being liquidated (moves that tend
to bounce); price falling while open interest rises means new shorts piling in (moves with fuel).
Tested on 180 days of daily OKX data across 12 coins (Jun-Dec 2026): the clearest result is that
big flushes (price and open interest both down 5%+ in a day) bounced the next day ~83% of the time
(+4.6% average, 11 separate days). Squeezes, crowd ratio and spot-vs-futures gaps showed no reliable
edge on their own, so they are context, not signals.

Every refresh also appends the hourly readings to a CSV (ORDERFLOW_DIR, default data/) so a
longer history builds up for proper testing later. OKX itself keeps only ~30 days of hourly data.
Binance and Bybit block US connections, which is why OKX is used.
"""
import csv
import json
import os
import time
import urllib.parse
import urllib.request

BASE = "https://www.okx.com/api/v5"
MAX_AGE = 300  # seconds between fetches
HISTORY_DIR = os.getenv("ORDERFLOW_DIR", "data")
FIELDS = ["ts", "time_utc", "close", "spot_buy", "spot_sell", "perp_buy", "perp_sell", "oi_usd", "long_short"]

_cache: dict = {}  # coin -> {"t": fetched_at, "snap": {...} | None}


def _get(path: str, **params) -> list:
    url = f"{BASE}/{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (crypto-swing-bot)"})  # OKX rejects urllib's default
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.load(r)
    if d.get("code") != "0":
        raise RuntimeError(f"OKX {path}: {d.get('msg')}")
    return d["data"]


def _series(rows: list, *cols: int) -> dict:
    """{ts: (values...)} from OKX rows (newest first, strings)."""
    return {int(r[0]): tuple(float(r[c]) for c in cols) for r in rows}


def fetch_hours(coin: str) -> list[dict]:
    """Closed hourly rows, oldest first, with every field present."""
    spot = _series(_get("rubik/stat/taker-volume", ccy=coin, instType="SPOT", period="1H"), 2, 1)
    perp = _series(_get("rubik/stat/taker-volume", ccy=coin, instType="CONTRACTS", period="1H"), 2, 1)
    oi = _series(_get("rubik/stat/contracts/open-interest-volume", ccy=coin, period="1H"), 1)
    ls = _series(_get("rubik/stat/contracts/long-short-account-ratio", ccy=coin, period="1H"), 1)
    px = _series(_get("market/candles", instId=f"{coin}-USDT", bar="1H", limit=100), 4)
    now_hour = int(time.time() // 3600 * 3600 * 1000)
    rows = []
    for ts in sorted(set(spot) & set(perp) & set(oi) & set(ls) & set(px)):
        if ts >= now_hour:
            continue  # the current hour is still filling in
        rows.append({
            "ts": ts, "time_utc": time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts / 1000)), "close": px[ts][0],
            "spot_buy": spot[ts][0], "spot_sell": spot[ts][1], "perp_buy": perp[ts][0], "perp_sell": perp[ts][1],
            "oi_usd": oi[ts][0], "long_short": ls[ts][0],
        })
    return rows


def _pct(a: float, b: float) -> float | None:
    return round((a / b - 1) * 100, 2) if b else None


def _buy_pct(rows: list[dict], kind: str) -> float | None:
    b = sum(r[f"{kind}_buy"] for r in rows); s = sum(r[f"{kind}_sell"] for r in rows)
    return round(b / (b + s) * 100, 1) if b + s else None


def summarize(rows: list[dict], funding: float | None = None) -> dict | None:
    """Snapshot of the last hour, last 4 hours and last 24 hours, plus a plain-English read."""
    if len(rows) < 25:
        return None
    last, day = rows[-1], rows[-25:]
    snap = {
        "as_of": last["time_utc"] + " UTC",
        "price": last["close"],
        "price_chg_4h": _pct(last["close"], rows[-5]["close"]),
        "price_chg_24h": _pct(last["close"], rows[-25]["close"]),
        "oi_usd": last["oi_usd"],
        "oi_chg_4h": _pct(last["oi_usd"], rows[-5]["oi_usd"]),
        "oi_chg_24h": _pct(last["oi_usd"], rows[-25]["oi_usd"]),
        "spot_buy_pct_4h": _buy_pct(rows[-4:], "spot"),
        "perp_buy_pct_4h": _buy_pct(rows[-4:], "perp"),
        "spot_buy_pct_24h": _buy_pct(day[1:], "spot"),
        "perp_buy_pct_24h": _buy_pct(day[1:], "perp"),
        "long_short": last["long_short"],
        "funding_pct": round(funding * 100, 4) if funding is not None else None,
    }
    snap["reads"] = reads(snap)
    return snap


def reads(s: dict) -> list[str]:
    """Plain-English interpretation. Thresholds are rough, from ~30 days of data."""
    out = []
    for win in ("4h", "24h"):
        p, o = s[f"price_chg_{win}"], s[f"oi_chg_{win}"]
        if p is None or o is None:
            continue
        move = 1.5 if win == "4h" else 3
        if p <= -move and o <= -2:
            out.append(f"{win}: price down, open interest down: longs getting flushed (liquidations). Drops like this often bounce.")
        elif p <= -move and o >= 2:
            out.append(f"{win}: price down, open interest up: new shorts piling in. The drop has fuel.")
        elif p >= move and o >= 2:
            out.append(f"{win}: price up, open interest up: new longs piling in. The rally has fuel.")
        elif p >= move and o <= -2:
            out.append(f"{win}: price up, open interest down: shorts covering (squeeze). Rallies like this often fade.")
    sp, pp = s["spot_buy_pct_4h"], s["perp_buy_pct_4h"]
    if sp is not None and pp is not None:
        if sp - pp >= 4:
            out.append(f"Spot buyers stronger than futures ({sp:.0f}% vs {pp:.0f}% buys, 4h): real buying absorbing the selling.")
        elif pp - sp >= 4:
            out.append(f"Futures buyers stronger than spot ({pp:.0f}% vs {sp:.0f}% buys, 4h): leveraged buying, less solid.")
    ls = s["long_short"]
    if ls is not None:
        if ls >= 2.5:
            out.append(f"Crowd is heavily long ({ls:.2f} long accounts per short). Context only, not a timing signal.")
        elif ls <= 1.0:
            out.append(f"Crowd is short ({ls:.2f} long accounts per short). Context only, not a timing signal.")
    f = s["funding_pct"]
    if f is not None:
        if f >= 0.03:
            out.append(f"Funding is high (+{f:.3f}% per 8h): longs are paying a lot to stay in.")
        elif f <= -0.01:
            out.append(f"Funding is negative ({f:.3f}% per 8h): shorts are paying longs.")
    return out or ["Nothing unusual: no strong push from either side."]


def record(coin: str, rows: list[dict], directory: str = HISTORY_DIR) -> int:
    """Append hours not yet in data/orderflow_<coin>.csv. Returns the number of rows added."""
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"orderflow_{coin}.csv")
    last_ts = 0
    if os.path.exists(path):
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                last_ts = max(last_ts, int(r["ts"]))
    new = [r for r in rows if r["ts"] > last_ts]
    if new:
        exists = os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            if not exists:
                w.writeheader()
            w.writerows(new)
    return len(new)


def refresh(coin: str) -> None:
    """Fetch at most every MAX_AGE seconds. Errors keep the last good snapshot."""
    entry = _cache.setdefault(coin, {"t": 0, "snap": None})
    if time.time() - entry["t"] < MAX_AGE:
        return
    entry["t"] = time.time()
    try:
        rows = fetch_hours(coin)
        try:
            funding = float(_get("public/funding-rate", instId=f"{coin}-USDT-SWAP")[0]["fundingRate"])
        except Exception:
            funding = None
        entry["snap"] = summarize(rows, funding) or entry["snap"]
        record(coin, rows)
    except Exception:
        pass  # never break trading over display data


def cached(coin: str) -> dict | None:
    return _cache.get(coin, {}).get("snap")


# --- phone alerts -------------------------------------------------------------
# Sharper thresholds than the dashboard reads: only moves worth acting on reach Telegram.
# You decide the entry and size; the bot does not trade on these.
ALERT_COOLDOWN = 6 * 3600  # the same kind of alert at most once per 6h per coin
_sent: dict = {}           # (coin, key) -> last sent time


def alerts(s: dict | None) -> list[tuple[str, str]]:
    """(key, message) for sharp order-flow setups in the last 4 hours."""
    if not s:
        return []
    p, o, ls = s["price_chg_4h"], s["oi_chg_4h"], s["long_short"]
    if p is None or o is None:
        return []
    crowd = f" Crowd {ls:.2f} long per short." if ls is not None else ""
    px = f"{s['price']:g}"
    out = []
    if p <= -2 and o >= 3:
        out.append(("short_fuel", f"📉 Shorts piling in at {px}: price {p:+.1f}% while open interest {o:+.1f}% (4h). "
                                  f"Momentum down: shorts have fuel, longs are risky here. (Held on 30 days of hourly data; not on daily.){crowd}"))
    if p <= -2 and o <= -3:
        out.append(("long_flush", f"🧹 Longs flushed at {px}: price {p:+.1f}%, open interest {o:+.1f}% (4h). "
                                  f"Liquidations, not new selling: bounce zone. Don't chase shorts here; take short profits. "
                                  f"(Best-tested signal: big flushes bounced next day ~4 times in 5 over 180 days.){crowd}"))
    if p >= 2 and o <= -3:
        out.append(("squeeze", f"🎯 Short squeeze at {px}: price {p:+.1f}% while open interest {o:+.1f}% (4h). "
                               f"Shorts covering, not new buyers. Watch for it to stall before shorting: "
                               f"on 180 days of data these did not reliably fade right away.{crowd}"))
    if p >= 2 and o >= 3:
        out.append(("long_fuel", f"📈 Longs piling in at {px}: price {p:+.1f}% while open interest {o:+.1f}% (4h). "
                                 f"Momentum up: shorts are risky here. (Big ones kept rising next day ~3 times in 5.){crowd}"))
    if ls is not None and ls >= 3:
        out.append(("crowd_long", f"👥 Crowd very long at {px}: {ls:.2f} long accounts per short. Context only: not a timing signal on its own."))
    return out


def new_alerts(coin: str) -> list[str]:
    """Alerts not sent for this coin within the cooldown."""
    now, msgs = time.time(), []
    for key, text in alerts(cached(coin)):
        if now - _sent.get((coin, key), 0) >= ALERT_COOLDOWN:
            _sent[(coin, key)] = now
            msgs.append(text)
    return msgs
