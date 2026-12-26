"""Strategy ensemble + paper-trading replay.

Reimplemented from scratch, combining the well-tested patterns popularised by
open-source bots (Freqtrade, Jesse, Hummingbot, OctoBot):
  DCA floor allocation, EMA trend, Wilder RSI extremes, MACD momentum,
  Bollinger mean-reversion/squeeze, ROC momentum, SMA trend filter,
  smoothed ADX chop filter, volume confirmation, ATR volatility-adjusted
  sizing, drift-band rebalancing with switching-cost hysteresis, and
  explicit buy/sell fees + slippage modelled.
"""
import json, math, os
from datetime import datetime, timedelta, timezone

FEE = 0.001  # default 0.1% per side (Binance spot)

# Tunable strategy parameters. optimize.py walk-forward-searches these and
# writes the winner to best_params.json, which is overlaid on the defaults.
DEFAULT_PARAMS = {
    "w_ema": 0.25, "w_rsi": 0.20, "w_macd": 0.18, "w_bb": 0.15,
    "w_roc": 0.10, "w_sma50": 0.07, "w_donchian": 0.12, "w_ichi": 0.08,
    "w_roc30": 0.07, "w_flow": 0.05, "w_obv": 0.05, "w_div": 0.08,
    "buy_threshold": 0.35, "sell_threshold": -0.35,
    "chop_adx": 15.0, "dca_floor": 0.35,
    "dd_limit": 0.30,          # account drawdown circuit-breaker (0 = off)
    "vol_target": 0.0,         # portfolio daily-vol target; 0 = off
    "funding_weight": 0.0,     # contrarian positioning tilt in select_picks; 0 = disabled until historical positioning data exists to test it in replay (was 0.15, live-only)
}

def load_params():
    p = dict(DEFAULT_PARAMS)
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "best_params.json")
        with open(path) as f:
            saved = json.load(f)
        p.update({k: saved[k] for k in DEFAULT_PARAMS if k in saved})
    except Exception:
        pass
    return p

def _params(params=None):
    if params is None:
        return load_params()
    return {**DEFAULT_PARAMS, **params}

def ema(vals, n):
    if not vals: return None
    k = 2 / (n + 1); e = vals[0]
    for v in vals[1:]: e = v * k + e * (1 - k)
    return e

def sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else (sum(vals) / len(vals) if vals else None)

def rsi(closes, n=14):
    """Wilder's smoothed RSI (0..100)."""
    if len(closes) <= n: return 50.0
    start = max(1, len(closes) - max(n * 4, 60))
    deltas = [closes[i] - closes[i - 1] for i in range(start, len(closes))]
    if len(deltas) < n: return 50.0
    avg_g = sum(d for d in deltas[:n] if d > 0) / n
    avg_l = sum(-d for d in deltas[:n] if d < 0) / n
    for d in deltas[n:]:
        g = d if d > 0 else 0.0
        l = -d if d < 0 else 0.0
        avg_g = (avg_g * (n - 1) + g) / n
        avg_l = (avg_l * (n - 1) + l) / n
    if avg_l <= 1e-12: return 100.0 if avg_g > 0 else 50.0
    rs = avg_g / avg_l
    return 100.0 - 100.0 / (1.0 + rs)

def rsi_series(closes, n=14):
    """Wilder RSI at every bar (for divergence detection). Short input -> 50s."""
    if len(closes) <= n: return [50.0] * len(closes)
    out = [50.0] * n
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    avg_g = sum(d for d in deltas[:n] if d > 0) / n
    avg_l = sum(-d for d in deltas[:n] if d < 0) / n
    def _r(g, l):
        if l <= 1e-12: return 100.0 if g > 0 else 50.0
        return 100.0 - 100.0 / (1.0 + g / l)
    out.append(_r(avg_g, avg_l))
    for d in deltas[n:]:
        avg_g = (avg_g * (n - 1) + (d if d > 0 else 0.0)) / n
        avg_l = (avg_l * (n - 1) + (-d if d < 0 else 0.0)) / n
        out.append(_r(avg_g, avg_l))
    return out

def divergence(closes):
    """RSI divergence over last 30 bars: price makes lower low while RSI makes
    higher low (+1 bullish) or higher high while RSI makes lower high (-1)."""
    if len(closes) < 45: return 0
    rs = rsi_series(closes)
    seg_c, seg_r = closes[-30:], rs[-30:]
    lo_i = min(range(len(seg_c)), key=lambda i: seg_c[i])
    hi_i = max(range(len(seg_c)), key=lambda i: seg_c[i])
    mid = len(seg_c) // 2
    if lo_i < mid:  # earlier trough in first half: compare against later trough zone
        later_lo = min(range(mid, len(seg_c)), key=lambda i: seg_c[i])
        if seg_c[later_lo] < seg_c[lo_i] and seg_r[later_lo] > seg_r[lo_i] + 3:
            return 1
    if hi_i < mid:
        later_hi = max(range(mid, len(seg_c)), key=lambda i: seg_c[i])
        if seg_c[later_hi] > seg_c[hi_i] and seg_r[later_hi] < seg_r[hi_i] - 3:
            return -1
    return 0

def obv_slope(candles, n=10):
    """On-balance-volume drift over n bars, normalized -1..1 by total volume."""
    if len(candles) < n + 1: return 0.0
    flow = 0.0; tot = 0.0
    for i in range(len(candles) - n, len(candles)):
        v = candles[i].get("v", 0) or 0
        tot += v
        flow += v if candles[i]["c"] >= candles[i - 1]["c"] else -v
    return flow / tot if tot > 0 else 0.0

def taker_flow(candles, n=10):
    """Aggressor buy/sell imbalance from Binance taker-buy volume: -1..1.
    Returns 0 when taker data is absent (CoinGecko fallback)."""
    seg = candles[-n:]
    buy = sum(c.get("tbv", 0) or 0 for c in seg)
    vol = sum(c.get("v", 0) or 0 for c in seg)
    if vol <= 0 or buy <= 0: return 0.0
    return max(-1.0, min(1.0, 2 * buy / vol - 1))

def macd_hist(closes, fast=12, slow=26, sig=9):
    if len(closes) < slow + sig: return 0.0
    line = []
    ef, es = closes[0], closes[0]
    kf, ks = 2 / (fast + 1), 2 / (slow + 1)
    for v in closes:
        ef = v * kf + ef * (1 - kf); es = v * ks + es * (1 - ks); line.append(ef - es)
    sig_e = line[0]; k = 2 / (sig + 1)
    for v in line[1:]: sig_e = v * k + sig_e * (1 - k)
    return line[-1] - sig_e

def bollinger(closes, n=20, mult=2.0):
    if len(closes) < n: return None
    w = closes[-n:]; mid = sum(w) / n
    sd = math.sqrt(sum((x - mid) ** 2 for x in w) / n)
    return mid, mid + mult * sd, mid - mult * sd, (4 * mult * sd / mid if mid else 0)  # bandwidth

def candle_quality(candles):
    """Data-provenance summary. Synthetic CoinGecko candles carry o=h=l=c, v=0
    and synthetic=True; they are close-only data, not genuine OHLCV."""
    if not candles: return {"synthetic_frac": 0.0, "has_volume": False, "has_hl": False,
                            "sources": [], "synthetic": False}
    synth = sum(1 for c in candles if c.get("synthetic"))
    has_hl = any((c.get("h", 0) or 0) != (c.get("l", 0) or 0) for c in candles)
    has_vol = any((c.get("v", 0) or 0) > 0 for c in candles)
    return {"synthetic_frac": round(synth / len(candles), 3),
            "has_volume": has_vol, "has_hl": has_hl,
            "sources": sorted({c.get("src", "unknown") for c in candles}),
            "synthetic": synth > len(candles) / 2}

STALE_BARS = 2  # newest closed candle may be at most this many bar-intervals old

def assess_candles(candles, bar_hours=24, as_of_ms=None, min_bars=30):
    """Gate for signal trades. Returns {ok, reasons, synthetic, last_t, age_bars}.
    Blocked (ok=False) when: incomplete (<min_bars, empty last close, or a gap
    of >STALE_BARS bar intervals in the last 10 bars), synthetic-only
    (close-only CoinGecko candles: no genuine OHLCV), or stale (newest bar
    older than STALE_BARS intervals relative to as_of_ms). Reasons are
    recorded by callers (live: events table; replay: summary data_skips).
    Stops are NOT gated here: they use an observed live price / next-open
    queue (see replay docstring) and are decided by the caller."""
    bar_ms = int(bar_hours * 3600 * 1000)
    if not candles:
        return {"ok": False, "reasons": ["incomplete: no candles"], "synthetic": False,
                "last_t": None, "age_bars": None}
    reasons = []
    q = candle_quality(candles)
    synthetic = bool(q.get("synthetic") or q.get("synthetic_frac", 0) > 0.5)
    if synthetic:
        reasons.append("synthetic-only: close-only candles, no genuine OHLCV")
    if len(candles) < min_bars or not candles[-1].get("c"):
        reasons.append(f"incomplete: {len(candles)} bars (<{min_bars} needed)")
    for a, b in zip(candles[-11:-1], candles[-10:]):
        if b.get("t") is not None and a.get("t") is not None and b["t"] - a["t"] > STALE_BARS * bar_ms:
            reasons.append(f"incomplete: {(b['t']-a['t'])//bar_ms}-bar gap in recent candles")
            break
    last_t = candles[-1].get("t")
    age_bars = None
    if as_of_ms is not None and last_t is not None:
        age_bars = (as_of_ms - last_t) / bar_ms
        if age_bars > STALE_BARS:
            reasons.append(f"stale: newest candle {age_bars:.1f} bars old (limit {STALE_BARS})")
    return {"ok": not reasons, "reasons": reasons, "synthetic": synthetic,
            "last_t": last_t, "age_bars": round(age_bars, 2) if age_bars is not None else None}

