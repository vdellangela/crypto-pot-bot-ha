"""Market data: Binance public REST first, CoinGecko fallback. No API key needed."""
import json, urllib.request, urllib.error
from datetime import datetime, timezone

BINANCE = "https://api.binance.com"
COINGECKO = "https://api.coingecko.com/api/v3"

COINS = {
    "BTC": {"symbol": "BTCUSDT", "gecko": "bitcoin", "name": "Bitcoin"},
    "ETH": {"symbol": "ETHUSDT", "gecko": "ethereum", "name": "Ethereum"},
    "SOL": {"symbol": "SOLUSDT", "gecko": "solana", "name": "Solana"},
    "ADA": {"symbol": "cardano", "gecko": "cardano", "name": "Cardano"},
    "LINK": {"symbol": "LINKUSDT", "gecko": "chainlink", "name": "Chainlink"},
    "AVAX": {"symbol": "AVAXUSDT", "gecko": "avalanche-2", "name": "Avalanche"},
}
# fix ADA symbol typo guard
COINS["ADA"]["symbol"] = "ADAUSDT"

def symbol_for(coin):
    """Any coin ticker -> Binance USDT pair. e.g. DOGE -> DOGEUSDT, PEPE -> 1000PEPEUSDT fallback."""
    coin = coin.upper().strip()
    if coin in COINS:
        return COINS[coin]["symbol"]
    return f"{coin}USDT"

def is_supported(coin):
    return bool(coin) and coin.isalnum() and 2 <= len(coin) <= 12

