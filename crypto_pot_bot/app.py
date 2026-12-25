"""Crypto Pot Bot — simulation dashboard + paper-trading bot. Stdlib only.

Run:  python app.py   ->  http://localhost:8000
Live trading is intentionally NOT wired yet (no API keys); simulation first.
"""
import json, os, sqlite3, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, parse_qs

import market as mkt
import news as newsmod
from bot_engine import (evaluate, target_weights, decide_targets, replay, select_picks, forecast,
                        stop_exit, market_regime, closed_candles, assess_candles, FEE)

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("POT_BOT_DB") or os.path.join(BASE, "data", "pot.db")  # add-on: /data/pot.db
STATIC = os.path.join(BASE, "static")
BIND_HOST = os.environ.get("POT_BOT_BIND", "127.0.0.1")  # configurable; local default loopback only
PORT = int(os.environ.get("POT_BOT_PORT", "8000"))
# Home Assistant ingress mode: only the ingress proxy (172.30.32.2) may connect,
# and only browser origins on the allowlist (or the proxied Host) may write.
INGRESS_MODE = os.environ.get("POT_BOT_INGRESS") == "1"
INGRESS_PEER = os.environ.get("POT_BOT_INGRESS_PEER", "172.30.32.2")
ALLOWED_ORIGINS = set()
for _o in os.environ.get("POT_BOT_ALLOWED_ORIGINS", "").split(","):
    _o = _o.strip()
    if _o:
        ALLOWED_ORIGINS.add((urlparse(_o if "://" in _o else "//" + _o).netloc or _o).lower())

DEFAULT_SETTINGS = {
    "simulation_on": "1",
    "poll_seconds": "300",
    "watchlist": "BTC,ETH,SOL",
    "max_per_coin": "0.6",
    "cash_reserve": "0.10",
    "allocation_mode": "auto",
    "max_picks": "5",
    "universe_size": "30",
    "buy_fee_pct": "0.10",
    "sell_fee_pct": "0.10",
    "slippage_pct": "0.10",
    "drift_band_pct": "8",
    "news_enabled": "1",   # 0 = news sentiment off everywhere live (like-for-like vs replay, which has no historical news)
    "dd_limit_pct": "30",  # drawdown kill switch: time-weighted DD % at/over which new buys stop until manual reset (0 = off)
}

def news_sentiment(coins, st=None):
    """Live news scores, or {} when news_enabled=0. Fail-soft to neutral {} (as before)."""
    st = st or get_settings()
    if st.get("news_enabled", "1") != "1": return {}
    try:
        return newsmod.coin_sentiment(coins)
    except Exception:
        return {}

def fee_rates(st=None):
    st = st or get_settings()
    def _f(k, d, lo=0.0, hi=5.0):
        try: return max(lo, min(hi, float(st.get(k, d))))
        except Exception: return d
    return (
        _f("buy_fee_pct", 0.10) / 100.0,
        _f("sell_fee_pct", 0.10) / 100.0,
        _f("slippage_pct", 0.10) / 100.0,
        _f("drift_band_pct", 8.0, 1.0, 25.0) / 100.0,
    )

# ---------- DB ----------
def db():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    c = db()
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS contributions(id INTEGER PRIMARY KEY AUTOINCREMENT,
          amount REAL, date TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS paper(id INTEGER PRIMARY KEY CHECK(id=1),
          cash REAL DEFAULT 0, holdings TEXT DEFAULT '{}', updated_at TEXT);
        CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts TEXT, coin TEXT, side TEXT, usd REAL, qty REAL, price REAL, reason TEXT);
        CREATE TABLE IF NOT EXISTS snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts TEXT, value REAL, cash REAL, invested REAL);
        CREATE TABLE IF NOT EXISTS pos_state(coin TEXT PRIMARY KEY, entry REAL,
          peak REAL, cooldown_until TEXT);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts TEXT, kind TEXT, coin TEXT, message TEXT);
        CREATE TABLE IF NOT EXISTS cash_flows(id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts TEXT, amount REAL);
        """)
        # migrations
        scols = [r[1] for r in c.execute("PRAGMA table_info(snapshots)")]
        if "holdings_usd" not in scols:
            c.execute("ALTER TABLE snapshots ADD COLUMN holdings_usd TEXT DEFAULT '{}'")
        tcols = [r[1] for r in c.execute("PRAGMA table_info(trades)")]
        if "fee" not in tcols:
            c.execute("ALTER TABLE trades ADD COLUMN fee REAL DEFAULT 0")
            c.execute("UPDATE trades SET fee = ROUND(usd * ?, 4)", (FEE,))
        if "realized_pnl" not in tcols:
            c.execute("ALTER TABLE trades ADD COLUMN realized_pnl REAL")
        pcols = [r[1] for r in c.execute("PRAGMA table_info(pos_state)")]
        if "cost_usd" not in pcols:
            c.execute("ALTER TABLE pos_state ADD COLUMN cost_usd REAL DEFAULT 0")
            # backfill cost_usd for existing pos_state rows
            row = c.execute("SELECT holdings FROM paper WHERE id=1").fetchone()
            h = json.loads((row["holdings"] if row else None) or "{}")
            for r in c.execute("SELECT coin, entry FROM pos_state"):
                q = h.get(r["coin"], 0)
                if q > 0 and r["entry"] > 0:
                    c.execute("UPDATE pos_state SET cost_usd=? WHERE coin=?", (round(q * r["entry"] / (1 - FEE), 4), r["coin"]))
        for k, v in DEFAULT_SETTINGS.items():
            c.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
        c.execute("INSERT OR IGNORE INTO paper(id,cash,holdings) VALUES(1,0,'{}')")
        c.commit()
    finally:
        c.close()

def get_settings():
    c = db()
    try:
        rows = {r["k"]: r["v"] for r in c.execute("SELECT k,v FROM settings")}
        return {**DEFAULT_SETTINGS, **rows}
    finally:
        c.close()

def set_setting(k, v):
    c = db()
    try:
        c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
        c.commit()
    finally:
        c.close()

ALERT_KINDS = {"stop", "kill_switch", "scan_failed", "no_poll"}
NO_POLL_ALERT_SECONDS = 900   # 15 min without a successful poll

def _send_webhook(kind, coin, message, ts):
    """Optional webhook: POST JSON to $POT_BOT_WEBHOOK_URL (Slack/Discord-style
    `text` field plus structured fields). Fail-soft: never breaks the bot.
    Note the app cannot notify about its own death — if the process is down,
    nothing runs to send this. An external dead-man's-switch is needed for that."""
    url = os.environ.get("POT_BOT_WEBHOOK_URL", "").strip()
    if not url: return
    payload = {"text": f"[Crypto Pot Bot] {kind} {message}", "kind": kind,
               "coin": coin or "", "message": message, "ts": ts}
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
    except Exception:
        pass

def record_event(kind, coin, message, conn=None):
    """Persist why something was skipped/alerted. Deduped per hour per
    (kind, coin, message) so a 5-min poll loop doesn't spam the log.
    Alert kinds also fire the optional webhook (only on a new row).
    Returns True if a new row was written."""
    now = datetime.now(timezone.utc)
    def _write(c):
        try:
            ago = (now - timedelta(hours=1)).isoformat()
            dup = c.execute("SELECT 1 FROM events WHERE kind=? AND coin=? AND message=? AND ts>? LIMIT 1",
                            (kind, coin or "", message, ago)).fetchone()
            if dup: return False
            c.execute("INSERT INTO events(ts,kind,coin,message) VALUES(?,?,?,?)",
                      (now.isoformat(), kind, coin or "", message))
            return True
        except Exception:
            return False
    if conn is not None:
        wrote = _write(conn)
    else:
        c = db()
        try:
            wrote = _write(c); c.commit()
        finally:
            c.close()
    if wrote and kind in ALERT_KINDS:
        _send_webhook(kind, coin, message, now.isoformat())
    return wrote

_STARTED_AT = time.time()