def atr_pct(candles, n=14):
    if len(candles) < n + 1: return 0.02
    if candle_quality(candles).get("synthetic") or not candle_quality(candles)["has_hl"]:
        # Adapted close-to-close proxy: synthetic candles have no high/low range.
        moves = [abs(candles[i]["c"] - candles[i - 1]["c"]) for i in range(len(candles) - n, len(candles))]
        return (sum(moves) / n) / candles[-1]["c"] if candles[-1]["c"] else 0.02
    trs = []
    for i in range(len(candles) - n, len(candles)):
        c = candles[i]; p = candles[i - 1]["c"]
        trs.append(max(c["h"] - c["l"], abs(c["h"] - p), abs(c["l"] - p)))
    return (sum(trs) / n) / candles[-1]["c"] if candles[-1]["c"] else 0.02

def adx(candles, n=14):
    """Trend-strength (0..100). <15 = chop: trend signals are discounted.
    True Wilder-smoothed ADX (smoothed DX series, not single-bar DX)."""
    if len(candles) < 2 * n + 2: return 20.0
    tr, pdm, mdm = [], [], []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
        up = h - candles[i - 1]["h"]; dn = candles[i - 1]["l"] - l
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
    def wilder_series(vals):
        out = [sum(vals[:n]) / n]
        for v in vals[n:]:
            out.append((out[-1] * (n - 1) + v) / n)
        return out
    s_tr, s_p, s_m = wilder_series(tr), wilder_series(pdm), wilder_series(mdm)
    dxs = []
    for t, p, m in zip(s_tr, s_p, s_m):
        if t <= 0:
            dxs.append(0.0)
        else:
            di_p, di_m = 100 * p / t, 100 * m / t
            dxs.append(100 * abs(di_p - di_m) / (di_p + di_m) if (di_p + di_m) > 0 else 0.0)
    if not dxs: return 20.0
    if len(dxs) < n: return sum(dxs) / len(dxs)
    val = sum(dxs[:n]) / n
    for dx in dxs[n:]:
        val = (val * (n - 1) + dx) / n
    return val

def donchian(candles, n=20):
    """(breakout_up, breakdown_down) vs prior n-candle high/low (Turtle/Freqtrade classic)."""
    if len(candles) < n + 1: return False, False
    window = candles[-n - 1:-1]; price = candles[-1]["c"]
    return price > max(c["h"] for c in window), price < min(c["l"] for c in window)

def ichimoku(candles):
    """Lightweight Ichimoku read: +1 above cloud & tenkan>kijun, -1 below, else 0.
    (Current-window cloud approximation; Freqtrade strategies use the same blocks.)"""
    if len(candles) < 52: return 0
    last = candles[-1]
    def mid(k): return (max(c["h"] for c in candles[-k:]) + min(c["l"] for c in candles[-k:])) / 2
    tenkan, kijun = mid(9), mid(26)
    span_a = (tenkan + kijun) / 2
    span_b = mid(52)
    cloud_top, cloud_bot = max(span_a, span_b), min(span_a, span_b)
    if last["c"] > cloud_top and tenkan > kijun: return 1
    if last["c"] < cloud_bot and tenkan < kijun: return -1
    return 0

def closed_candles(candles, bar_hours=24, now_ms=None):
    """Return closed candles only (drops the currently-open bar so indicators
    do not jitter mid-candle and trigger false rebalance churn)."""
    if not candles or len(candles) < 2:
        return candles
    now_ms = now_ms if now_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000)
    bar_ms = bar_hours * 3600 * 1000
    if now_ms - candles[-1]["t"] < bar_ms:
        return candles[:-1]
    return candles

def active_stop(entry, peak, atr_pct_val):
    """Resting stop price from entry/prior peak (no current-price input, so it
    can be evaluated against a candle's low intraday). Includes ROI lock."""
    if entry <= 0: return 0.0
    hard_d = max(0.12, min(0.25, 4 * atr_pct_val / 100))
    stop = entry * (1 - hard_d)
    if peak >= entry * 1.15:
        trail_d = max(0.08, min(0.22, 2.8 * atr_pct_val / 100))
        stop = max(stop, peak * (1 - trail_d))
        if peak >= entry * 1.40:
            stop = max(stop, peak * (1 - trail_d * 0.75))
    return stop

def stop_exit(entry, peak, price, atr_pct_val, round_trip_fee=0.002):
    """Freqtrade-style risk exits. Returns (should_exit, reason, active_stop_price).
    Hard stop: clamp(4*ATR%, 12%, 25%) below entry.
    Trailing: once +15% in profit, trail clamp(2.8*ATR%, 8%, 22%) below the peak.
    Minimal-ROI lock: +40% seen then 0.75x trail distance given back exits too."""
    if entry <= 0 or price <= 0: return False, "", 0.0
    hard_d = max(0.12, min(0.25, 4 * atr_pct_val / 100))
    hard_stop = entry * (1 - hard_d)
    if price <= hard_stop:
        return True, f"hard stop {price/entry-1:+.1%} (stop {hard_stop:.4g})", hard_stop
    if peak >= entry * 1.15:
        trail_d = max(0.08, min(0.22, 2.8 * atr_pct_val / 100))
        trail_stop = peak * (1 - trail_d)
        roi_lock = peak >= entry * 1.40 and price <= peak * (1 - trail_d * 0.75)
        if price <= trail_stop:
            return True, f"trailing stop {price/peak-1:+.1%} from peak (was {peak/entry-1:+.1%})", trail_stop
        if roi_lock:
            return True, f"minimal-ROI lock-in at {price/entry-1:+.1%}", trail_stop
        return False, "", max(hard_stop, trail_stop)
    return False, "", hard_stop

def tw_step(unit, prev_value, value, flow):
    """One time-weighted (unitized) equity step excluding external flows
    (contributions/withdrawals): unit *= (value - flow) / prev_value."""
    if prev_value and prev_value > 0:
        return unit * max(0.0, (value - flow) / prev_value)
    return unit

def market_regime(evals):
    """Portfolio-level throttle (Jesse/Freqtrade 'protections' idea): breadth =
    share of scanned coins with positive scores. Risk-off markets get reduced
    investment budget; severe risk-off exits to cash; strong breadth gets full budget."""
    vals = [e.get("score", 0) for e in evals.values()]
    if not vals: return {"scale": 1.0, "breadth": 0.5, "label": "unknown"}
    breadth = sum(1 for v in vals if v > 0) / len(vals)
    avg = sum(vals) / len(vals)
    if breadth < 0.35 or avg < -0.15:
        return {"scale": 0.0, "breadth": round(breadth, 2),
                "label": "severe risk-off — exit to cash, buy back when breadth recovers"}
    if breadth < 0.5 or avg < 0:
        return {"scale": 0.75, "breadth": round(breadth, 2), "label": "mixed — reduced budget"}
    return {"scale": 1.0, "breadth": round(breadth, 2), "label": "risk-on — full budget"}