def _get(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "crypto-pot-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def fetch_candles(coin, interval="1d", limit=365):
    """Return list of dicts {t (ms), o,h,l,c,v} ascending + source name."""
    meta = COINS.get(coin, {})
    for sym in dict.fromkeys([symbol_for(coin), f"1000{coin.upper()}USDT"]):
        try:
            data = _get(f"{BINANCE}/api/v3/klines?symbol={sym}&interval={interval}&limit={limit}")
            out = [{"t": int(k[0]), "o": float(k[1]), "h": float(k[2]), "l": float(k[3]),
                    "c": float(k[4]), "v": float(k[5]), "src": "Binance", "synthetic": False,
                    "quality": "ohlcv"} for k in data]
            if out:
                return out, "Binance"
        except Exception:
            continue
    if not meta.get("gecko"):
        raise ValueError(f"{coin}: no Binance pair found and no CoinGecko fallback")
    # Fallback: CoinGecko market_chart (daily for >=30d, hourly-ish below)
    days = 1 if interval == "1h" and limit <= 24 else (90 if limit <= 90 else 365)
    data = _get(f"{COINGECKO}/coins/{meta['gecko']}/market_chart?vs_currency=usd&days={days}&interval=daily")
    out = []
    for ts, price in data.get("prices", []):
        # Close-only synthetic candle: no genuine high/low/volume. Flagged so
        # indicators/stops that need OHLCV are disabled/adapted downstream.
        out.append({"t": int(ts), "o": price, "h": price, "l": price, "c": price, "v": 0.0,
                    "src": "CoinGecko", "synthetic": True, "quality": "synthetic_close_only"})
    return out[-limit:], "CoinGecko"

def fetch_prices(coins):
    """Latest price per coin."""
    out, src = {}, "Binance"
    sym_of = {}
    for c in coins:
        sym_of[c] = symbol_for(c)
    from urllib.parse import quote
    wanted = set()
    for c in coins:
        wanted.add(sym_of[c]); wanted.add(f"1000{c.upper()}USDT")
    try:
        data = _get(f"{BINANCE}/api/v3/ticker/price?symbols=" +
                    quote(json.dumps(sorted(wanted)).replace(" ", ""), safe=""))
        m = {d["symbol"]: float(d["price"]) for d in data}
        for c in coins:
            for s in (sym_of[c], f"1000{c.upper()}USDT"):
                if s in m:
                    out[c] = m[s]; break
    except Exception:
        pass
    # per-coin fallback (one bad ticker must not poison the batch)
    for c in coins:
        if c in out: continue
        for s in (sym_of[c], f"1000{c.upper()}USDT"):
            try:
                d = _get(f"{BINANCE}/api/v3/ticker/price?symbol={s}")
                out[c] = float(d["price"])  # pair-native units (e.g. 1000PEPEUSDT), consistent with candles
                break
            except Exception:
                continue
    if out:
        return out, src
    src = "CoinGecko"
    for c in coins:
        if c not in COINS or c in out: continue
        try:
            d = _get(f"{COINGECKO}/simple/price?ids={COINS[c]['gecko']}&vs_currency=usd")
            out[c] = float(d[COINS[c]["gecko"]]["usd"])
        except Exception:
            pass
    return out, src

STABLES = {"U", "USDC", "FDUSD", "TUSD", "DAI", "USDS", "USDJ", "USDD", "USDG", "EUR", "GBP", "BUSD", "RLUSD", "USDE", "BFUSD", "XUSD", "AUSD", "USD1"}
# Binance tokenized equities: <TICKER>B (e.g. NVDAB, SNDKB, SOXLB) — not spot crypto bets
TOKENIZED_B = {"NVDA", "SNDK", "SOXL", "AAPL", "MSFT", "TSLA", "META", "GOOGL", "AMZN", "MSTR", "SPX", "QQQ", "COIN", "HOOD", "PLTR", "AMD", "INTC"}

# Fixed universe for HISTORICAL replay only. Point-in-time Binance liquidity
# membership is not available from the public API used here, so we do NOT use
# today's top-30 for history (survivorship bias). This fixed set of long-lived
# large coins is defined independently of any test period; coins only become
# eligible once they actually have >=60 candles. Results are still labelled
# as having incomplete historical universe data (see replay summary).
FIXED_HISTORICAL_UNIVERSE = ["BTC", "ETH", "BNB", "XRP", "ADA", "SOL", "DOGE", "LINK", "AVAX"]
REPLAY_UNIVERSE_NOTE = ("Fixed pre-defined universe (BTC,ETH,BNB,XRP,ADA,SOL,DOGE,LINK,AVAX); "
                        "point-in-time historical liquidity/membership unavailable — "
                        "treat as incomplete-history results, not an unbiased historical universe.")

def top_universe(limit=30):
    """Most liquid Binance USDT pairs by 24h quote volume (stablecoins/leveraged tokens excluded).
    Returns [(coin, quote_volume_usd), ...] — this is the bot's hunting ground."""
    data = _get(f"{BINANCE}/api/v3/ticker/24hr")
    rows = []
    for d in data:
        sym = d["symbol"]
        if not sym.endswith("USDT"): continue
        base = sym[:-4]
        coin = base[4:] if base.startswith("1000") and base[4:].isalpha() else base
        if coin in STABLES or not coin.isalpha(): continue
        if coin.endswith("B") and coin[:-1] in TOKENIZED_B: continue
        if coin.endswith("USD") and len(coin) > 3: continue  # USD-pegged tokens (RLUSD, FDUSD...)
        if any(base.endswith(s) for s in ("UP", "DOWN", "BULL", "BEAR")): continue
        rows.append((coin, float(d["quoteVolume"])))
    rows.sort(key=lambda x: -x[1])
    return rows[:limit]

def volume_map(coins):
    """24h quote volume for arbitrary coins (best-effort)."""
    out = {}
    try:
        data = _get(f"{BINANCE}/api/v3/ticker/24hr")
        m = {d["symbol"]: float(d["quoteVolume"]) for d in data}
        for c in coins:
            for s in (symbol_for(c), f"1000{c.upper()}USDT"):
                if s in m: out[c] = m[s]; break
    except Exception:
        pass
    return out

FUTURES = "https://fapi.binance.com"

def fetch_positioning(coins):
    """Futures positioning per coin: {coin: {funding_rate (per 8h), ls_ratio}}.
    Public Binance futures endpoints, fail-soft per coin ({} entries omitted).
    Consumed by bot_engine.select_picks' contrarian tilt (funding_weight)."""
    out = {}
    for cn in coins:
        sym = symbol_for(cn)
        entry = {}
        try:
            d = _get(f"{FUTURES}/fapi/v1/premiumIndex?symbol={sym}")
            if d and d.get("lastFundingRate") not in (None, ""):
                entry["funding_rate"] = float(d["lastFundingRate"])
        except Exception: pass
        try:
            d = _get(f"{FUTURES}/futures/data/globalLongShortAccountRatio?symbol={sym}&period=5m&limit=1")
            if d and isinstance(d, list) and d[0].get("longShortRatio") not in (None, ""):
                entry["ls_ratio"] = float(d[0]["longShortRatio"])
        except Exception: pass
        if entry: out[cn] = entry
    return out

def iso_date(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
