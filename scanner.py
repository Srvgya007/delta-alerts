#!/usr/bin/env python3
"""Delta Exchange India: 50-EMA alert scanner.

Reads public market data only (no account, no API keys, no trading) and sends
a Telegram message when a perpetual contract

  * closes across its 50 EMA (up or down), or
  * pulls back to its 50 EMA while trending,

on each configured timeframe. Standard library only, so it runs anywhere
Python 3.9+ is installed.

Usage:
    python3 scanner.py --state state.json            # scan and send alerts
    python3 scanner.py --state state.json --dry-run  # scan and print, send nothing
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

DELTA_API = os.environ.get("DELTA_API_BASE", "https://api.india.delta.exchange/v2")
TELEGRAM_API = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org")
HERE = os.path.dirname(os.path.abspath(__file__))

RES_SECONDS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
               "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600, "1d": 86400}

DEFAULT_CONFIG = {
    "timeframes": ["15m", "1h", "4h"],
    "ema_length": 50,
    "atr_length": 14,
    # Skip contracts that traded less than this (USD) in the last 24 hours.
    "min_turnover_usd": 100000,
    "exclude_symbols": [],
    "only_symbols": [],
    "history_candles": 500,
    "min_closed_candles": 120,
    # How many of the latest closed candles to check for a cross. More than 1
    # lets a late scan still report a cross it would otherwise have missed.
    "cross_lookback": {"15m": 2, "1h": 1, "4h": 1},
    # A cross is tagged "choppy" when price has crossed this many times
    # within the last chop_window closed candles.
    "chop_window": 20,
    "chop_crosses": 3,
    "pullback": {
        "min_trend_candles": 10,   # closes on one side of the EMA before the pullback
        "min_gap_candles": 5,      # candles away from the EMA since the last touch
        "zone_atr": 0.25,          # "near the EMA" = within this many ATRs
        "extension_atr": 1.5,      # price must first have moved this many ATRs away
    },
    # Alerts for candles that closed longer ago than this are skipped (this only
    # happens on the very first run or after an outage). Live pullbacks are always sent.
    "max_alert_age_minutes": 30,
    "max_workers": 8,
    "timezone_offset_minutes": 330,  # IST
    "timezone_label": "IST",
}


# --------------------------------------------------------------------------
# Indicators (pure functions; candles are oldest first)
# --------------------------------------------------------------------------

def ema_series(values, length):
    """Exponential moving average, seeded with the SMA of the first `length` values."""
    out = [None] * len(values)
    if len(values) < length:
        return out
    ema = sum(values[:length]) / length
    out[length - 1] = ema
    alpha = 2.0 / (length + 1)
    for i in range(length, len(values)):
        ema = alpha * values[i] + (1 - alpha) * ema
        out[i] = ema
    return out


def atr_series(high, low, close, length):
    """Average True Range (Wilder smoothing)."""
    n = len(close)
    out = [None] * n
    if n <= length:
        return out
    trs = [0.0] * n
    for i in range(1, n):
        trs[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
    atr = sum(trs[1:length + 1]) / length
    out[length] = atr
    for i in range(length + 1, n):
        atr = (atr * (length - 1) + trs[i]) / length
        out[i] = atr
    return out


def cross_at(close, ema, i):
    """'UP' if candle i closed above the EMA after candle i-1 closed at/below it,
    'DOWN' for the mirror case, else None."""
    if i < 1 or ema[i] is None or ema[i - 1] is None:
        return None
    if close[i - 1] <= ema[i - 1] and close[i] > ema[i]:
        return "UP"
    if close[i - 1] >= ema[i - 1] and close[i] < ema[i]:
        return "DOWN"
    return None


def pullback_at(high, low, close, ema, atr, i, params):
    """Pullback to the EMA at candle i.

    Returns 'UP' when an uptrend (closes above the EMA) has pulled back down
    to the EMA, 'DOWN' when a downtrend has rallied back up to it, else None.

    Rules, for the uptrend case (the downtrend case is the mirror image):
      1. the previous `min_trend_candles` candles all closed above the EMA;
      2. candle i traded into the zone: low <= EMA + zone_atr * ATR, and has
         not broken down through it: close >= EMA - zone_atr * ATR;
      3. it is a fresh pullback: since the last time price was in the zone
         (or since the cross that started the trend) there have been at least
         `min_gap_candles` candles, and price got at least `extension_atr`
         ATRs above the EMA during them.
    """
    m = params["min_trend_candles"]
    gap_needed = params["min_gap_candles"]
    zone = params["zone_atr"]
    ext_needed = params["extension_atr"]
    if i < m + 1 or ema[i] is None or atr[i - 1] is None or atr[i - 1] <= 0:
        return None
    for side in (1, -1):
        trending = True
        for j in range(i - m, i):
            if ema[j] is None or (close[j] - ema[j]) * side <= 0:
                trending = False
                break
        if not trending:
            continue
        band = zone * atr[i - 1]
        if side == 1:
            touched = low[i] <= ema[i] + band
            holding = close[i] >= ema[i] - band
        else:
            touched = high[i] >= ema[i] - band
            holding = close[i] <= ema[i] + band
        if not (touched and holding):
            return None
        # Walk back to the previous touch (or the start of the trend).
        gap = 0
        best = 0.0
        j = i - 1
        while j >= 1 and gap <= 500:
            if ema[j] is None or atr[j] is None or atr[j] <= 0:
                break
            if (close[j] - ema[j]) * side <= 0:
                break
            band_j = zone * atr[j]
            if side == 1:
                in_zone = low[j] <= ema[j] + band_j
                dist = (high[j] - ema[j]) / atr[j]
            else:
                in_zone = high[j] >= ema[j] - band_j
                dist = (ema[j] - low[j]) / atr[j]
            if in_zone:
                break
            best = max(best, dist)
            gap += 1
            j -= 1
        if gap >= gap_needed and best >= ext_needed:
            return "UP" if side == 1 else "DOWN"
        return None
    return None


# --------------------------------------------------------------------------
# Delta Exchange public data
# --------------------------------------------------------------------------

def http_json(url, data=None, retries=3, timeout=30):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers={
                "Accept": "application/json", "User-Agent": "delta-alerts/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as err:
            last = "HTTP %s" % err.code
            if err.code == 429:
                time.sleep(5 * (attempt + 1))
            elif 400 <= err.code < 500:
                break
            else:
                time.sleep(1.5 * (attempt + 1))
        except Exception as err:  # timeouts, connection resets
            last = type(err).__name__
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(last or "request failed")


def fetch_tickers():
    url = DELTA_API + "/tickers?" + urllib.parse.urlencode({"contract_types": "perpetual_futures"})
    return http_json(url)["result"]


def fetch_candles(symbol, resolution, count, now):
    """Candles for one contract, oldest first (the last one may still be forming)."""
    q = {"symbol": symbol, "resolution": resolution,
         "start": now - count * RES_SECONDS[resolution], "end": now}
    rows = http_json(DELTA_API + "/history/candles?" + urllib.parse.urlencode(q))["result"]
    rows = [r for r in rows if r.get("close") is not None]
    rows.sort(key=lambda r: r["time"])
    return rows


def decimals_for(tick_size):
    """Number of decimals to print for a contract, from its tick size."""
    try:
        s = ("%.12f" % float(tick_size)).rstrip("0")
        return max(0, min(10, len(s.split(".")[1]) if "." in s else 0))
    except Exception:
        return 4


# --------------------------------------------------------------------------
# Detection for one contract on one timeframe
# --------------------------------------------------------------------------

def analyse(symbol, timeframe, candles, now, cfg):
    """Return the list of events for one contract/timeframe.

    Each event: {symbol, tf, kind, candle_time, price, ema, live, choppy}
      kind: CROSS_UP | CROSS_DOWN | PULLBACK_UP | PULLBACK_DOWN
    """
    step = RES_SECONDS[timeframe]
    n_closed = sum(1 for c in candles if c["time"] + step <= now)
    if n_closed < cfg["min_closed_candles"]:
        return []
    high = [c["high"] for c in candles]
    low = [c["low"] for c in candles]
    close = [c["close"] for c in candles]
    ema = ema_series(close, cfg["ema_length"])
    atr = atr_series(high, low, close, cfg["atr_length"])
    last_closed = n_closed - 1
    forming = n_closed if len(candles) > n_closed else None
    events = []

    # --- crosses: only on closed candles --------------------------------
    lookback = int(cfg["cross_lookback"].get(timeframe, 1))
    cross_candle = None
    for i in range(last_closed, max(last_closed - lookback, 0), -1):
        direction = cross_at(close, ema, i)
        if direction:
            window = range(max(1, i - cfg["chop_window"] + 1), i + 1)
            n_cross = sum(1 for j in window if cross_at(close, ema, j))
            events.append({
                "symbol": symbol, "tf": timeframe, "kind": "CROSS_" + direction,
                "candle_time": candles[i]["time"], "price": close[i], "ema": ema[i],
                "live": False, "choppy": n_cross if n_cross >= cfg["chop_crosses"] else 0,
            })
            cross_candle = i
            break

    # --- pullbacks: the forming candle first, then the last closed one ---
    for i in (forming, last_closed):
        if i is None or i == cross_candle:
            continue
        direction = pullback_at(high, low, close, ema, atr, i, cfg["pullback"])
        if direction:
            events.append({
                "symbol": symbol, "tf": timeframe, "kind": "PULLBACK_" + direction,
                "candle_time": candles[i]["time"], "price": close[i], "ema": ema[i],
                "live": i == forming, "choppy": 0,
            })
            break
    return events


def scan(cfg, now=None, log=print):
    now = int(now or time.time())
    tickers = fetch_tickers()
    only = set(cfg.get("only_symbols") or [])
    exclude = set(cfg.get("exclude_symbols") or [])
    universe = []
    for t in tickers:
        sym = t.get("symbol")
        if not sym or sym in exclude or (only and sym not in only):
            continue
        if t.get("product_trading_status") not in (None, "operational"):
            continue
        turnover = float(t.get("turnover_usd") or 0)
        if not only and turnover < cfg["min_turnover_usd"]:
            continue
        universe.append({"symbol": sym, "turnover": turnover,
                         "decimals": decimals_for(t.get("tick_size"))})
    universe.sort(key=lambda u: -u["turnover"])
    jobs = [(u, tf) for u in universe for tf in cfg["timeframes"]]

    def work(job):
        u, tf = job
        try:
            candles = fetch_candles(u["symbol"], tf, cfg["history_candles"], now)
            evs = analyse(u["symbol"], tf, candles, now, cfg)
            for e in evs:
                e["turnover"] = u["turnover"]
                e["decimals"] = u["decimals"]
            return evs, None
        except Exception as err:
            return [], "%s %s: %s" % (u["symbol"], tf, err)

    events, errors = [], []
    with ThreadPoolExecutor(max_workers=cfg["max_workers"]) as pool:
        for evs, err in pool.map(work, jobs):
            events.extend(evs)
            if err:
                errors.append(err)
    log("Scanned %d contracts x %d timeframes (%d of %d listed pass the liquidity filter); %d errors"
        % (len(universe), len(cfg["timeframes"]), len(universe), len(tickers), len(errors)))
    for err in errors[:10]:
        log("  error: " + err)
    return events, errors, len(jobs)


# --------------------------------------------------------------------------
# De-duplication, message, Telegram
# --------------------------------------------------------------------------

def state_key(event):
    return "%s|%s|%s" % (event["symbol"], event["tf"], "X" if event["kind"].startswith("CROSS") else "P")


def filter_new(events, state):
    """Keep only events not alerted before."""
    sent = state.setdefault("sent", {})
    return [e for e in events if e["candle_time"] > int(sent.get(state_key(e), 0))]


def split_fresh(events, now, max_age_seconds):
    """Separate events worth alerting from ones whose candle closed too long ago."""
    fresh, stale = [], []
    for e in events:
        closed_at = e["candle_time"] + RES_SECONDS[e["tf"]]
        if not e.get("live") and now - closed_at > max_age_seconds:
            stale.append(e)
        else:
            fresh.append(e)
    return fresh, stale


def mark_sent(events, state, now):
    sent = state.setdefault("sent", {})
    for e in events:
        sent[state_key(e)] = int(e["candle_time"])
    cutoff = now - 14 * 86400  # forget entries older than two weeks
    for key in [k for k, v in sent.items() if int(v) < cutoff]:
        del sent[key]
    state["updated"] = int(now)


def fmt_price(value, decimals):
    return ("{:,.%df}" % decimals).format(value)


LINE = {
    "CROSS_UP": "⬆️ {sym} crossed ABOVE — close {price} (EMA {ema}){tag}",
    "CROSS_DOWN": "⬇️ {sym} crossed BELOW — close {price} (EMA {ema}){tag}",
    "PULLBACK_UP": "↩️ {sym} pulled back to EMA in UPTREND — {price} (EMA {ema})",
    "PULLBACK_DOWN": "↪️ {sym} pulled back to EMA in DOWNTREND — {price} (EMA {ema})",
}
KIND_ORDER = {"CROSS_UP": 0, "CROSS_DOWN": 1, "PULLBACK_UP": 2, "PULLBACK_DOWN": 3}


def build_messages(events, now, cfg, limit=3800):
    """Group events by timeframe (biggest first) into Telegram-sized messages."""
    if not events:
        return []
    local = time.gmtime(now + cfg["timezone_offset_minutes"] * 60)
    header = "\U0001f514 50 EMA alerts · %s %s" % (time.strftime("%H:%M", local), cfg["timezone_label"])
    order = sorted(cfg["timeframes"], key=lambda tf: -RES_SECONDS[tf])
    lines = [header]
    for tf in order:
        group = [e for e in events if e["tf"] == tf]
        if not group:
            continue
        group.sort(key=lambda e: (KIND_ORDER[e["kind"]], -e.get("turnover", 0)))
        lines.append("")
        lines.append("— %s —" % tf)
        for e in group:
            d = e.get("decimals", 4)
            tag = " · choppy, %d crosses in %d candles" % (e["choppy"], cfg["chop_window"]) if e.get("choppy") else ""
            lines.append(LINE[e["kind"]].format(sym=e["symbol"], price=fmt_price(e["price"], d),
                                                ema=fmt_price(e["ema"], d), tag=tag))
    messages, current = [], ""
    for line in lines:
        if current and len(current) + len(line) + 1 > limit:
            messages.append(current)
            current = header + " (cont.)"
        current = line if not current else current + "\n" + line
    if current:
        messages.append(current)
    return messages


def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID secrets are not set")
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text,
                                   "disable_web_page_preview": "true"}).encode()
    try:
        body = http_json("%s/bot%s/sendMessage" % (TELEGRAM_API, token), data=data, retries=3)
    except RuntimeError as err:
        raise RuntimeError("Telegram send failed (%s)" % err)
    if not body.get("ok"):
        raise RuntimeError("Telegram send failed (%s)" % body.get("description"))


def load_config(path):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if path and os.path.exists(path):
        with open(path) as fh:
            user = json.load(fh)
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
    for tf in cfg["timeframes"]:
        if tf not in RES_SECONDS:
            raise SystemExit("Unknown timeframe in config: %s" % tf)
    return cfg


def main(argv=None):
    ap = argparse.ArgumentParser(description="Delta Exchange 50-EMA alert scanner")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--dry-run", action="store_true", help="print alerts, send nothing, save nothing")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    state = {}
    if os.path.exists(args.state):
        try:
            with open(args.state) as fh:
                state = json.load(fh) or {}
        except Exception:
            state = {}
    first_run = not state.get("started")
    now = int(time.time())

    def save_state():
        with open(args.state, "w") as fh:
            json.dump(state, fh, sort_keys=True)

    try:
        events, errors, n_jobs = scan(cfg, now)
        if n_jobs and len(errors) > n_jobs / 2:
            raise RuntimeError("more than half of the data requests failed (%s)" % errors[0])
    except Exception as err:
        print("FAILED: could not read Delta market data: %s" % err)
        # Tell the user on Telegram, at most once an hour.
        if not args.dry_run and now - int(state.get("last_error_alert", 0)) >= 3600:
            try:
                send_telegram("\u26a0\ufe0f Scanner could not read Delta's market data just now. "
                              "It retries automatically every few minutes.")
                state["last_error_alert"] = now
                save_state()
            except Exception as err2:
                print("Also could not send the warning: %s" % err2)
        return 1

    new = filter_new(events, state)
    fresh, stale = split_fresh(new, now, cfg["max_alert_age_minutes"] * 60)
    print("%d events found: %d new to alert, %d too old to alert" % (len(events), len(fresh), len(stale)))
    messages = build_messages(fresh, now, cfg)
    if first_run:
        hello = ("Scanner is live \u2705 Watching every liquid Delta perpetual on %s."
                 % ", ".join(cfg["timeframes"]))
        if messages:
            messages[0] = hello + "\n\n" + messages[0]
        else:
            messages = [hello + "\nNo alerts right now."]

    if args.dry_run:
        for m in messages:
            print("\n" + m)
        return 0

    for m in messages:
        send_telegram(m)
    if new or first_run:
        mark_sent(new, state, now)
        state["started"] = True
        save_state()
    print("Sent %d message(s)." % len(messages))
    return 0


if __name__ == "__main__":
    sys.exit(main())