def performance_metrics(series):
    """Time-weighted metrics from a replay series. Contribution days are
    adjusted out (return = (value - new_cash_in) / prev_value - 1) so deposits
    don't masquerade as gains. Annualized on 365d (crypto trades daily)."""
    rets, prev_v, prev_cash = [], None, 0.0
    for row in series:
        v, ci = row.get("value", 0.0), row.get("cash_in", 0.0)
        if prev_v and prev_v > 0:
            rets.append((v - (ci - prev_cash)) / prev_v - 1)
        prev_v, prev_cash = v, ci
    if len(rets) < 2:
        return {"sharpe": 0.0, "sortino": 0.0, "calmar": 0.0, "ann_return_pct": None,
                "ann_vol_pct": 0.0, "max_dd_pct": 0.0, "win_rate_pct": 0.0, "n_days": len(rets),
                "total_return_pct": round((rets[0] * 100), 2) if rets else 0.0,
                "assumptions": "daily time-weighted returns, rf=0, 365d scaling; annualised return suppressed for <365d periods"}
    mean = sum(rets) / len(rets)
    var = sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)
    sd = math.sqrt(var)
    down = [min(0.0, x) for x in rets]
    dsd = math.sqrt(sum(x * x for x in down) / len(down)) or 1e-12
    eq, peak, max_dd = 1.0, 1.0, 0.0
    for x in rets:
        eq *= (1 + x); peak = max(peak, eq); max_dd = max(max_dd, (peak - eq) / peak)
    years = len(rets) / 365.0
    ann_ret = (eq ** (1 / years) - 1) if years > 0 and eq > 0 else 0.0
    # Annualised return is meaningless (and explosive) on short samples: suppress <365d.
    ann_ret_out = round(ann_ret * 100, 2) if len(rets) >= 365 and eq > 0 else None
    return {"sharpe": round(mean / sd * math.sqrt(365), 3) if sd > 0 else 0.0,
            "sortino": round(mean / dsd * math.sqrt(365), 3),
            "calmar": round(ann_ret_out / 100 / max_dd, 3) if (ann_ret_out is not None and max_dd > 0) else 0.0,
            "total_return_pct": round((eq - 1) * 100, 2),
            "assumptions": "daily time-weighted returns, rf=0, 365d scaling; annualised return suppressed for <365d periods",
            "ann_return_pct": ann_ret_out,
            "ann_vol_pct": round(sd * math.sqrt(365) * 100, 2),
            "max_dd_pct": round(max_dd * 100, 2),
            "win_rate_pct": round(100 * sum(1 for x in rets if x > 0) / len(rets), 1),
            "n_days": len(rets)}

def evaluate(candles, unit="d", params=None):
    """Score one coin: -1 (strong sell) .. +1 (strong buy), with reasons.
    Weights/thresholds come from DEFAULT_PARAMS overlaid with `params`
    (or best_params.json when params is None) so optimize.py can search them."""
    P = _params(params)
    closes = [c["c"] for c in candles]
    if len(closes) < 30 or not closes[-1]:
        return {"score": 0.0, "action": "HOLD", "reasons": ["not enough history"], "rsi": 50}
    price = closes[-1]
    ef, es = ema(closes, 9), ema(closes, 21)
    r = rsi(closes)
    hist = macd_hist(closes)
    bb = bollinger(closes)
    roc = (price / closes[-11] - 1) if len(closes) > 10 else 0
    roc30 = (price / closes[-31] - 1) if len(closes) > 30 else 0
    s50 = sma(closes, 50)
    quality = candle_quality(candles)
    synthetic = quality["synthetic"] or quality["synthetic_frac"] > 0.5
    disabled = []
    if synthetic:
        # No genuine high/low/volume: ADX, Donchian, Ichimoku, OBV and volume
        # confirmation cannot be computed honestly from o=h=l=c, v=0 candles.
        disabled = ["adx", "donchian", "ichimoku", "obv", "volume", "taker_flow(use_paper_only)"]
        ad = 20.0  # neutral placeholder, not used for chop discount below
    else:
        ad = adx(candles)
    trend_w = 1.0 if synthetic else (0.5 if ad < P["chop_adx"] else 1.0)   # chop filter
    score, reasons = 0.0, []
    spread = (ef - es) / es if es else 0
    if spread > 0.002: score += P["w_ema"] * trend_w; reasons.append(f"EMA9>EMA21 (+{spread*100:.1f}%)")
    elif spread < -0.002: score -= P["w_ema"] * trend_w; reasons.append("EMA9<EMA21 downtrend")
    if r < 30: score += P["w_rsi"]; reasons.append(f"RSI {r:.0f} oversold")
    elif r < 45: score += 0.4 * P["w_rsi"]; reasons.append(f"RSI {r:.0f} cheap zone")
    elif r > 70: score -= P["w_rsi"]; reasons.append(f"RSI {r:.0f} overbought")
    elif r > 58 and spread < 0: score -= 0.4 * P["w_rsi"]; reasons.append(f"RSI {r:.0f} weakening")
    if hist > 0: score += P["w_macd"] * trend_w; reasons.append("MACD bullish")
    else: score -= P["w_macd"] * trend_w; reasons.append("MACD bearish")
    if ad < P["chop_adx"]: reasons.append(f"ADX {ad:.0f} — chop, trend signals halved")
    up20, dn20 = (False, False) if synthetic else donchian(candles)
    if up20: score += P["w_donchian"]; reasons.append(f"Donchian 20{unit} breakout")
    elif dn20: score -= P["w_donchian"]; reasons.append(f"Donchian 20{unit} breakdown")
    ichi = 0 if synthetic else ichimoku(candles)
    if ichi > 0: score += P["w_ichi"]; reasons.append("above Ichimoku cloud")
    elif ichi < 0: score -= P["w_ichi"]; reasons.append("below Ichimoku cloud")
    div = divergence(closes)
    if div > 0: score += P["w_div"]; reasons.append("bullish RSI divergence")
    elif div < 0: score -= P["w_div"]; reasons.append("bearish RSI divergence")
    if roc30 > 0.15: score += P["w_roc30"]; reasons.append(f"30{unit} trend +{roc30*100:.0f}%")
    elif roc30 < -0.15: score -= P["w_roc30"]; reasons.append(f"30{unit} downtrend {roc30*100:.0f}%")
    if bb:
        mid, up, lo, bw = bb
        if price < lo: score += P["w_bb"]; reasons.append("below Bollinger lower band (mean-reversion buy)")
        elif price > up: score -= P["w_bb"]; reasons.append("above Bollinger upper band (trim)")
        elif bw < 0.04 and price > mid: score += 0.67 * P["w_bb"]; reasons.append("Bollinger squeeze breakout")
    if roc > 0.03: score += P["w_roc"]; reasons.append(f"10{unit} momentum +{roc*100:.1f}%")
    elif roc < -0.03: score -= P["w_roc"]; reasons.append(f"10{unit} momentum {roc*100:.1f}%")
    if s50:
        if price > s50: score += P["w_sma50"]; reasons.append("above SMA50")
        else: score -= P["w_sma50"]; reasons.append("below SMA50")
    # Order-flow / volume-drift confirmations (newer paid-bot staple)
    tf = taker_flow(candles)
    if abs(tf) > 0.15:
        score += P["w_flow"] * (1 if tf > 0 else -1)
        reasons.append(f"taker flow {'buying' if tf > 0 else 'selling'} ({tf:+.2f})")
    ob = 0.0 if synthetic else obv_slope(candles)
    if abs(ob) > 0.2:
        score += P["w_obv"] * (1 if ob > 0 else -1)
        reasons.append(f"OBV drifting {'up' if ob > 0 else 'down'} ({ob:+.2f})")
    # Volume confirmation (when volume data is present)
    vols = [c.get("v", 0) for c in candles[-21:-1]]
    avg_v = sum(vols) / len(vols) if vols else 0
    cur_v = candles[-1].get("v", 0)
    if avg_v > 0 and cur_v > 0:
        v_ratio = cur_v / avg_v
        if v_ratio >= 1.5 and score > 0.10:
            score += 0.05; reasons.append(f"volume {v_ratio:.1f}x avg confirms")
        elif v_ratio >= 1.5 and score < -0.10:
            score -= 0.05; reasons.append(f"heavy sell volume ({v_ratio:.1f}x)")
    score = max(-1.0, min(1.0, score))
    action = "BUY" if score >= P["buy_threshold"] else ("TRIM / SELL" if score <= P["sell_threshold"] else "HOLD")
    _assess = assess_candles(candles)
    return {"score": round(score, 3), "action": action, "reasons": reasons,
            "data_ok": _assess["ok"], "data_reasons": _assess["reasons"],
            "data_quality": quality, "synthetic": synthetic, "indicators_disabled": disabled,
            "rsi": round(r, 1), "ema9": ef, "ema21": es, "roc10": roc,
            "atr_pct": round(atr_pct(candles) * 100, 2), "adx": round(ad, 1),
            "donchian_up": up20, "ichimoku": ichi, "roc30": roc30,
            "divergence": div, "taker_flow": round(tf, 3), "obv_slope": round(ob, 3),
            "change24h": (closes[-1] / closes[-2] - 1) * 100 if len(closes) > 1 else 0}