def check_no_poll_alert():
    """Alert if no successful poll for NO_POLL_ALERT_SECONDS while simulation
    is on. Called from the poll loop and overview (deduped hourly)."""
    if get_settings().get("simulation_on") != "1": return False
    with lock:
        last_ok = cache.get("last_poll_ok") or _STARTED_AT
    silent = time.time() - last_ok
    if silent > NO_POLL_ALERT_SECONDS:
        return record_event("no_poll", "",
            f"no successful poll for {int(silent // 60)} min (limit {NO_POLL_ALERT_SECONDS // 60} min) — check network/app")
    return False

def eval_block_reasons(ev):
    """Why an eval's coin is blocked from signal trades (live). Evals built
    before this gate existed (tests/cached) have no data_ok: fall back to
    the synthetic flag so old behaviour is unchanged for genuine data."""
    if ev is None: return ["incomplete: no eval"]
    if ev.get("data_ok") is False:
        return list(ev.get("data_reasons") or ["stale/incomplete data"])
    if ev.get("data_ok") is None and ev.get("synthetic"):
        return ["synthetic-only: close-only candles, no genuine OHLCV"]
    return []

def dd_limit_fraction(st=None):
    st = st or get_settings()
    try: return max(0.0, min(1.0, float(st.get("dd_limit_pct", 30)) / 100.0))
    except Exception: return 0.30

def _set_kv(c, k, v):
    c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

DD_KEYS = ("dd_unit", "dd_peak", "dd_last_value", "dd_last_flow_id",
           "kill_tripped", "kill_tripped_at", "kill_dd_pct")

def clear_dd_state(c):
    for k in DD_KEYS:
        c.execute("DELETE FROM settings WHERE k=?", (k,))
    c.execute("DELETE FROM cash_flows")

def _update_drawdown(c, value_now, st):
    """Unitized equity from snapshots, excluding cash flows (contributions/
    withdrawals are in cash_flows, recorded by the API). First call after
    init/reset only sets the baseline (unit=peak=1 at current value).
    Trips the kill switch (latched) at/over dd_limit_pct; 0 = off."""
    from bot_engine import tw_step
    kv = {r["k"]: r["v"] for r in c.execute("SELECT k,v FROM settings WHERE k IN (%s)"
                                            % ",".join("?" * len(DD_KEYS)), DD_KEYS)}
    last_flow_id = int(float(kv.get("dd_last_flow_id") or 0))
    row = c.execute("SELECT COALESCE(SUM(amount),0) s, COALESCE(MAX(id),0) m FROM cash_flows WHERE id>?",
                    (last_flow_id,)).fetchone()
    flow, max_flow_id = float(row["s"] or 0), int(row["m"] or last_flow_id)
    if "dd_unit" not in kv:
        _set_kv(c, "dd_unit", 1.0); _set_kv(c, "dd_peak", 1.0)
        _set_kv(c, "dd_last_value", value_now); _set_kv(c, "dd_last_flow_id", max_flow_id)
        return {"unit": 1.0, "peak": 1.0, "dd_pct": 0.0, "tripped": kv.get("kill_tripped") == "1"}
    unit = tw_step(float(kv["dd_unit"]), float(kv.get("dd_last_value") or 0), value_now, flow)
    peak = max(float(kv.get("dd_peak") or 1.0), unit)
    dd = (peak - unit) / peak if peak > 0 else 0.0
    _set_kv(c, "dd_unit", round(unit, 8)); _set_kv(c, "dd_peak", round(peak, 8))
    _set_kv(c, "dd_last_value", value_now); _set_kv(c, "dd_last_flow_id", max_flow_id)
    limit = dd_limit_fraction(st)
    tripped = kv.get("kill_tripped") == "1"
    if limit > 0 and not tripped and dd >= limit:
        tripped = True
        _set_kv(c, "kill_tripped", "1")
        _set_kv(c, "kill_tripped_at", datetime.now(timezone.utc).isoformat())
        _set_kv(c, "kill_dd_pct", round(dd * 100, 2))
        record_event("kill_switch", "", f"drawdown kill switch tripped: time-weighted DD {dd*100:.1f}% >= limit {limit*100:.0f}% — new buys blocked until manual reset (holdings not sold by the switch; stops still run)", conn=c)
    return {"unit": unit, "peak": peak, "dd_pct": round(dd * 100, 2), "tripped": tripped}

def reset_kill_switch():
    """Manual reset: clear the latch and rebase the peak to current unit
    equity so a still-depressed pot does not instantly re-trip."""
    c = db()
    try:
        kv = {r["k"]: r["v"] for r in c.execute("SELECT k,v FROM settings WHERE k IN ('dd_unit','kill_tripped')")}
        unit = kv.get("dd_unit") or "1.0"
        _set_kv(c, "kill_tripped", "0"); _set_kv(c, "dd_peak", unit)
        c.execute("DELETE FROM settings WHERE k IN ('kill_tripped_at','kill_dd_pct')")
        record_event("kill_reset", "", "drawdown kill switch manually reset; peak rebased to current unit equity", conn=c)
        c.commit()
    finally:
        c.close()

def kill_switch_state(st=None):
    st = st or get_settings()
    return {"tripped": st.get("kill_tripped") == "1",
            "tripped_at": st.get("kill_tripped_at") or None,
            "dd_pct": float(st.get("kill_dd_pct") or 0) if st.get("kill_tripped") == "1" else None,
            "dd_limit_pct": dd_limit_fraction(st) * 100,
            "unit": float(st.get("dd_unit") or 1.0), "peak": float(st.get("dd_peak") or 1.0)}

def sensor_payload():
    """Lightweight HA sensor values from cache/DB only (no replay, no scan):
    pot value, current time-weighted drawdown %, kill-switch state, last poll."""
    st = get_settings(); ks = kill_switch_state(st)
    peak = ks.get("peak") or 1.0
    dd_pct = max(0.0, (peak - ks.get("unit", peak)) / peak * 100) if peak else 0.0
    with lock:
        prices = dict(cache.get("prices") or {}); prices.update(cache.get("pick_prices") or {})
        last_ok = cache.get("last_poll_ok")
    c = db()
    try:
        row = c.execute("SELECT cash, holdings FROM paper WHERE id=1").fetchone()
        cash = (row["cash"] or 0.0) if row else 0.0
        holdings = json.loads((row["holdings"] if row else None) or "{}")
    finally:
        c.close()
    missing = [cn for cn, q in holdings.items() if q > 1e-9 and cn not in prices]
    if missing:
        try:
            extra, _ = mkt.fetch_prices(missing); prices.update(extra)
        except Exception:
            pass
    value = cash + sum(q * prices.get(cn, 0) for cn, q in holdings.items() if q > 1e-9)
    return {"pot_value": round(value, 2), "drawdown_pct": round(dd_pct, 2),
            "kill_switch_tripped": bool(ks["tripped"]), "kill_switch_dd_pct": ks["dd_pct"],
            "kill_switch_limit_pct": ks["dd_limit_pct"],
            "last_poll_ok": datetime.fromtimestamp(last_ok, tz=timezone.utc).isoformat() if last_ok else None}