def target_weights(evals, coins, max_per_coin=0.60, cash_reserve=0.10, dca_floor=0.35,
                   fee_hurdle=0.003, forecasts=None):
    """Volatility-adjusted, score-proportional weights (used in watchlist mode).

    Strong signals: invest (1 - cash_reserve) across BUY coins whose expected
    gain clears fee_hurdle (when forecasts are supplied).
    No strong signal: DCA floor — still put `dca_floor` of the pot into the
    least-bad coins (score > -0.35), so money gradually gets invested instead
    of sitting idle. Only when every coin is a strong sell do we hold cash.
    """
    def vol_adj(e): return 1.0 / (1.0 + max(e.get("atr_pct", 2), 0.5))
    def clears_fee(c):
        if not forecasts or c not in forecasts:
            return True
        est, conf = forecasts[c]
        net = (est / 100.0) * (0.5 + 0.5 * conf) - fee_hurdle
        return net > 0
    buys = {c: evals[c] for c in coins if evals.get(c, {}).get("score", 0) > 0.10 and clears_fee(c)}
    if buys:
        raw = {c: e["score"] * vol_adj(e) for c, e in buys.items()}
        budget = 1 - cash_reserve
    else:
        elig = {c: evals[c] for c in coins
                if evals.get(c, {}).get("score", -1) > -0.35}
        if not elig: return {c: 0.0 for c in coins}
        raw = {c: (e["score"] + 0.35) * vol_adj(e) for c, e in elig.items()}
        budget = min(dca_floor, 1 - cash_reserve)
    budget = max(0.0, min(budget, 1 - cash_reserve, 1.0))
    total = sum(raw.values()) or 1
    w = {c: budget * raw.get(c, 0) / total for c in coins}
    cap = min(max_per_coin, 1 - cash_reserve) if cash_reserve < 1 else max_per_coin
    for c in coins: w[c] = min(w[c], cap)
    # Final hard guards against rounding / cap interaction:
    s = sum(w.values())
    if s > budget and s > 0:
        w = {c: v * budget / s for c, v in w.items()}
    return w

def forecast(closes, ev, news_score=0.0):
    """7-day price-change estimate (%): trend persistence + mean-reversion
    bounce + news drift, damped by volatility. Returns (estimate_pct, confidence 0..1).
    This is a probabilistic tilt, not a prediction — sized accordingly."""
    if len(closes) < 30: return 0.0, 0.0
    price = closes[-1]; r = ev.get("rsi", 50)
    roc10 = ev.get("roc10", 0)
    trend = max(-0.15, min(0.15, roc10 * 0.7)) * 100          # % over next ~7d
    rev = 0.0
    if r < 30: rev += (30 - r) / 30 * 6
    elif r > 70: rev -= (r - 70) / 30 * 6
    bb = bollinger(closes)
    if bb:
        mid, up, lo, _bw = bb
        if price < lo: rev += 4
        elif price > up: rev -= 4
    news_drift = news_score * 3.0                              # ±3% max from news
    damp = 1.0 / (1.0 + max(ev.get("atr_pct", 2), 0.5) / 10)   # wild coins: trust it less
    est = (0.55 * trend + 0.45 * rev + news_drift) * damp
    agree = (1 if (trend > 0) == (rev >= 0) else 0) + (1 if abs(news_score) < 0.15 or (news_score > 0) == (est > 0) else 0)
    conf = round(min(0.9, 0.3 + 0.25 * agree + min(abs(est) / 20, 0.3)), 2)
    return round(max(-25.0, min(25.0, est)), 2), conf

def _corr(a, b, n=60):
    """Pearson correlation of daily returns over the last n aligned closes."""
    m = min(len(a), len(b), n + 1)
    if m < 10: return 0.0
    ra = [a[-m + i] / a[-m + i - 1] - 1 for i in range(1, m)]
    rb = [b[-m + i] / b[-m + i - 1] - 1 for i in range(1, m)]
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    da = math.sqrt(sum((x - ma) ** 2 for x in ra)); db = math.sqrt(sum((y - mb) ** 2 for y in rb))
    return num / (da * db) if da and db else 0.0

def select_picks(data, max_coins=5, max_per_coin=0.35, cash_reserve=0.10, exclude=(),
                 buy_fee=FEE, sell_fee=FEE, slippage=0.001, current_weights=None, params=None,
                 allow_high_concentration=False, strong_cap=0.50, risk_off_floor=0.0):
    P = _params(params)
    """Choose where money goes: rank the scanned universe by risk-adjusted score
    (signal x volatility adjustment x liquidity), correlation-filter, then
    allocate in 5% chunks net of buy/sell fees + slippage.

    When `current_weights` is provided, already-held allocations avoid paying
    unnecessary switching friction unless a candidate beats them by more than
    the round-trip cost, preventing whipsaw churn between near-equal coins.

    risk_off_floor (default 0 = current behaviour, live unchanged): when the
    regime is severe risk-off (scale 0), invest at this fraction of budget
    instead of exiting to cash. Replay-only A/B knob via replay()."""
    regime = market_regime({c: data[c]["eval"] for c in data})
    _eff_scale = regime["scale"]
    if _eff_scale == 0 and risk_off_floor:
        _eff_scale = max(0.0, min(1.0, float(risk_off_floor)))
    if not data: return []
    current_weights = current_weights or {}
    # Exclude stablecoin-like coins (30d range < 3%): they can't gain, only waste a slot.
    data = {c: v for c, v in data.items()
            if len(v.get("closes", [])) < 30 or (max(v["closes"][-30:]) / min(v["closes"][-30:]) - 1) >= 0.03}
    if not data: return []
    vols = [math.log10(max(v.get("volume", 1), 1)) for v in data.values()]
    vlo, vhi = min(vols), max(vols)
    fc = {}
    for c in data:
        ns = (data[c].get("news") or {}).get("score", 0.0)
        est, conf = forecast(data[c]["closes"], data[c]["eval"], ns)
        fc[c] = {"estimate_7d_pct": est, "confidence": conf, "news_score": ns}
    # BTC-relative residual momentum: coin's 30d return minus BTC's, so a coin
    # isn't credited merely for riding the whole market up.
    def _roc30(c):
        cl = data.get(c, {}).get("closes", [])
        return (cl[-1] / cl[-31] - 1) if len(cl) > 30 and cl[-31] else 0.0
    btc_roc30 = _roc30("BTC") if "BTC" in data else 0.0
    def residual(c):
        if c == "BTC" or "BTC" not in data: return 0.0
        return max(-1.0, min(1.0, (_roc30(c) - btc_roc30) / 0.30))
    def positioning_tilt(c):
        """Contrarian futures tilt: crowded longs (high funding / lopsided L/S)
        get faded, crowded shorts get a bounce bonus. Neutral without data."""
        pos = data[c].get("positioning") or {}
        tilt = 0.0
        f = pos.get("funding_rate")  # per-8h, e.g. 0.001 = 0.1%
        if f is not None:
            tilt -= max(-1.0, min(1.0, f / 0.001)) * 0.6
        ls = pos.get("ls_ratio")
        if ls:
            tilt -= max(-1.0, min(1.0, (ls - 1.0) / 1.5)) * 0.4
        return max(-1.0, min(1.0, tilt)) * P["funding_weight"]
    def composite(c):
        sc = data[c]["eval"].get("score", 0)
        ns = fc[c]["news_score"]; est_n = max(-1.0, min(1.0, fc[c]["estimate_7d_pct"] / 12))
        return (0.42 * sc + 0.24 * ns + 0.16 * est_n
                + 0.18 * residual(c) + positioning_tilt(c))
    def rank(c):
        e = data[c]["eval"]
        vol_adj = 1.0 / (1.0 + max(e.get("atr_pct", 2), 0.5) / 100 * 10)
        liq = 0.85 + 0.30 * ((math.log10(max(data[c].get("volume", 1), 1)) - vlo) / (vhi - vlo) if vhi > vlo else 0.5)
        return composite(c) * vol_adj * liq
    ranked = sorted(data, key=rank, reverse=True)
    picks, dca_only = [], False
    pool = max(max_coins, 8)  # optimizer chooses final weights from this pool
    for c in ranked:
        if len(picks) >= pool: break
        if c in exclude: continue   # Freqtrade-style protection: stopped-out coins cool down
        e = data[c]["eval"]
        if e.get("score", 0) <= 0.10 and composite(c) <= 0.15: continue
        if any(abs(_corr(data[c]["closes"], data[p]["closes"])) >= 0.85 for p in picks): continue
        picks.append(c)

    # --- fee-aware expected-gain optimizer (chunky 5% steps) ---
    # Round-trip hurdle = buy_fee + sell_fee + slippage buffer.
    # For already-held positions within their current weight, we don't pay
    # buy_fee again to keep them, giving a natural switching-cost hysteresis.
    # Round-trip cost counted once per side: buy fee + sell fee + buy slippage
    # + sell slippage. Execution separately charges slippage in the fill price;
    # the hurdle is the decision threshold for those same (single-counted) costs.
    FEE_HURDLE = buy_fee + sell_fee + 2 * slippage
    SWITCH_COST = buy_fee + sell_fee + 2 * slippage
    def gross_mu(c):
        return fc[c]["estimate_7d_pct"] / 100 * (0.5 + 0.5 * fc[c]["confidence"])
    def net_mu(c):
        return gross_mu(c) - FEE_HURDLE
    def marginal_mu(c, cur_w):
        # If keeping existing weight (up to current_weights[c]), avoid new buy+sell churn cost
        if cur_w + 0.025 <= current_weights.get(c, 0.0) and data[c]["eval"].get("score", 0) > -0.15:
            return gross_mu(c) - sell_fee - slippage
        return net_mu(c)
    hard_cap = min(max_per_coin, 1 - cash_reserve) if cash_reserve < 1 else max_per_coin
    def cap_for(c):
        strong = composite(c) >= 0.40 and fc[c]["estimate_7d_pct"] >= 2 and fc[c]["confidence"] >= 0.55
        if strong and allow_high_concentration:
            return min(strong_cap, 1 - cash_reserve) if cash_reserve < 1 else strong_cap
        return hard_cap

    weights = {c: 0.0 for c in picks}
    investable = [c for c in picks if net_mu(c) > 0 or (current_weights.get(c, 0) > 0.04 and gross_mu(c) > sell_fee)]
    if len(investable) < 2:  # nothing clears the fee hurdle with conviction
        dca_only = True
        picks = []
        for c in ranked:
            if len(picks) >= min(3, max_coins): break
            if c in exclude: continue
            if data[c]["eval"].get("score", -9) <= -0.35: continue
            if any(abs(_corr(data[c]["closes"], data[p]["closes"])) >= 0.85 for p in picks): continue
            picks.append(c)
        raw = {c: (composite(c) + 0.35) / (1.0 + max(data[c]["eval"].get("atr_pct", 2), 0.5) / 100 * 10)
               for c in picks}
        tot = sum(raw.values()) or 1
        dca_budget = max(0.0, min(P["dca_floor"], 1 - cash_reserve) * _eff_scale)
        weights = {c: min(dca_budget * raw.get(c, 0) / tot, hard_cap) for c in picks}
        s = sum(weights.values())
        if s > dca_budget and s > 0:
            weights = {c: v * dca_budget / s for c, v in weights.items()}
    else:
        rets = {}
        for c in investable:
            cl = data[c]["closes"][-61:]
            rets[c] = [cl[i] / cl[i - 1] - 1 for i in range(1, len(cl))]
        def cov(a, b):
            ra, rb = rets[a], rets[b]; n = min(len(ra), len(rb))
            if n < 10: return 0.0
            ma = sum(ra[:n]) / n; mb = sum(rb[:n]) / n
            return sum((ra[i] - ma) * (rb[i] - mb) for i in range(n)) / n
        budget, chunk, gamma = max(0.0, min(1 - cash_reserve, 1.0) * _eff_scale), 0.05, 2.5
        if P["vol_target"] > 0 and investable:  # vol targeting: shrink budget when pool is wild
            avg_atr = sum(data[c]["eval"].get("atr_pct", 3) for c in investable) / len(investable)
            budget *= max(0.3, min(1.0, P["vol_target"] * 100 / avg_atr)) if avg_atr > 0 else 1.0
        allocated = 0.0
        while allocated + chunk <= budget + 1e-9:
            best, best_gain = None, 0.0
            for c in investable:
                if weights[c] + chunk > cap_for(c) + 1e-9: continue
                dvar = 7 * (2 * chunk * sum(weights[j] * cov(c, j) for j in investable)
                            + chunk * chunk * cov(c, c))
                mu = marginal_mu(c, weights[c])
                gain = chunk * mu - (gamma / 2) * dvar
                if gain > best_gain: best, best_gain = c, gain
            if best is None: break
            weights[best] += chunk; allocated += chunk
        # Trim to top max_coins by allocated weight if optimizer spread wider
        picks = [c for c in sorted(picks, key=lambda x: -weights.get(x, 0)) if weights.get(c, 0) > 0][:max_coins]
        if not picks: return []
        # Re-normalize only if we dropped tiny tail picks? Better: leave unallocated as cash reserve
    if not picks: return []
    out = []
    for c in picks:
        e = data[c]["eval"]
        w = weights.get(c, 0.0)
        _bb = bollinger(data[c]["closes"])
        if e.get("rsi", 50) < 42 or (_bb and data[c]["closes"][-1] < _bb[2]):
            timing, tfac = "Dip — full size now", 1.0
        elif e.get("rsi", 50) > 68 or e.get("change24h", 0) >= 6:
            # NOTE: staged/half-size entry on extended coins was A/B-tested and
            # reverted — it cost ~10pts over 90d (momentum usually continues).
            timing, tfac = "Extended — normal size, stop protects", 1.0
        else:
            timing, tfac = "Normal — buy now", 1.0
        w_out = min(cap_for(c), math.floor(w * 10000) / 10000.0)
        out.append({"coin": c, "weight": round(w_out, 4), "score": e.get("score", 0),
                    "action": e.get("action", "HOLD"), "rank_score": round(rank(c), 3),
                    "rsi": e.get("rsi"), "atr_pct": e.get("atr_pct"),
                    "change24h": round(e.get("change24h", 0), 2),
                    "volume": round(data[c].get("volume", 0)),
                    "dca_fallback": dca_only, "reasons": e.get("reasons", []),
                    "data_ok": e.get("data_ok", True), "data_reasons": e.get("data_reasons", []),
                    "news_score": fc[c]["news_score"],
                    "news_count": (data[c].get("news") or {}).get("count", 0),
                    "headlines": (data[c].get("news") or {}).get("headlines", []),
                    "estimate_7d_pct": fc[c]["estimate_7d_pct"],
                    "net_expected_7d_pct": round(net_mu(c) * 100, 2),
                    "fee_hurdle_pct": round(FEE_HURDLE * 100, 2),
                    "cap": cap_for(c), "timing": timing, "timing_factor": tfac,
                    "stop_pct": round(max(12.0, min(25.0, 4 * (e.get("atr_pct") or 3))), 1),
                    "adx": e.get("adx"), "regime": regime["label"], "regime_scale": regime["scale"],
                    "confidence": fc[c]["confidence"],
                    "price_change_7d": round((data[c]["closes"][-1] / data[c]["closes"][-8] - 1) * 100, 2) if len(data[c]["closes"]) > 7 else 0})
    return sorted(out, key=lambda x: -x["weight"])

def repick_gap_days(regime_scale=1.0, risk_on=7, risk_off=14):
    """Replay-only auto re-pick cadence in days: risk-on / risk-off gap.
    Defaults restored to the original 7/14 days; replay() accepts
    repick_gaps=(risk_on, risk_off) to override (e.g. (1, 2) for the old
    live-aligned cadence). Live scanning cadence (app.scan_universe,
    6h/24h on the same daily closes) is NOT affected by this."""
    scale = 1.0 if regime_scale is None else regime_scale
    return risk_on if scale >= 1 else risk_off

def decide_targets(evals, coins, mode="watchlist", *, forecasts=None, picks=None, data=None,
                   max_coins=5, max_per_coin=0.60, cash_reserve=0.10, fee_hurdle=0.003,
                   buy_fee=FEE, sell_fee=FEE, slippage=0.001, current_weights=None, cooldown=(),
                   risk_off_floor=0.0):
    """Shared live/replay decision: evals/forecasts/data are caller-supplied
    (live may use hourly+news; replay daily, no news), but weight logic and
    stop-cooldown exclusion are identical. Returns {coin: target_weight}.
    risk_off_floor is passed to select_picks (replay-only A/B; default 0)."""
    cooldown = set(cooldown or ())
    if mode == "auto":
        if picks is not None:
            tw = {p["coin"]: p["weight"] for p in picks}
        elif data is not None:
            tw = {p["coin"]: p["weight"] for p in select_picks(
                data, max_coins=max_coins, max_per_coin=min(0.35, max_per_coin),
                cash_reserve=cash_reserve, exclude=cooldown,
                buy_fee=buy_fee, sell_fee=sell_fee, slippage=slippage,
                current_weights=current_weights, risk_off_floor=risk_off_floor)}
        else:
            tw = {}
    else:
        tw = target_weights(evals, coins, max_per_coin=max_per_coin,
                            cash_reserve=cash_reserve, fee_hurdle=fee_hurdle,
                            forecasts=forecasts)
    for cn in cooldown: tw[cn] = 0.0
    return tw