def push_ha_sensors(payload=None, token=None, base_url=None):
    """Push sensor states to Home Assistant's REST API (add-on runtime). Token
    comes from env (HA_TOKEN option or Supervisor token) — never in code/image.
    Fail-soft per entity; returns True if every state was accepted."""
    token = token or os.environ.get("HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return False
    base = (base_url or os.environ.get("HA_API_URL") or "http://supervisor/core").rstrip("/")
    payload = payload if payload is not None else sensor_payload()
    states = [
        ("sensor.crypto_pot_value", payload["pot_value"],
         {"unit_of_measurement": "USD", "friendly_name": "Crypto Pot Value"}),
        ("sensor.crypto_pot_drawdown", payload["drawdown_pct"],
         {"unit_of_measurement": "%", "friendly_name": "Crypto Pot Drawdown"}),
        ("sensor.crypto_pot_kill_switch", "tripped" if payload["kill_switch_tripped"] else "clear",
         {"friendly_name": "Crypto Pot Kill Switch"}),
        ("sensor.crypto_pot_last_poll", payload["last_poll_ok"] or "never",
         {"friendly_name": "Crypto Pot Last Poll"}),
    ]
    ok = True
    for entity, state, attrs in states:
        try:
            req = urllib.request.Request(
                f"{base}/api/states/{entity}", method="POST",
                data=json.dumps({"state": state, "attributes": attrs}).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                r.read()
        except Exception:
            ok = False
    return ok

def ha_sensor_loop():
    while not stop_flag.is_set():
        try:
            push_ha_sensors()
        except Exception:
            pass
        stop_flag.wait(60)

# ---------- shared cache / bot state ----------
lock = threading.Lock()
cache = {"candles_daily": {}, "candles_hourly": {}, "prices": {}, "evals": {},
         "source": "-", "last_poll": None, "last_poll_ok": None, "last_error": None, "poll_count": 0,
         "next_in": 0, "mode_reason": "calm — base interval", "fetched_at": None,
         "picks": None, "picks_at": None, "universe_count": 0, "pick_prices": {},  # None = no valid scan yet/failed; [] = scan chose nothing
         "scanning": False, "regime": None}
stop_flag = threading.Event()
rebalance_lock = threading.Lock()

def coins_list():
    out = []
    for x in get_settings().get("watchlist", "BTC,ETH,SOL").split(","):
        c = x.strip().upper().removesuffix("USDT")
        if mkt.is_supported(c) and c not in out: out.append(c)
    return out or ["BTC", "ETH", "SOL"]

def rebalance_soon(force_scan=False):
    """Invest fresh contributions immediately instead of waiting for the next poll.
    In auto mode a fresh contribution also triggers a full universe re-scan,
    so new money goes to whatever the bot judges best *now*."""
    def _run():
        try:
            load_market(force=True)
            if get_settings().get("allocation_mode") == "auto":
                scan_universe(force=force_scan)
            paper_rebalance(force_fresh=force_scan)
        except Exception as e:
            with lock: cache["last_error"] = str(e)
    threading.Thread(target=_run, daemon=True).start()

def load_market(force=False):
    """Fetch daily (for replay/signals) + hourly (for live) + prices. Cached 10 min."""
    now = time.time()
    with lock:
        if not force and cache["fetched_at"] and now - cache["fetched_at"] < 600 and cache["candles_daily"]:
            return
    coins = coins_list()
    daily, hourly, srcs = {}, {}, []
    for cn in coins:
        try:
            d, s = mkt.fetch_candles(cn, "1d", 365); daily[cn] = d; srcs.append(s)
        except Exception as e:
            daily[cn] = []
            with lock: cache["last_error"] = f"{cn} daily: {e}"
        try:
            h, s = mkt.fetch_candles(cn, "1h", 200); hourly[cn] = h
        except Exception:
            hourly[cn] = daily[cn][-48:]
    prices, psrc = mkt.fetch_prices(coins)
    sent = news_sentiment(coins)
    evals = {}
    for cn in coins:
        use_hourly = len(hourly.get(cn, [])) >= 100
        raw_hist = hourly[cn] if use_hourly else daily.get(cn, [])
        hist = closed_candles(raw_hist, bar_hours=1 if use_hourly else 24)
        ev = evaluate(hist, unit="h" if use_hourly else "d") if hist else {"score": 0, "action": "HOLD", "reasons": ["no data"], "rsi": 50}
        # Always compute daily ATR% & 24h change consistently for stops and display
        d_closed = closed_candles(daily.get(cn, []), bar_hours=24)
        if len(d_closed) >= 20:
            ev_d = evaluate(d_closed[-120:], unit="d")
            ev["atr_daily_pct"] = ev_d.get("atr_pct", ev.get("atr_pct", 3))
        else:
            ev["atr_daily_pct"] = ev.get("atr_pct", 3)
        # Freshness gate for signal trades (stops use live prices, see README).
        _a = assess_candles(hist, bar_hours=1 if use_hourly else 24,
                            as_of_ms=int(time.time() * 1000)) if hist else \
            {"ok": False, "reasons": ["incomplete: no candles"], "last_t": None}
        ev["data_ok"] = _a["ok"]; ev["data_reasons"] = _a["reasons"]
        ev["last_candle_t"] = _a.get("last_t")
        if cn in prices:
            ev["price"] = prices[cn]
            if len(hourly.get(cn, [])) >= 24:
                p24 = hourly[cn][-24]["c"]
                if p24 > 0:
                    ev["change24h"] = (prices[cn] / p24 - 1) * 100
        n = sent.get(cn, {"score": 0.0, "count": 0, "headlines": []})
        dcloses = [x["c"] for x in d_closed] if d_closed else [x["c"] for x in daily.get(cn, [])]
        if cn in prices and dcloses:
            dcloses_live = dcloses + [prices[cn]]
        else:
            dcloses_live = dcloses
        est, conf = forecast(dcloses_live, ev, n["score"]) if len(dcloses_live) >= 30 else (0.0, 0.0)
        ev.update({"news_score": n["score"], "news_count": n["count"],
                   "headlines": n["headlines"], "estimate_7d_pct": est,
                   "confidence": conf,
                   "change7d": round((dcloses_live[-1] / dcloses_live[-8] - 1) * 100, 2) if len(dcloses_live) > 7 else 0})
        evals[cn] = ev
    with lock:
        cache.update(candles_daily=daily, candles_hourly=hourly, prices=prices,
                     evals=evals, source=psrc if prices else (srcs[0] if srcs else "-"),
                     fetched_at=now)

def adaptive_interval():
    """Fancy-but-cheap polling: fast only when it matters."""
    st = get_settings(); base = int(st.get("poll_seconds", 300))
    with lock:
        evals = dict(cache.get("evals", {}))
    fast_reasons = []
    for cn, e in evals.items():
        if e.get("atr_pct", 0) >= 3.0: fast_reasons.append(f"{cn} volatility elevated (ATR {e['atr_pct']}%)")
        if 0.15 <= e.get("score", 0) < 0.45: fast_reasons.append(f"{cn} signal near BUY threshold ({e['score']})")
        if abs(e.get("change24h", 0)) >= 6: fast_reasons.append(f"{cn} moved {e['change24h']:.1f}% in 24h")
    if st.get("simulation_on") != "1":
        return base, "paused — simulation OFF"
    if fast_reasons:
        return min(base, 30), "fast mode: " + "; ".join(fast_reasons[:2])
    calm = max(base, 300)
    return calm, f"calm — {calm}s base interval (signals settle on closed hourly candles)"

def cooldown_coins():
    """Coins stopped out recently (Freqtrade-style protection cooldown, 7d)."""
    out = []
    c = db()
    try:
        for r in c.execute("SELECT coin, cooldown_until FROM pos_state WHERE cooldown_until != ''"):
            try:
                if datetime.fromisoformat(r["cooldown_until"]).astimezone(timezone.utc) > datetime.now(timezone.utc):
                    out.append(r["coin"])
            except Exception: pass
    finally:
        c.close()
    return out

def _current_portfolio_weights(prices):
    c = db()
    try:
        row = c.execute("SELECT cash, holdings FROM paper WHERE id=1").fetchone()
        if not row: return {}
        cash = row["cash"] or 0.0
        holdings = json.loads(row["holdings"] or "{}")
    finally:
        c.close()
    total = cash + sum(q * prices.get(cn, 0) for cn, q in holdings.items() if q > 0)
    if total <= 0: return {}
    return {cn: (q * prices.get(cn, 0)) / total for cn, q in holdings.items() if q * prices.get(cn, 0) > 0.01}

def repick_window_seconds(regime_scale=1.0):
    """Live auto re-pick cadence: 7 days risk-on / 14 days risk-off, matching
    the tested replay default repick_gaps=(7, 14). This only gates how often
    scan_universe re-picks; stops are still checked every poll
    (paper_rebalance runs independently of the scan cache)."""
    scale = 1.0 if regime_scale is None else regime_scale
    return (14 if scale < 1 else 7) * 24 * 3600

def scan_universe(force=False):
    """Scan the fixed 9-coin historical universe (same as replay:
    market.FIXED_HISTORICAL_UNIVERSE), score on closed daily technicals +
    news sentiment + 7d price-change estimate, and pick the best
    uncorrelated few net of fees. Cached 7d (14d risk-off) unless forced."""
    with lock:
        if cache["scanning"]: return cache["picks"]
        _scale = 1.0
        if cache.get("regime"):
            _scale = cache["regime"].get("scale", 1)
        elif cache.get("picks"):
            _scale = cache["picks"][0].get("regime_scale", 1)
        _win = repick_window_seconds(_scale)
        fresh = cache["picks_at"] and (time.time() - cache["picks_at"] < _win)
        if not force and fresh and cache["picks"] is not None: return cache["picks"]
        cache["scanning"] = True
    st = get_settings()
    buy_fee, sell_fee, slippage, _ = fee_rates(st)
    try:
        from concurrent.futures import ThreadPoolExecutor
        coins = list(mkt.FIXED_HISTORICAL_UNIVERSE)  # same 9-coin universe as replay (no strategy-logic change)
        vols = mkt.volume_map(coins)
        def fetch(cn):
            try:
                candles, _s = mkt.fetch_candles(cn, "1d", 120)
                return cn, candles
            except Exception:
                return cn, []
        with ThreadPoolExecutor(max_workers=8) as ex:
            fetched = dict(ex.map(fetch, coins))
        sent = news_sentiment(coins, st)
        data = {}
        for cn in coins:
            candles = closed_candles(fetched.get(cn, []), bar_hours=24)
            if len(candles) < 60: continue
            _a = assess_candles(candles, bar_hours=24, as_of_ms=int(time.time() * 1000))
            if not _a["ok"]:   # stale/incomplete/synthetic-only: never a pick
                record_event("data_skip", cn, "scan excluded: " + "; ".join(_a["reasons"]))
                continue
            data[cn] = {"eval": evaluate(candles, unit="d"), "closes": [x["c"] for x in candles],
                        "volume": vols.get(cn, 0), "news": sent.get(cn)}
        try:
            positioning = mkt.fetch_positioning(list(data.keys()))
        except Exception:
            positioning = {}
        for cn in data: data[cn]["positioning"] = positioning.get(cn, {})
        cur_prices, _ = mkt.fetch_prices(list(data.keys())) if data else ({}, "")
        cur_w = _current_portfolio_weights(cur_prices)
        picks = select_picks(data, max_coins=int(st.get("max_picks", 5)),
                             max_per_coin=min(0.35, float(st.get("max_per_coin", 0.35))),
                             cash_reserve=float(st.get("cash_reserve", 0.10)),
                             exclude=cooldown_coins(),
                             buy_fee=buy_fee, sell_fee=sell_fee, slippage=slippage,
                             current_weights=cur_w,
                             risk_off_floor=0.35)  # same floor as replay default; severe risk-off invests at 35% of budget, not all-cash
        pick_prices = {p["coin"]: cur_prices[p["coin"]] for p in picks if p["coin"] in cur_prices}
        missing = [p["coin"] for p in picks if p["coin"] not in pick_prices]
        if missing:
            extra, _ = mkt.fetch_prices(missing)
            pick_prices.update(extra)
        for p in picks: p["price"] = pick_prices.get(p["coin"])
        with lock:
            cache.update(picks=picks, picks_at=time.time(), universe_count=len(data),
                         pick_prices=pick_prices, scanning=False,
                         regime=market_regime({c: v["eval"] for c, v in data.items()}))
        return picks
    except Exception as e:
        with lock: cache.update(last_error=f"universe scan: {e}", scanning=False)
        record_event("scan_failed", "", f"universe scan failed: {e}")
        return cache.get("picks")   # preserve None (no valid scan) / last good picks; never fake an empty scan

def _backfill_pos_from_trades(c, cn, cur_price, qty, buy_fee):
    """Recover entry & cost_usd for legacy holdings missing pos_state."""
    rows = c.execute("SELECT side, usd, qty, price FROM trades WHERE coin=? ORDER BY id DESC LIMIT 20", (cn,)).fetchall()
    buys = [r for r in rows if r["side"] == "BUY" and r["qty"] > 0]
    if buys:
        # approximate avg entry from recent buys
        tot_q = sum(r["qty"] for r in buys)
        tot_usd = sum(r["usd"] for r in buys)
        avg_p = sum(r["price"] * r["qty"] for r in buys) / tot_q if tot_q > 0 else cur_price
        cost_usd = qty * (tot_usd / tot_q) if tot_q > 0 else qty * cur_price / (1 - buy_fee)
        return {"entry": avg_p, "peak": max(avg_p, cur_price), "cost_usd": cost_usd}
    return {"entry": cur_price, "peak": cur_price, "cost_usd": qty * cur_price / (1 - buy_fee)}

def paper_rebalance(force_fresh=False):
    """Live paper trade on the latest signals (called after each poll)."""
    with rebalance_lock:
        st = get_settings(); coins = coins_list()
        if st.get("simulation_on") != "1": return
        with lock:
            evals = dict(cache.get("evals") or {})
            base_prices = dict(cache.get("prices") or {})
            picks_raw = cache.get("picks")          # None = no valid scan; [] = valid scan, chose nothing
            picks = list(picks_raw or [])
        no_signal = picks_raw is None and st.get("allocation_mode") == "auto"
        if not evals and st.get("allocation_mode") != "auto":
            return
        buy_fee, sell_fee, slippage, drift_band = fee_rates(st)
        kill_tripped = st.get("kill_tripped") == "1"   # latched until manual reset
        cash_reserve = float(st.get("cash_reserve", 0.10))
        prices = dict(base_prices)
        reasons = {cn: f"score {evals[cn]['score']}" for cn in evals}

        pre_cooldown = set(cooldown_coins())
        c = db()
        try:
            row = c.execute("SELECT * FROM paper WHERE id=1").fetchone()
            cash = row["cash"]; holdings = json.loads(row["holdings"] or "{}")
            pos = {r["coin"]: {"entry": r["entry"] or 0, "peak": r["peak"] or 0,
                               "cost_usd": r["cost_usd"] or 0,
                               "cooldown_until": r["cooldown_until"] or ""}
                   for r in c.execute("SELECT * FROM pos_state")}
            # Unexpired stop cooldowns must survive this poll (see persistence below)
            # and force a zero target weight, even for stale cached picks.
            _now = datetime.now(timezone.utc)
            active_cooldowns = {}
            for _cn, _stt in pos.items():
                _cu = _stt.get("cooldown_until") or ""
                try:
                    if _cu and datetime.fromisoformat(_cu).astimezone(timezone.utc) > _now:
                        active_cooldowns[_cn] = _cu
                except Exception: pass
            for _cn in pre_cooldown:
                active_cooldowns.setdefault(_cn, (pos.get(_cn) or {}).get("cooldown_until", ""))
            held_coins = [cn for cn, q in holdings.items() if q > 1e-9]

            if st.get("allocation_mode") == "auto":
                fresh_prices, _ = mkt.fetch_prices([p["coin"] for p in picks]) if picks else ({}, "")
                prices.update(fresh_prices)
                tw = decide_targets(evals, coins, mode="auto", picks=picks, cooldown=active_cooldowns)
                coins = list(dict.fromkeys([p["coin"] for p in picks] + held_coins))
                missing = [cn for cn in coins if cn not in prices]
                if missing:
                    extra, _ = mkt.fetch_prices(missing); prices.update(extra)
                for p in picks:
                    reasons[p["coin"]] = (f"auto-pick {p['weight']*100:.0f}% · exp7d {p.get('net_expected_7d_pct',0):+.2f}% "
                                          f"net of {(buy_fee+sell_fee+slippage)*100:.2f}% fees · {p.get('timing','')}")
            else:
                if not evals: return
                fc_map = {cn: (evals[cn].get("estimate_7d_pct", 0.0), evals[cn].get("confidence", 0.5))
                          for cn in coins if cn in evals}
                tw = decide_targets(evals, coins, mode="watchlist",
                                    max_per_coin=float(st.get("max_per_coin", 0.6)),
                                    cash_reserve=cash_reserve,
                                    fee_hurdle=buy_fee + sell_fee + 2 * slippage,
                                    forecasts=fc_map, cooldown=active_cooldowns)
                coins = list(dict.fromkeys(coins + held_coins))
                missing = [cn for cn in coins if cn not in prices]
                if missing:
                    extra, _ = mkt.fetch_prices(missing); prices.update(extra)

            for cn in active_cooldowns:   # both modes, incl. cached picks: no rebuy in cooldown
                if cn in tw: tw[cn] = 0.0

            all_coins = list(dict.fromkeys(coins + held_coins))
            total = cash + sum(holdings.get(cn, 0) * prices.get(cn, 0) for cn in all_coins)
            if total <= 0: return
            now_dt = datetime.now(timezone.utc)
            now = now_dt.isoformat()

            # Ensure all open holdings have valid entry/cost_usd tracking
            for cn in held_coins:
                p = prices.get(cn)
                if p and (cn not in pos or pos[cn]["entry"] <= 0):
                    pos[cn] = _backfill_pos_from_trades(c, cn, p, holdings[cn], buy_fee)

            # Recent trade timestamps per coin (anti-whipsaw throttle: 30 min cooldown on micro-rotations)
            recent_trade = {}
            for r in c.execute("SELECT coin, MAX(ts) mts FROM trades GROUP BY coin"):
                try:
                    dt = datetime.fromisoformat(r["mts"]).astimezone(timezone.utc)
                    recent_trade[r["coin"]] = (now_dt - dt).total_seconds()
                except Exception: pass

            # --- risk exits: hard stop / trailing stop / minimal-ROI lock-in ---
            atr_map = {cn: e.get("atr_daily_pct", e.get("atr_pct", 3)) for cn, e in evals.items()}
            if st.get("allocation_mode") == "auto":
                atr_map.update({p["coin"]: p.get("atr_pct", 3) for p in picks})
            stop_cooldowns = set()
            for cn in list(held_coins):
                p = prices.get(cn); stt = pos.get(cn)
                if not p or not stt or stt["entry"] <= 0 or holdings.get(cn, 0) <= 0: continue
                stt["peak"] = max(stt["peak"], p)
                _exit, _why, _stop = stop_exit(stt["entry"], stt["peak"], p, atr_map.get(cn, 3),
                                               round_trip_fee=buy_fee + sell_fee)
                if _exit:
                    tw[cn] = 0.0; stop_cooldowns.add(cn)
                    reasons[cn] = f"STOP {_why} — exiting, 7d cooldown"

            # --- anti-churn rebalance filter ---
            cur_w = {cn: (holdings.get(cn, 0) * prices.get(cn, 0)) / total for cn in all_coins}
            # --- data gate: stale/incomplete/synthetic-only blocks SIGNAL trades.
            # Stops above already ran on observed live prices (no price = no
            # stop fill, as before); stop exits below still force tw=0.
            blocked = {}
            for cn in all_coins:
                _rs = eval_block_reasons(evals.get(cn)) if cn in evals else []
                if not _rs:
                    _pk = next((p for p in picks if p.get("coin") == cn), None)
                    if _pk is not None:
                        _rs = (list(_pk.get("data_reasons") or ["stale/incomplete data"])
                               if _pk.get("data_ok") is False else
                               (["synthetic-only: close-only candles, no genuine OHLCV"]
                                if _pk.get("synthetic") else []))
                if _rs: blocked[cn] = _rs
            for cn, _rs in blocked.items():
                record_event("data_skip", cn,
                             "signal trades skipped: " + "; ".join(_rs), conn=c)
                tw[cn] = cur_w.get(cn, 0.0) if holdings.get(cn, 0) > 1e-9 else 0.0
            for cn in stop_cooldowns:   # a stop exit always wins over the data gate
                tw[cn] = 0.0
            if no_signal:
                # No valid scan: skip signal trades (hold current weights), stops above still apply.
                tw = {cn: cur_w.get(cn, 0.0) for cn in all_coins}
                for cn in stop_cooldowns: tw[cn] = 0.0
            idle_cash = cash > total * (cash_reserve + 0.05)
            planned = []
            for cn in all_coins:
                p = prices.get(cn)
                if not p: continue
                t_w = tw.get(cn, 0.0)
                c_w = cur_w.get(cn, 0.0)
                trade = t_w * total - holdings.get(cn, 0) * p
                is_stop = cn in stop_cooldowns
                is_full_exit = (t_w == 0.0 and holdings.get(cn, 0) * p >= 5.0)
                is_new_entry = (c_w < 0.01 and t_w >= 0.04)
                min_trade_usd = max(15.0, total * 0.03)
                recently_traded = recent_trade.get(cn, 999999) < 1800 and not force_fresh
                if is_stop or is_full_exit:
                    if abs(trade) >= 2.0:
                        planned.append((cn, p, trade))
                elif is_new_entry or (idle_cash and trade > 0):
                    if abs(trade) >= max(10.0, total * 0.02) and not recently_traded:
                        planned.append((cn, p, trade))
                else:
                    if not recently_traded and abs(t_w - c_w) >= drift_band and abs(trade) >= min_trade_usd:
                        planned.append((cn, p, trade))

            if kill_tripped:   # stop NEW BUYS only; sells/stops above still execute
                _kept = []
                for cn, p, t in planned:
                    if t > 0:
                        record_event("kill_switch", cn,
                                     "buy blocked: drawdown kill switch tripped (manual reset required)", conn=c)
                    else:
                        _kept.append((cn, p, t))
                planned = _kept

            def _sell(cn, p, trade):
                nonlocal cash
                old_q = holdings.get(cn, 0)
                if old_q <= 1e-12: return
                sell_usd = min(-trade, old_q * p)
                qty = min(old_q, sell_usd / p)
                exec_px = p * (1 - slippage)   # sell fills below market by slippage
                sell_usd = qty * exec_px
                fee = sell_usd * sell_fee
                net_proceeds = sell_usd - fee
                stt = pos.get(cn, {"entry": p, "peak": p, "cost_usd": old_q * p})
                old_cost = stt.get("cost_usd") or (old_q * stt.get("entry", p))
                cost_sold = old_cost * min(1.0, qty / old_q) if old_q > 0 else sell_usd
                realized = net_proceeds - cost_sold
                holdings[cn] = max(0.0, old_q - qty)
                cash += net_proceeds
                if holdings[cn] <= 1e-9:
                    holdings[cn] = 0.0
                    pos.pop(cn, None)
                else:
                    pos[cn]["cost_usd"] = max(0.0, old_cost - cost_sold)
                c.execute("INSERT INTO trades(ts,coin,side,usd,qty,price,reason,fee,realized_pnl) VALUES(?,?,?,?,?,?,?,?,?)",
                          (now, cn, "SELL", round(sell_usd, 2), round(qty, 8), round(exec_px, 8),
                           reasons.get(cn, "not in current picks"), round(fee, 4), round(realized, 4)))

            def _buy(cn, p, trade):
                nonlocal cash
                gross = min(trade, cash)
                if gross < 1.0: return
                exec_px = p * (1 + slippage)   # buy fills above market by slippage
                fee = gross * buy_fee
                net_invested = gross - fee
                qty = net_invested / exec_px
                old_q = holdings.get(cn, 0)
                stt = pos.get(cn, {})
                old_e = stt.get("entry", 0)
                old_cost = stt.get("cost_usd", old_q * old_e)
                new_entry = ((old_e * old_q) + exec_px * qty) / (old_q + qty) if old_q > 0 and old_e > 0 else exec_px
                pos[cn] = {"entry": new_entry, "peak": max(stt.get("peak", exec_px), exec_px), "cost_usd": old_cost + gross}
                holdings[cn] = old_q + qty
                cash -= gross
                c.execute("INSERT INTO trades(ts,coin,side,usd,qty,price,reason,fee,realized_pnl) VALUES(?,?,?,?,?,?,?,?,?)",
                          (now, cn, "BUY", round(gross, 2), round(qty, 8), round(exec_px, 8),
                           reasons.get(cn, ""), round(fee, 4), None))

            # Execute sells first to free cash
            for cn, p, trade in planned:
                if trade < 0 and holdings.get(cn, 0) > 0:
                    _sell(cn, p, trade)
                    if cn in stop_cooldowns:
                        record_event("stop", cn, reasons.get(cn, "stop exit"), conn=c)
            # Proportionally scale buys if total buy demand exceeds available cash
            buys = [(cn, p, trade) for cn, p, trade in planned if trade > 0]
            tot_buy = sum(t for _, _, t in buys)
            scale = min(1.0, cash / tot_buy) if tot_buy > 0 and cash > 0 else 0.0
            for cn, p, trade in buys:
                _buy(cn, p, trade * scale)

            invested = sum(holdings.get(cn, 0) * prices.get(cn, 0) for cn in all_coins)
            holdings_usd = {cn: round(holdings.get(cn, 0) * prices.get(cn, 0), 2)
                            for cn in all_coins if holdings.get(cn, 0) * prices.get(cn, 0) > 0.01}
            cd_until = (now_dt + timedelta(days=7)).isoformat()
            for cn in set(pos) | set(all_coins) | stop_cooldowns | set(active_cooldowns):
                if holdings.get(cn, 0) > 1e-9 and cn in pos and cn not in active_cooldowns:
                    c.execute("INSERT INTO pos_state(coin,entry,peak,cooldown_until,cost_usd) VALUES(?,?,?,'',?) "
                              "ON CONFLICT(coin) DO UPDATE SET entry=excluded.entry, peak=excluded.peak, "
                              "cooldown_until='', cost_usd=excluded.cost_usd",
                              (cn, pos[cn]["entry"], pos[cn]["peak"], pos[cn].get("cost_usd", 0)))
                elif cn in stop_cooldowns:
                    c.execute("INSERT INTO pos_state(coin,entry,peak,cooldown_until,cost_usd) VALUES(?,?,?,?,0) "
                              "ON CONFLICT(coin) DO UPDATE SET entry=0, peak=0, cooldown_until=excluded.cooldown_until, cost_usd=0",
                              (cn, 0, 0, cd_until))
                elif cn in active_cooldowns and active_cooldowns[cn]:
                    # Not held (or dust) but cooldown unexpired: keep the row as-is.
                    c.execute("INSERT INTO pos_state(coin,entry,peak,cooldown_until,cost_usd) VALUES(?,?,?,?,0) "
                              "ON CONFLICT(coin) DO UPDATE SET cooldown_until=excluded.cooldown_until",
                              (cn, (pos.get(cn) or {}).get("entry", 0), (pos.get(cn) or {}).get("peak", 0),
                               active_cooldowns[cn]))
                elif holdings.get(cn, 0) > 1e-9 and cn in pos:
                    c.execute("INSERT INTO pos_state(coin,entry,peak,cooldown_until,cost_usd) VALUES(?,?,?,'',?) "
                              "ON CONFLICT(coin) DO UPDATE SET entry=excluded.entry, peak=excluded.peak, "
                              "cooldown_until='', cost_usd=excluded.cost_usd",
                              (cn, pos[cn]["entry"], pos[cn]["peak"], pos[cn].get("cost_usd", 0)))
                else:
                    c.execute("DELETE FROM pos_state WHERE coin=?", (cn,))
            # Clean zeroed dust from holdings dict
            holdings = {cn: q for cn, q in holdings.items() if q > 1e-9}
            c.execute("UPDATE paper SET cash=?, holdings=?, updated_at=? WHERE id=1",
                      (cash, json.dumps(holdings), now))
            _update_drawdown(c, cash + invested, st)
            c.execute("INSERT INTO snapshots(ts,value,cash,invested,holdings_usd) VALUES(?,?,?,?,?)",
                      (now, round(cash + invested, 2), round(cash, 2), round(invested, 2), json.dumps(holdings_usd)))
            c.commit()
        finally:
            c.close()

def bot_loop():
    while not stop_flag.is_set():
        try:
            check_no_poll_alert()
            load_market(force=True)     # a successful fetch = successful poll
            with lock:
                cache["last_poll_ok"] = time.time()
                cache["last_poll"] = datetime.now(timezone.utc).isoformat()
                cache["poll_count"] += 1
            if get_settings().get("allocation_mode") == "auto":
                scan_universe(force=False)
            paper_rebalance()
        except Exception as e:
            with lock: cache["last_error"] = str(e)
            record_event("scan_failed", "", f"poll failed: {e}")
        interval, reason = adaptive_interval()
        with lock: cache["mode_reason"] = reason; cache["next_in"] = interval
        for _ in range(interval):
            if stop_flag.is_set(): break
            with lock: cache["next_in"] -= 1
            time.sleep(1)

# ---------- universe data for auto-pick replay ----------
uni_lock = threading.Lock()
uni_cache = {"daily": {}, "volumes": {}, "coins": [], "at": 0}
replay_cache = {"key": None, "series": [], "summary": {}}

def load_universe_daily():
    """Daily candles for the auto-pick HISTORY replay. Uses the fixed,
    pre-defined universe (market.FIXED_HISTORICAL_UNIVERSE), NOT today's
    top-30, to avoid survivorship bias. Point-in-time historical liquidity
    membership is unavailable, so replay summaries carry that caveat.
    (The live scan still uses today's top liquid universe — that is
    point-in-time correct for live/paper decisions.)"""
    now = time.time()
    with uni_lock:
        if uni_cache["daily"] and now - uni_cache["at"] < 3600:
            return uni_cache["daily"], uni_cache["volumes"], uni_cache["coins"]
    coins = list(dict.fromkeys(list(mkt.FIXED_HISTORICAL_UNIVERSE) + coins_list()))
    vols = mkt.volume_map(coins)
    from concurrent.futures import ThreadPoolExecutor
    def fetch(cn):
        try: return cn, mkt.fetch_candles(cn, "1d", 365)[0]
        except Exception: return cn, []
    with ThreadPoolExecutor(max_workers=8) as ex:
        daily = {c: v for c, v in ex.map(fetch, coins) if v}
    if not daily:
        with lock:
            daily = dict(cache.get("candles_daily", {}))
    with uni_lock:
        uni_cache.update(daily=daily, volumes=vols, coins=list(daily), at=now)
        replay_cache["key"] = None
    return daily, vols, list(daily)

def replay_for(contribs):
    """Cached day-by-day replay."""
    st = get_settings(); auto = st.get("allocation_mode") == "auto"
    buy_fee, sell_fee, slippage, drift_band = fee_rates(st)
    key = (tuple((c["amount"], c["date"]) for c in contribs), auto,
           st.get("max_picks"), st.get("cash_reserve"), st.get("watchlist"),
           buy_fee, sell_fee, slippage, drift_band, dd_limit_fraction(st))
    with uni_lock:
        if replay_cache["key"] == key and replay_cache["series"]:
            return replay_cache["series"], replay_cache["summary"]
    if auto:
        daily, vols, ucoins = load_universe_daily()
        series, summ = replay(contribs, daily, ucoins, volumes=vols,
                              max_picks=int(st.get("max_picks", 5)), auto=True,
                              cash_reserve=float(st.get("cash_reserve", 0.10)),
                              buy_fee=buy_fee, sell_fee=sell_fee,
                              slippage=slippage, drift_band=drift_band, dd_limit=dd_limit_fraction(st),
                              universe_note=(mkt.REPLAY_UNIVERSE_NOTE if auto else None))
    else:
        load_market()
        with lock:
            cd = dict(cache["candles_daily"])
        series, summ = replay(contribs, cd, coins_list(),
                              cash_reserve=float(st.get("cash_reserve", 0.10)),
                              buy_fee=buy_fee, sell_fee=sell_fee,
                              slippage=slippage, drift_band=drift_band, dd_limit=dd_limit_fraction(st),
                              universe_note=(mkt.REPLAY_UNIVERSE_NOTE if auto else None))
    with uni_lock:
        replay_cache.update(key=key, series=series, summary=summ)
    return series, summ

# ---------- API payloads ----------
def overview():
    check_no_poll_alert()
    load_market()
    st = get_settings(); coins = coins_list()
    buy_fee, sell_fee, slippage, _ = fee_rates(st)
    c = db()
    try:
        contribs = [dict(r) for r in c.execute("SELECT * FROM contributions ORDER BY date, id")]
        paper = dict(c.execute("SELECT * FROM paper WHERE id=1").fetchone())
        trades = [dict(r) for r in c.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 100")]
        snaps = [dict(r) for r in c.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 300")][::-1]
        pos_rows = {r["coin"]: dict(r) for r in c.execute("SELECT * FROM pos_state")}
        data_skips = [dict(r) for r in c.execute(
            "SELECT * FROM events WHERE kind='data_skip' ORDER BY id DESC LIMIT 20")][::-1]
        alerts = [dict(r) for r in c.execute(
            "SELECT * FROM events WHERE kind IN ('stop','kill_switch','scan_failed','no_poll') ORDER BY id DESC LIMIT 20")][::-1]
        agg = c.execute("""SELECT COUNT(*) cnt,
            COALESCE(SUM(usd), 0) vol,
            COALESCE(SUM(fee), 0) fees,
            COALESCE(SUM(CASE WHEN side='BUY' THEN 1 ELSE 0 END), 0) buys,
            COALESCE(SUM(CASE WHEN side='SELL' THEN 1 ELSE 0 END), 0) sells,
            COALESCE(SUM(CASE WHEN side='SELL' THEN realized_pnl ELSE 0 END), 0) rpnl,
            COALESCE(SUM(CASE WHEN side='SELL' AND realized_pnl > 0 THEN 1 ELSE 0 END), 0) wins,
            COALESCE(SUM(CASE WHEN side='SELL' AND realized_pnl <= 0 THEN 1 ELSE 0 END), 0) losses
            FROM trades""").fetchone()
    finally:
        c.close()
    for s_ in snaps:
        try: s_["holdings_usd"] = json.loads(s_.get("holdings_usd") or "{}")
        except Exception: s_["holdings_usd"] = {}
    if st.get("allocation_mode") == "auto" and cache.get("picks") is None:
        scan_universe(force=False)
    with lock:
        prices = dict(cache["prices"]); prices.update(cache.get("pick_prices", {}))
        evals = dict(cache["evals"])
        picks = list(cache.get("picks") or [])   # None (no valid scan) renders as [] for the dashboard
        regime = cache.get("regime")
        source = cache["source"]
        last_poll = cache["last_poll"]
        last_poll_ok = cache.get("last_poll_ok")
        last_poll_ok_iso = datetime.fromtimestamp(last_poll_ok, tz=timezone.utc).isoformat() if last_poll_ok else None
        poll_count = cache["poll_count"]
        next_in = cache.get("next_in", 0)
        mode_reason = cache.get("mode_reason", "")
        last_error = cache.get("last_error")
        universe_count = cache.get("universe_count", 0)
        picks_at = cache.get("picks_at")

    holdings = json.loads(paper["holdings"] or "{}")
    missing = [cn for cn, q in holdings.items() if q > 1e-9 and cn not in prices]
    if missing:
        extra, _ = mkt.fetch_prices(missing); prices.update(extra)

    invested = sum(holdings.get(cn, 0) * prices.get(cn, 0) for cn in holdings if holdings.get(cn, 0) > 1e-9)
    live_value = paper["cash"] + invested
    cum = sum(x["amount"] for x in contribs)

    atr_map = {cn: e.get("atr_daily_pct", e.get("atr_pct", 3)) for cn, e in evals.items()}
    atr_map.update({p["coin"]: p.get("atr_pct", 3) for p in picks})

    pos_details = []
    unrealized_total = 0.0
    for cn, qty in holdings.items():
        if qty <= 1e-9: continue
        p = prices.get(cn, 0)
        val = qty * p
        if val <= 0.01: continue
        stt = pos_rows.get(cn, {})
        entry = stt.get("entry") or p
        peak = max(stt.get("peak") or p, p)
        cost_usd = stt.get("cost_usd") or (qty * entry / (1 - buy_fee))
        net_exit_val = val * (1 - slippage) * (1 - sell_fee)
        upnl = net_exit_val - cost_usd
        upnl_pct = (upnl / cost_usd * 100) if cost_usd > 0 else 0.0
        unrealized_total += upnl
        _, _, stop_p = stop_exit(entry, peak, p, atr_map.get(cn, 3), round_trip_fee=buy_fee + sell_fee)
        stop_dist = ((p / stop_p - 1) * 100) if stop_p > 0 else 0.0
        pos_details.append({
            "coin": cn, "qty": round(qty, 8), "entry": round(entry, 8), "peak": round(peak, 8),
            "price": p, "value": round(val, 2), "cost_usd": round(cost_usd, 2),
            "weight_pct": round(val / live_value * 100, 1) if live_value > 0 else 0.0,
            "unrealized_pnl": round(upnl, 2), "unrealized_pnl_pct": round(upnl_pct, 2),
            "stop_price": round(stop_p, 8), "stop_dist_pct": round(stop_dist, 1),
        })
    pos_details.sort(key=lambda x: -x["value"])

    cooldowns = []
    now_dt = datetime.now(timezone.utc)
    for cn, r in pos_rows.items():
        cd = r.get("cooldown_until") or ""
        if cd:
            try:
                if datetime.fromisoformat(cd).astimezone(timezone.utc) > now_dt:
                    cooldowns.append({"coin": cn, "until": cd[:10]})
            except Exception: pass

    series, summ = ([], {})
    if contribs:
        series, summ = replay_for(contribs)

    net_pnl = round(live_value - cum, 2)
    net_pnl_pct = round((live_value / cum - 1) * 100, 2) if cum > 0 else 0.0
    net_after_exit = round((paper["cash"] + invested * (1 - slippage) * (1 - sell_fee)) - cum, 2)
    paper_stats = {
        "trade_count": agg["cnt"], "buy_count": agg["buys"], "sell_count": agg["sells"],
        "total_volume": round(agg["vol"], 2), "total_fees": round(agg["fees"], 2),
        "realized_pnl": round(agg["rpnl"], 2),
        "unrealized_pnl": round(unrealized_total, 2),
        "net_pnl": net_pnl, "net_pnl_pct": net_pnl_pct,
        "net_after_exit_fees": net_after_exit,
        "win_count": agg["wins"], "loss_count": agg["losses"],
        "win_rate_pct": round(agg["wins"] / (agg["wins"] + agg["losses"]) * 100, 1) if (agg["wins"] + agg["losses"]) > 0 else None,
    }

    return {"settings": st, "coins": coins, "prices": prices, "evals": evals,
            "source": source, "last_poll": last_poll,
            "poll_count": poll_count, "next_in": next_in,
            "mode_reason": mode_reason, "last_error": last_error,
            "contributions": contribs, "cum_contributed": round(cum, 2),
            "paper": {"cash": round(paper["cash"], 2), "invested": round(invested, 2),
                      "holdings": holdings, "value": round(live_value, 2),
                      "holdings_usd": {cn: round(q * prices.get(cn, 0), 2)
                                       for cn, q in holdings.items() if q * prices.get(cn, 0) > 0.01}},
            "pos_details": pos_details, "cooldowns": cooldowns, "paper_stats": paper_stats,
            "data_skips": data_skips, "kill_switch": kill_switch_state(st),
            "alerts": alerts, "last_poll_ok": last_poll_ok_iso,
            "replay_series": series, "replay_summary": summ, "trades": trades,
            "snapshots": snaps, "live_enabled": False,
            "picks": picks, "regime": regime, "universe_count": universe_count,
            "picks_at": picks_at}

def normalized_prices(days=30):
    load_market(); out = {}
    with lock:
        cd = dict(cache["candles_daily"])
    for cn, candles in cd.items():
        seg = candles[-days:]
        if seg:
            out[cn] = [{"t": x["t"], "v": round(x["c"] / seg[0]["c"] * 100, 2)} for x in seg]
    return out

# ---------- HTTP ----------
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def _peer_ip(self):
        try: return self.client_address[0]
        except Exception: return ""

    def _ingress_rejected(self):
        """Ingress mode: only the HA ingress proxy (172.30.32.2) may connect at
        all (all methods). The proxy IP is only reachable inside the HA network
        and the add-on publishes no host port, so this plus the Origin allowlist
        below replaces the loopback-binding protection used locally."""
        if not INGRESS_MODE: return False
        if self._peer_ip() != INGRESS_PEER:
            self.send_json({"error": "ingress peer only"}, 403); return True
        return False

    def _cross_origin_rejected(self):
        """Write endpoints are protected two ways. Locally: loopback binding
        plus Origin must match Host exactly. Ingress mode: peer must be the
        ingress proxy (see _ingress_rejected) and Origin must be the proxied
        Host or on the POT_BOT_ALLOWED_ORIGINS allowlist (the HA URL origin).
        Browsers always send Origin on POST/DELETE; missing Origin = non-browser
        client, allowed. Cross-site requests are always rejected."""
        if self.headers.get("Sec-Fetch-Site", "") == "cross-site":
            self.send_json({"error": "cross-origin request rejected"}, 403); return True
        origin = self.headers.get("Origin")
        if origin is None: return False
        o = urlparse(origin)
        host = self.headers.get("Host", "")
        if INGRESS_MODE and self._peer_ip() == INGRESS_PEER:
            allowed = set(ALLOWED_ORIGINS)
            if host: allowed.add(host.lower())
            if o.scheme not in ("http", "https") or not o.netloc or o.netloc.lower() not in allowed:
                self.send_json({"error": "cross-origin request rejected"}, 403); return True
            return False
        if o.scheme not in ("http", "https") or not o.netloc or not host or o.netloc.lower() != host.lower():
            self.send_json({"error": "cross-origin request rejected"}, 403); return True
        return False
    def body_json(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}") if n else {}
    def do_GET(self):
        if self._ingress_rejected(): return
        p = urlparse(self.path); q = parse_qs(p.query)
        try:
            if p.path == "/api/sensors": return self.send_json(sensor_payload())
            if p.path == "/api/overview": return self.send_json(overview())
            if p.path == "/api/prices-norm":
                return self.send_json(normalized_prices(int(q.get("days", ["30"])[0])))
            if p.path.startswith("/api/"): return self.send_json({"error": "not found"}, 404)
            name = "index.html" if p.path in ("/", "") else p.path.lstrip("/")
            fpath = os.path.normpath(os.path.join(STATIC, name))
            if not fpath.startswith(STATIC) or not os.path.isfile(fpath):
                return self.send_json({"error": "not found"}, 404)
            ext = os.path.splitext(fpath)[1]
            types = {".html": "text/html", ".css": "text/css", ".js": "application/javascript"}
            with open(fpath, "rb") as f:
                data = f.read()
            self.send_response(200); self.send_header("Content-Type", types.get(ext, "text/plain"))
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)
    def do_POST(self):
        if self._ingress_rejected(): return
        if self._cross_origin_rejected(): return
        p = urlparse(self.path)
        try:
            b = self.body_json()
            if p.path == "/api/contributions":
                amt = float(b.get("amount", 0)); date = b.get("date") or datetime.now().strftime("%Y-%m-%d")
                if amt <= 0: return self.send_json({"error": "amount must be > 0"}, 400)
                c = db()
                try:
                    c.execute("INSERT INTO contributions(amount,date,created_at) VALUES(?,?,?)",
                              (amt, date, datetime.now(timezone.utc).isoformat()))
                    c.execute("INSERT INTO cash_flows(ts,amount) VALUES(?,?)",
                              (datetime.now(timezone.utc).isoformat(), amt))
                    c.execute("UPDATE paper SET cash=cash+? WHERE id=1", (amt,))
                    c.commit()
                finally:
                    c.close()
                with uni_lock: replay_cache["key"] = None
                rebalance_soon(force_scan=True)
                return self.send_json({"ok": True})
            if p.path == "/api/settings":
                for k in ("simulation_on", "poll_seconds", "watchlist", "max_per_coin",
                          "cash_reserve", "allocation_mode", "max_picks", "universe_size",
                          "buy_fee_pct", "sell_fee_pct", "slippage_pct", "drift_band_pct", "news_enabled",
                          "dd_limit_pct"):
                    if k in b: set_setting(k, b[k])
                with lock: cache["fetched_at"] = None; cache["picks"] = None; cache["picks_at"] = None
                with uni_lock: replay_cache["key"] = None
                rebalance_soon(force_scan=True)
                return self.send_json({"ok": True, "settings": get_settings()})
            if p.path == "/api/kill-switch/reset":
                reset_kill_switch()
                return self.send_json({"ok": True, "kill_switch": kill_switch_state()})
            if p.path == "/api/scan-now":
                load_market(force=True)
                if get_settings().get("allocation_mode") == "auto":
                    scan_universe(force=True)
                paper_rebalance(force_fresh=True)
                return self.send_json({"ok": True})
            if p.path == "/api/demo":
                c = db()
                try:
                    c.execute("DELETE FROM contributions"); c.execute("DELETE FROM trades")
                    c.execute("DELETE FROM snapshots"); c.execute("DELETE FROM pos_state")
                    d90 = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
                    c.execute("INSERT INTO contributions(amount,date,created_at) VALUES(1000,?,?)",
                              (d90, datetime.now(timezone.utc).isoformat()))
                    clear_dd_state(c)
                    c.execute("UPDATE paper SET cash=1000, holdings='{}' WHERE id=1")
                    c.commit()
                finally:
                    c.close()
                with uni_lock: replay_cache["key"] = None
                rebalance_soon(force_scan=True)
                return self.send_json({"ok": True})
            if p.path == "/api/whatif":
                load_market()
                amt = float(b.get("amount", 0)); date = b.get("date")
                if amt <= 0 or not date: return self.send_json({"error": "amount and date required"}, 400)
                st = get_settings()
                buy_fee, sell_fee, slippage, drift_band = fee_rates(st)
                if st.get("allocation_mode") == "auto":
                    daily, vols, ucoins = load_universe_daily()
                    series, summ = replay([{"amount": amt, "date": date}], daily, ucoins,
                                          volumes=vols, max_picks=int(st.get("max_picks", 5)),
                                          auto=True, cash_reserve=float(st.get("cash_reserve", 0.10)),
                                          buy_fee=buy_fee, sell_fee=sell_fee, dd_limit=dd_limit_fraction(st),
                                          slippage=slippage, drift_band=drift_band,
                                           universe_note=mkt.REPLAY_UNIVERSE_NOTE)
                else:
                    with lock: cd = dict(cache["candles_daily"])
                    series, summ = replay([{"amount": amt, "date": date}], cd, coins_list(),
                                          cash_reserve=float(st.get("cash_reserve", 0.10)),
                                          buy_fee=buy_fee, sell_fee=sell_fee,
                                          slippage=slippage, drift_band=drift_band, dd_limit=dd_limit_fraction(st),
                                           universe_note=None)
                return self.send_json({"series": series, "summary": summ})
            if p.path == "/api/reset-paper":
                c = db()
                try:
                    c.execute("DELETE FROM trades"); c.execute("DELETE FROM snapshots")
                    c.execute("DELETE FROM pos_state")
                    total = c.execute("SELECT COALESCE(SUM(amount),0) s FROM contributions").fetchone()["s"]
                    clear_dd_state(c)
                    c.execute("UPDATE paper SET cash=?, holdings='{}' WHERE id=1", (total,))
                    c.commit()
                finally:
                    c.close()
                rebalance_soon(force_scan=True)
                return self.send_json({"ok": True})
            return self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)
    def do_DELETE(self):
        if self._ingress_rejected(): return
        if self._cross_origin_rejected(): return
        p = urlparse(self.path)
        if p.path.startswith("/api/contributions/"):
            cid = int(p.path.rsplit("/", 1)[-1])
            c = db()
            try:
                row = c.execute("SELECT amount FROM contributions WHERE id=?", (cid,)).fetchone()
                if row:
                    c.execute("DELETE FROM contributions WHERE id=?", (cid,))
                    c.execute("INSERT INTO cash_flows(ts,amount) VALUES(?,?)",
                              (datetime.now(timezone.utc).isoformat(), -float(row["amount"])))
                    c.execute("UPDATE paper SET cash=MAX(0, cash-?) WHERE id=1", (row["amount"],))
                c.commit()
            finally:
                c.close()
            with uni_lock: replay_cache["key"] = None
            return self.send_json({"ok": True})
        return self.send_json({"error": "not found"}, 404)

if __name__ == "__main__":
    init_db()
    threading.Thread(target=bot_loop, daemon=True).start()
    if os.environ.get("HA_PUSH_SENSORS") == "1":
        threading.Thread(target=ha_sensor_loop, daemon=True).start()
    print(f"Crypto Pot Bot -> http://{BIND_HOST}:{PORT}  (simulation first, live trading not wired yet)")
    ThreadingHTTPServer((BIND_HOST, PORT), H).serve_forever()