def replay(contributions, daily_by_coin, coins, volumes=None, max_picks=5,
           auto=False, cash_reserve=0.10, buy_fee=FEE, sell_fee=FEE,
           slippage=0.001, drift_band=0.08, end_date=None, universe_note=None,
           dd_limit=None, repick_gaps=(7, 14), risk_off_floor=0.0, repick_offset_days=0):
    # risk_off_floor default 0.0: exit to cash in severe risk-off (scale 0),
    # matching live select_picks/decide_targets and avoiding forced bear drawdowns.
    """Day-by-day simulation with realistic execution timing.

    Timing contract (no look-ahead):
      * Signals/target weights are computed from candles closed up to and
        including day D.
      * Resulting trades execute at the NEXT available candle's OPEN.
        If that coin has no candle/open on the next day, the trade is skipped
        (counted in summary["skipped_trades"]), never filled at D's close.
      * Portfolio values in the series are marked at each day's CLOSE
        (market prices, not execution prices).
      * Contributions are assumed available at the start of their date:
        benchmarks buy at that day's open (queued to the next available open
        if needed); the strategy can only trade new money via a signal
        generated that day, i.e. at the following open.
      * News sentiment is DISABLED throughout replay (no timestamped
        historical news is available); live/paper trading uses current news.
        This is stated in summary["assumptions"]["news_in_replay"]=False.
      * Stops: resting stops from yesterday's entry/peak/ATR are tested
        against today's genuine OHLC. A gap through the stop fills at the
        open; an intraday cross fills at the stop price. Both then get sell
        slippage (price x (1-slippage)) and the sell fee. Synthetic
        (close-only) candles have no high/low: a close at/below the stop
        queues a sell at the next open instead. Daily bars cannot resolve
        intra-candle ordering beyond this conservative model.
    """
    volumes = volumes or {}
    if dd_limit is None: dd_limit = load_params().get("dd_limit", 0.30)
    try:
        repick_on, repick_off = int(repick_gaps[0]), int(repick_gaps[1])
    except Exception:
        raise ValueError(f"repick_gaps must be (risk_on_days, risk_off_days), got {repick_gaps!r}")
    if repick_on < 1 or repick_off < 1:
        raise ValueError(f"repick_gaps must be >= 1 day, got {repick_gaps!r}")
    if not (0.0 <= float(risk_off_floor) <= 1.0):
        raise ValueError(f"risk_off_floor must be in [0, 1], got {risk_off_floor!r}")
    risk_off_floor = float(risk_off_floor)
    repick_offset_days = int(repick_offset_days)
    if repick_offset_days < 0:
        raise ValueError(f"repick_offset_days must be >= 0, got {repick_offset_days!r}")
    coins = [c for c in coins if daily_by_coin.get(c)]
    if not daily_by_coin or not coins: return [], {}
    by_date = {}
    for cn in coins:
        for i, c in enumerate(daily_by_coin[cn]):
            d = datetime.fromtimestamp(c["t"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            by_date.setdefault(d, {})[cn] = i
    contrib_by_date = {}
    for c in contributions:
        contrib_by_date[c["date"]] = contrib_by_date.get(c["date"], 0) + float(c["amount"])
    start = min(contrib_by_date) if contrib_by_date else None
    if not start: return [], {}
    days = [d for d in sorted(by_date) if d >= start and (end_date is None or d <= end_date)]
    if days and start < days[0]:
        moved = sum(v for k, v in contrib_by_date.items() if k < days[0])
        if moved:
            for k in [k for k in contrib_by_date if k < days[0]]: del contrib_by_date[k]
            contrib_by_date[days[0]] = contrib_by_date.get(days[0], 0) + moved
    if not days: return [], {}
    # Weekly-DCA benchmark schedule: each contribution is split into 52 equal
    # weekly tranches (same total, same buy fee + slippage as other buys),
    # first tranche on the contribution date, then every 7 days.
    dca_schedule = {}
    for _d, _amt in contrib_by_date.items():
        _base = datetime.strptime(_d, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        for _k in range(52):
            _td = (_base + timedelta(days=7 * _k)).strftime("%Y-%m-%d")
            dca_schedule[_td] = dca_schedule.get(_td, 0.0) + _amt / 52

    cash, holdings = 0.0, {c: 0.0 for c in coins}
    cost_basis = {c: 0.0 for c in coins}   # gross cash spent on current holdings
    basket = {c: 0.0 for c in coins}
    btc_units = 0.0
    dca_units, dca_invested, pending_dca = 0.0, 0.0, []
    cum_cash = 0.0
    total_fees = 0.0
    total_slippage = 0.0
    turnover = 0.0
    trade_count = buy_count = sell_count = skipped_trades = 0
    realized_pnls = []
    peak_val = max_dd = 0.0
    series, last_weights = [], {c: 0.0 for c in coins}
    last_prices = {}
    auto_tw, last_pick_i = None, -99
    repick_gap = repick_gap_days(1.0, repick_on, repick_off)
    entry, peak, cooldown = {}, {}, {}
    last_atr = {}
    pending_tw = None
    pending_reason = "rotation"   # exit-reason tag for the queued signal sells (reporting only)
    exit_pnl = {"stop": 0.0, "rotation": 0.0, "risk-off": 0.0}
    exit_counts = {"stop": 0, "rotation": 0, "risk-off": 0}
    last_regime_scale = None
    riskoff_start, riskoff_records = None, []   # severe risk-off (scale 0) -> reinvested (>5% invested) lag
    pending_bench = []    # contribution amounts awaiting an open for benchmarks
    pending_btc = []
    pending_stop = set()  # synthetic-candle stops queued for next open
    data_skips = []       # signal trades skipped on stale/incomplete/synthetic data (with why)
    # Drawdown kill switch: time-weighted equity (contributions/withdrawals
    # excluded), latched for the rest of the replay once DD >= dd_limit
    # (0 = off). While latched: no weight increases (new buys blocked),
    # sells/stops still run. No manual reset exists in replay.
    dd_unit, dd_peak, dd_prev_value = 1.0, 1.0, None
    dd_current = 0.0
    kill_tripped, kill_date = False, None

    def do_sell(c, qty, market_px, reason="rotation"):
        nonlocal cash, total_fees, total_slippage, turnover, trade_count, sell_count
        if qty <= 0 or not market_px or market_px <= 0: return
        qty = min(qty, holdings[c])
        exec_px = market_px * (1 - slippage)
        gross = qty * exec_px
        fee = gross * sell_fee
        cost_sold = cost_basis[c] * (qty / holdings[c]) if holdings[c] > 0 else 0.0
        realized = (gross - fee) - cost_sold
        realized_pnls.append(realized)
        if reason in exit_pnl:
            exit_pnl[reason] += realized; exit_counts[reason] += 1
        total_slippage += qty * market_px * slippage
        cash += gross - fee; total_fees += fee; turnover += gross
        holdings[c] -= qty; cost_basis[c] -= cost_sold
        trade_count += 1; sell_count += 1
        if holdings[c] <= 1e-12:
            holdings[c] = 0.0; cost_basis[c] = 0.0
            entry.pop(c, None); peak.pop(c, None)

    def do_buy(c, gross_cash, market_px):
        nonlocal cash, total_fees, total_slippage, turnover, trade_count, buy_count
        exec_px = market_px * (1 + slippage)
        fee = gross_cash * buy_fee
        qty = (gross_cash - fee) / exec_px
        if qty <= 0: return
        total_slippage += qty * market_px * slippage
        old_q = holdings[c]
        entry[c] = ((entry.get(c, exec_px) * old_q) + exec_px * qty) / (old_q + qty) if old_q > 0 else exec_px
        peak[c] = max(peak.get(c, exec_px), exec_px)
        holdings[c] += qty; cost_basis[c] += gross_cash
        cash -= gross_cash; total_fees += fee; turnover += gross_cash
        trade_count += 1; buy_count += 1

    for day_i, d in enumerate(days):
        idxs = by_date[d]
        todays = {c: daily_by_coin[c][idxs[c]] for c in coins if c in idxs}
        opens = {c: k["o"] for c, k in todays.items() if k.get("o") and k["o"] > 0}
        closes_px = {c: k["c"] for c, k in todays.items() if k.get("c") and k["c"] > 0}

        flow_today = 0.0
        if d in contrib_by_date:
            amt = contrib_by_date[d]; cash += amt; cum_cash += amt; flow_today = amt
            pending_bench.append(amt); pending_btc.append(amt)

        # Benchmarks: same contribution dates; buy at that day's open (next
        # available open if the benchmark coin has no candle that day).
        if pending_bench and opens:
            traded = [c for c in coins if c in opens]
            for amt in pending_bench:
                for c in traded:
                    share = amt / len(traded)
                    # Same buy costs as strategy buys: buy fee + slippage in fill price.
                    basket[c] += (share - share * buy_fee) / (opens[c] * (1 + slippage))
            pending_bench = []
        if pending_btc and opens.get("BTC"):
            for amt in pending_btc:
                # Hold-BTC benchmark: full contribution bought at that day's open.
                btc_units += (amt - amt * buy_fee) / (opens["BTC"] * (1 + slippage))
            pending_btc = []
        # Weekly-DCA benchmark: tranches due today (queued to next BTC open if missing).
        if d in dca_schedule:
            pending_dca.append(dca_schedule[d])
        if pending_dca and opens.get("BTC"):
            for amt in pending_dca:
                dca_units += (amt - amt * buy_fee) / (opens["BTC"] * (1 + slippage))
                dca_invested += amt
            pending_dca = []

        # Synthetic-candle stops queued yesterday fill at today's open.
        for c in list(pending_stop):
            if holdings[c] > 0 and c in entry:
                if c in opens:
                    do_sell(c, holdings[c], opens[c], reason="stop")
                    cooldown[c] = day_i + 7; pending_stop.discard(c)
                    if auto_tw is not None: auto_tw[c] = 0.0
                else:
                    skipped_trades += 1

        # Pending signal orders fill at today's open (never at signal close).
        if pending_tw is not None:
            total_exec = cash + sum(holdings[c] * opens.get(c, last_prices.get(c, 0.0)) for c in coins)
            if total_exec > 0:
                for c in coins:
                    if pending_tw.get(c, 0.0) == 0 and holdings[c] <= 0: continue
                    if c not in opens:
                        skipped_trades += 1; continue
                    desired = pending_tw.get(c, 0.0) * total_exec
                    excess = holdings[c] * opens[c] - desired
                    if excess > 0.01:
                        do_sell(c, excess / opens[c], opens[c], reason=pending_reason)
                for c in coins:
                    if c not in opens:
                        continue
                    desired = pending_tw.get(c, 0.0) * total_exec
                    deficit = desired - holdings[c] * opens[c]
                    if deficit > 0.01 and cash > 1.0:
                        do_buy(c, min(deficit, cash), opens[c])
            pending_tw = None; pending_reason = "rotation"

        # Resting stops vs today's candle (prior peak/ATR only).
        for c in coins:
            k = todays.get(c)
            if not k or holdings[c] <= 0 or c not in entry: continue
            stop_px = active_stop(entry[c], peak.get(c, entry[c]), last_atr.get(c, 3))
            has_range = (k.get("h") or 0) != (k.get("l") or 0)
            if not has_range or k.get("synthetic"):
                if k.get("c") and k["c"] <= stop_px:
                    pending_stop.add(c)
                continue
            o, h, l = k.get("o") or 0, k.get("h") or 0, k.get("l") or 0
            fill = None
            if o and o <= stop_px: fill = o          # gap through stop: realistic open fill
            elif l and l <= stop_px: fill = stop_px  # intraday cross: fill at stop
            if fill:
                do_sell(c, holdings[c], fill, reason="stop")
                cooldown[c] = day_i + 7
                if auto_tw is not None: auto_tw[c] = 0.0
            else:
                peak[c] = max(peak.get(c, entry[c]), h)

        # Mark-to-market at today's close with market (not exec) prices.
        last_prices.update(closes_px)
        invested = sum(holdings[c] * last_prices.get(c, 0) for c in coins)
        value = cash + invested
        peak_val = max(peak_val, value)
        if peak_val > 0: max_dd = max(max_dd, (peak_val - value) / peak_val * 100)
        dd_unit = tw_step(dd_unit, dd_prev_value, value, flow_today)
        dd_prev_value = value
        dd_peak = max(dd_peak, dd_unit)
        dd_current = (dd_peak - dd_unit) / dd_peak if dd_peak > 0 else 0.0
        if dd_limit and dd_limit > 0 and not kill_tripped and dd_current >= dd_limit:
            kill_tripped, kill_date = True, d
        basket_val = sum(basket[c] * last_prices.get(c, 0) for c in coins)
        btc_val = btc_units * last_prices.get("BTC", 0) if "BTC" in last_prices else basket_val
        # Weekly-DCA value: BTC bought so far + cash not yet tranched in / queued.
        dca_val = dca_units * last_prices.get("BTC", 0) + max(0.0, cum_cash - dca_invested) \
            if "BTC" in last_prices else cum_cash
        series.append({"date": d, "value": round(value, 2), "cash_in": round(cum_cash, 2),
                       "basket_hold": round(basket_val, 2), "btc_hold": round(btc_val, 2),
                       "hold_btc": round(btc_val, 2),
                       "weekly_dca_btc": round(dca_val, 2), "dca_btc": round(dca_val, 2),
                       "cash": round(cash, 2), "invested": round(invested, 2),
                       "kill_tripped": kill_tripped, "dd_pct": round(dd_current * 100, 2),
                       "holdings_usd": {c: round(holdings[c] * last_prices.get(c, 0), 2)
                                        for c in coins if holdings[c] * last_prices.get(c, 0) > 0.01}})
        if riskoff_start is not None and value > 0 and invested / value > 0.05:
            _lag = (datetime.strptime(d, "%Y-%m-%d") - datetime.strptime(riskoff_start, "%Y-%m-%d")).days
            riskoff_records.append({"risk_off_date": riskoff_start, "reinvested_date": d, "lag_days": _lag})
            riskoff_start = None

        # Signals from completed candles up to today -> orders for next open.
        # Stale/incomplete/synthetic-only data blocks SIGNAL trades for that
        # coin (recorded in data_skips); held coins keep current weight.
        # Stops above are unaffected: genuine-OHLC stops already ran, and
        # synthetic stops queue to the next open.
        evals = {}
        blocked = {}
        for c in coins:
            if c in idxs:
                hist = daily_by_coin[c][:idxs[c] + 1]
                if len(hist) >= 60: hist = hist[-300:]
                evals[c] = evaluate(hist, unit="d")
                last_atr[c] = evals[c].get("atr_pct", 3)
                _as_of = daily_by_coin[c][idxs[c]]["t"] + 24 * 3600 * 1000
                _a = assess_candles(hist, bar_hours=24, as_of_ms=_as_of)
                evals[c]["data_ok"] = _a["ok"]; evals[c]["data_reasons"] = _a["reasons"]
                if not _a["ok"]:
                    blocked[c] = _a["reasons"]
                    data_skips.append({"date": d, "coin": c, "reasons": _a["reasons"]})
        if evals and value > 0:
            cur_w = {c: (holdings[c] * last_prices.get(c, 0) / value if value else 0) for c in coins}
            if auto and len(coins) > 3:
                if day_i >= repick_offset_days and (auto_tw is None or day_i - last_pick_i >= repick_gap or d in contrib_by_date):
                    data = {}
                    for c in coins:
                        if c in idxs and idxs[c] >= 60 and c not in blocked:
                            candle = daily_by_coin[c][idxs[c]]
                            hist_c = [x["c"] for x in daily_by_coin[c][:idxs[c] + 1][-120:]]
                            # Historical volume only (no current-volume fallback).
                            hist_vol = (candle.get("v", 0) or 0) * (closes_px.get(c, 0) or 0)
                            # NOTE: no "news" key -> news_score 0 in replay.
                            data[c] = {"eval": evals[c], "closes": hist_c, "volume": hist_vol}
                    if data:
                        _cd = [c for c, exp in cooldown.items() if day_i < exp]
                        picked_tw = decide_targets(evals, coins, mode="auto", data=data,
                                                   max_coins=max_picks, max_per_coin=0.35,
                                                   cash_reserve=cash_reserve, cooldown=_cd,
                                                   buy_fee=buy_fee, sell_fee=sell_fee,
                                                   slippage=slippage, current_weights=cur_w,
                                                   risk_off_floor=risk_off_floor)
                        auto_tw = {c: 0.0 for c in coins}
                        auto_tw.update(picked_tw)
                        last_pick_i = day_i
                        last_regime_scale = market_regime({c: data[c]["eval"] for c in data})["scale"]
                        if last_regime_scale == 0 and riskoff_start is None:
                            riskoff_start = d
                        repick_gap = repick_gap_days(last_regime_scale, repick_on, repick_off)
                tw = auto_tw or last_weights
            else:
                if day_i >= repick_offset_days and (auto_tw is None or day_i - last_pick_i >= repick_gap or d in contrib_by_date):
                    fc_map = {c: forecast([x["c"] for x in daily_by_coin[c][:idxs[c] + 1][-120:]], evals[c])
                              for c in coins if c in idxs and idxs[c] >= 30 and c not in blocked}
                    if len(evals) == len(coins):
                        auto_tw = decide_targets({c: evals.get(c, {"score": 0}) for c in coins}, coins,
                                                 mode="watchlist", cash_reserve=cash_reserve,
                                                 fee_hurdle=buy_fee + sell_fee + 2 * slippage,
                                                 forecasts=fc_map,
                                                 cooldown=[c for c, exp in cooldown.items() if day_i < exp])
                        last_pick_i = day_i
                        last_regime_scale = market_regime(evals)["scale"]
                        repick_gap = repick_gap_days(last_regime_scale, repick_on, repick_off)
                tw = auto_tw or last_weights
            for c in blocked:   # bad data: no signal buys/sells; held coins just hold
                tw[c] = cur_w.get(c, 0.0) if holdings[c] > 0 else 0.0
            if kill_tripped:    # drawdown kill switch: no new buys, sells/stops still run
                for c in coins:
                    tw[c] = min(tw.get(c, 0.0), cur_w.get(c, 0.0))
            drift = max((abs(cur_w.get(c, 0) - tw.get(c, 0)) for c in coins), default=0)
            flip = any((last_weights.get(c, 0) > 0.05) != (tw.get(c, 0) > 0.05) for c in coins)
            if drift > drift_band or flip or d in contrib_by_date:
                pending_tw = dict(tw)
                pending_reason = "risk-off" if (auto and last_regime_scale == 0) else "rotation"
                last_weights = tw

    if riskoff_start is not None and days:
        _lag = (datetime.strptime(days[-1], "%Y-%m-%d") - datetime.strptime(riskoff_start, "%Y-%m-%d")).days
        riskoff_records.append({"risk_off_date": riskoff_start, "reinvested_date": None,
                                "lag_days": _lag, "censored": True})
    final = series[-1] if series else {}
    perf = performance_metrics(series)
    btc_perf = performance_metrics([{"value": s["btc_hold"], "cash_in": s["cash_in"]} for s in series])
    dca_perf = performance_metrics([{"value": s["weekly_dca_btc"], "cash_in": s["cash_in"]} for s in series])
    basket_perf = performance_metrics([{"value": s["basket_hold"], "cash_in": s["cash_in"]} for s in series])
    wins = [x for x in realized_pnls if x > 0]; losses = [x for x in realized_pnls if x <= 0]
    avg_val = (sum(s["value"] for s in series) / len(series)) if series else 0.0
    invested_pcts = [100 * s["invested"] / s["value"] for s in series if s["value"] > 0]
    qualities = {c: candle_quality(daily_by_coin[c]) for c in coins}
    summary = {"final_value": final.get("value", 0), "cash_in": round(cum_cash, 2),
               "basket_hold": final.get("basket_hold", 0),
               "btc_hold": final.get("btc_hold", 0), "hold_btc": final.get("btc_hold", 0),
               "weekly_dca_btc": final.get("weekly_dca_btc", 0),
               "dca_btc": final.get("weekly_dca_btc", 0),
               "total_fees": round(total_fees, 2),
               "total_slippage_usd": round(total_slippage, 2),
               "total_costs_usd": round(total_fees + total_slippage, 2),
               "trade_count": trade_count, "buy_count": buy_count, "sell_count": sell_count,
               "skipped_trades": skipped_trades,
               "data_skips": data_skips, "data_skip_count": len(data_skips),
               "kill_switch": {"dd_limit": dd_limit, "tripped": kill_tripped,
                               "tripped_date": kill_date, "final_dd_pct": round(dd_current * 100, 2),
                               "note": "time-weighted DD excl. contributions/withdrawals; latched, no buys while tripped (sells/stops still run), no reset in replay"},
               "turnover_usd": round(turnover, 2),
               "turnover_pct_of_avg_value": round(100 * turnover / avg_val, 2) if avg_val > 0 else 0.0,
               "win_rate_pct": round(100 * len(wins) / len(realized_pnls), 1) if realized_pnls else 0.0,
               "avg_winning_trade_usd": round(sum(wins) / len(wins), 2) if wins else 0.0,
               "avg_losing_trade_usd": round(sum(losses) / len(losses), 2) if losses else 0.0,
               "time_invested_pct": round(sum(invested_pcts) / len(invested_pcts), 1) if invested_pcts else 0.0,
               "avg_cash_pct": round(100 * (1 - sum(invested_pcts) / (100 * len(invested_pcts))), 2) if invested_pcts else 0.0,
               "exit_reason_pnl": {k: {"realized_pnl": round(exit_pnl[k], 2), "sell_count": exit_counts[k]}
                                   for k in ("stop", "rotation", "risk-off")},
               "risk_off_reinvestment": riskoff_records,
               "total_return_pct": perf["total_return_pct"],
               "btc_total_return_pct": btc_perf["total_return_pct"],
               "weekly_dca_btc_total_return_pct": dca_perf["total_return_pct"],
               "basket_total_return_pct": basket_perf["total_return_pct"],
               "repick_gaps_days": {"risk_on": repick_on, "risk_off": repick_off},
               "risk_off_floor": risk_off_floor, "repick_offset_days": repick_offset_days,
               "sharpe_ratio": perf["sharpe"], "sortino_ratio": perf["sortino"],
               "ann_return_pct": perf["ann_return_pct"], "ann_vol_pct": perf["ann_vol_pct"],
               "max_drawdown_pct": round(max_dd, 2),
               "performance": perf, "btc_performance": btc_perf, "hold_btc_performance": btc_perf,
               "weekly_dca_btc_performance": dca_perf, "dca_btc_performance": dca_perf,
               "basket_performance": basket_perf,
               "pnl": round(final.get("value", 0) - cum_cash, 2),
               "pnl_pct": round((final.get("value", 0) / cum_cash - 1) * 100, 2) if cum_cash else 0,
               "n_days": len(series),
               "data_quality": qualities,
               "synthetic_coins": [c for c in coins if qualities[c]["synthetic"]],
               "assumptions": {
                   "execution": "signals from closed candles; fills at next available candle open (skipped if unavailable)",
                   "buy_fee_pct": buy_fee * 100, "sell_fee_pct": sell_fee * 100,
                   "slippage_pct_per_side": slippage * 100,
                   "news_in_replay": False,
                   "news_note": "current news sentiment is never used in historical replay; live/paper signals only",
                   "universe_note": universe_note or "caller-supplied universe; point-in-time membership not verified",
                   "stops": "resting stops vs today's OHLC; gap fills at open, intraday cross at stop; synthetic candles queue next-open sell",
                   "data_gating": "signal trades skipped per-coin on stale (>2 bar-intervals old), incomplete (<30 bars or >2-bar gap) or synthetic-only data, recorded in data_skips; stops still run (genuine OHLC intraday, synthetic queues next open); blocked held coins keep current weight",
                   "kill_switch": "drawdown kill switch on time-weighted equity excluding contributions/withdrawals: at/over dd_limit it latches and blocks new buys for the rest of the replay (sells/stops still run); manual reset exists only in live paper trading",
                   "benchmarks": "same contribution dates/amounts; bought at contribution-day open (next available open if missing), paying the same buy fee + buy slippage as strategy buys (no sell fee: still held). Hold BTC (btc_hold/hold_btc): every contribution buys BTC at that day's open in full (next available BTC open if missing). Weekly DCA into BTC (weekly_dca_btc): each contribution split into 52 equal weekly tranches starting on the contribution date, each buying at that week's open (queued to next available BTC open); untranched cash stays in the benchmark value, so total contributed is identical — exposed as weekly_dca_btc (alias dca_btc)",
                    "repick_cadence": f"replay-only auto re-pick every {repick_on} days risk-on / {repick_off} days risk-off (live scan cadence unchanged)",
                    "risk_off_floor": f"severe risk-off (scale 0) invests at {risk_off_floor} of budget instead of exiting to cash (replay-only; live floor 0)",
                   "metrics": perf.get("assumptions", "")}}
    return series, summary

def _btc_regime(daily_by_coin, start, end):
    """Bull/bear/sideways label from BTC closes within [start, end] (approx +-10%)."""
    candles = daily_by_coin.get("BTC") or []
    pts = []
    for c in candles:
        d = datetime.fromtimestamp(c["t"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        if start <= d <= end: pts.append(c["c"])
    if len(pts) < 2: return "unknown"
    r = pts[-1] / pts[0] - 1 if pts[0] else 0.0
    return "bull" if r > 0.10 else ("bear" if r < -0.10 else "sideways")

def walk_forward_evaluation(periods, daily_by_coin, coins, amount=1000.0,
                            fee_scenarios=None, **replay_kwargs):
    """Chronological walk-forward framework. Each period is an independent
    replay with a single contribution at its start (no state leakage, nothing
    tuned on the final test period by this function). Periods:
    [{label, start, end, role}] with role train|validation|test.
    fee_scenarios: [{label, buy_fee, sell_fee, slippage}] — when given, every
    period is run under each scenario so cost sensitivity is visible.
    Returns [{label, start, end, role, market_regime, scenario, ...summary}]."""
    scenarios = fee_scenarios or [{"label": "base", "buy_fee": replay_kwargs.pop("buy_fee", FEE),
                                   "sell_fee": replay_kwargs.pop("sell_fee", FEE),
                                   "slippage": replay_kwargs.pop("slippage", 0.001)}]
    out = []
    for p in periods:
        regime = _btc_regime(daily_by_coin, p["start"], p["end"])
        for sc in scenarios:
            kw = dict(replay_kwargs)
            kw.update({"buy_fee": sc.get("buy_fee", FEE), "sell_fee": sc.get("sell_fee", FEE),
                       "slippage": sc.get("slippage", 0.001), "end_date": p["end"]})
            _, summ = replay([{"amount": amount, "date": p["start"]}], daily_by_coin, coins, **kw)
            out.append({"label": p.get("label", p["start"]), "start": p["start"], "end": p["end"],
                        "role": p.get("role", "test"), "market_regime": regime,
                        "scenario": sc.get("label", "base"), **summ})
    return out
