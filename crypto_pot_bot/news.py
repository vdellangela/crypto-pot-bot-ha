"""Free news sentiment: public RSS feeds (Cointelegraph, Decrypt, CoinDesk),
keyword-lexicon scoring, attributed to coins mentioned in the story.
No API key. Fails soft to neutral (0) if feeds are unreachable."""
import re, time, math
import xml.etree.ElementTree as ET
import urllib.request
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

FEEDS = [
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
]

NAMES = {  # ticker -> words that identify it in headlines
    "BTC": ["bitcoin", "btc"], "ETH": ["ethereum", "ether"], "SOL": ["solana", "sol"],
    "XRP": ["xrp", "ripple"], "DOGE": ["dogecoin", "doge"], "ADA": ["cardano", "ada"],
    "LINK": ["chainlink", "link token"], "AVAX": ["avalanche", "avax"],
    "PEPE": ["pepe"], "SHIB": ["shiba inu", "shib"], "LTC": ["litecoin", "ltc"],
    "DOT": ["polkadot"], "NEAR": ["near protocol"], "UNI": ["uniswap"],
    "ATOM": ["cosmos", "atom"], "SUI": ["sui"], "TRX": ["tron", "trx"],
    "TON": ["toncoin", "telegram"], "HBAR": ["hedera"], "ETC": ["ethereum classic"],
    "XLM": ["stellar", "xlm"], "FIL": ["filecoin"], "APT": ["aptos"],
    "ARB": ["arbitrum"], "OP": ["optimism"], "INJ": ["injective"], "FET": ["fetch.ai"],
    "TIA": ["celestia"], "SEI": ["sei"], "WLD": ["worldcoin"], "JUP": ["jupiter"],
    "ENA": ["ethena"], "ONDO": ["ondo"], "TAO": ["bittensor"], "KAS": ["kaspa"],
    "MATIC": ["polygon", "matic"], "POL": ["polygon"], "CRO": ["cronos", "crypto.com"],
    "WIF": ["dogwifhat", "wif"], "BONK": ["bonk"], "FLOKI": ["floki"],
}

BULL = {"surge": 2, "soars": 2, "rally": 2, "rallies": 2, "jumps": 1.5, "breakout": 2,
        "bullish": 2, "ath": 1.5, "record high": 2, "inflow": 1.5, "inflows": 1.5,
        "approved": 1.5, "approval": 1.5, "partnership": 1, "upgrade": 1, "rebound": 1.5,
        "recovery": 1, "gains": 1, "rises": 1, "climbs": 1, "strong": 0.7, "beats": 1,
        "adoption": 1, "momentum": 0.7, "lifts": 1, "wins": 1, "milestone": 1, "launch": 0.7,
        "launches": 0.7, "record": 0.7, "profit": 0.7, "buying": 0.7, "accumulate": 1}
BEAR = {"crash": 2, "crashes": 2, "plunge": 2, "plunges": 2, "drops": 1.5, "drop": 1,
        "falls": 1.5, "fall": 1, "slides": 1.5, "bearish": 2, "sell-off": 1.5, "selloff": 1.5,
        "lawsuit": 1.5, "hack": 2, "hacked": 2, "exploit": 2, "exploited": 2, "fears": 1.5,
        "declines": 1.5, "loses": 1, "warning": 1, "ban": 1.5, "banned": 1.5, "delisted": 2,
        "concerns": 1, "pressure": 1, "retreats": 1, "warning": 0.7, "risk": 0.5, "risks": 0.5,
        "charges": 1.5, "sec": 0.5, "investigation": 1.5, "liquidated": 1.5, "dump": 1.5,
        "dumps": 1.5, "weak": 1, "outflow": 1.5, "outflows": 1.5, "rejected": 1.5}

_cache = {"at": 0, "articles": []}

def _fetch_feed(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 crypto-pot-bot"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read()

def articles(max_age_h=72):
    """Recent articles: [{title, link, published, text}] cached 15 min."""
    now = time.time()
    if _cache["articles"] and now - _cache["at"] < 900:
        return _cache["articles"]
    out = []
    for url in FEEDS:
        try:
            root = ET.fromstring(_fetch_feed(url))
        except Exception:
            continue
        for item in root.iter("item"):
            def t(tag):
                e = item.find(tag)
                return (e.text or "").strip() if e is not None and e.text else ""
            title, link = t("title"), t("link") or t("guid")
            if not title: continue
            pub = None
            try:
                pub = parsedate_to_datetime(t("pubDate"))
                if pub.tzinfo is None: pub = pub.replace(tzinfo=timezone.utc)
            except Exception:
                pub = datetime.now(timezone.utc)
            age_h = (datetime.now(timezone.utc) - pub).total_seconds() / 3600
            if age_h > max_age_h: continue
            out.append({"title": title, "link": link, "published": pub.isoformat(),
                        "text": (title + " " + t("description")).lower(), "age_h": age_h})
    out.sort(key=lambda a: a["age_h"])
    _cache.update(at=now, articles=out)
    return out

def sentiment_of(text):
    s = 0.0
    for w, wt in BULL.items():
        if re.search(r"\b" + re.escape(w) + r"\b", text): s += wt
    for w, wt in BEAR.items():
        if re.search(r"\b" + re.escape(w) + r"\b", text): s -= wt
    return s

def coin_sentiment(coins):
    """coin -> {score -1..1, count, headlines:[{title,link}]} from last 72h of news."""
    arts = articles()
    res = {}
    for coin in coins:
        words = NAMES.get(coin.upper(), [coin.lower()])
        agg, hits = 0.0, []
        for a in arts:
            if any(re.search(r"\b" + re.escape(w) + r"\b", a["text"]) for w in words):
                s = sentiment_of(a["text"])
                wgt = 0.5 ** (a["age_h"] / 24)  # fresher stories count more
                agg += s * wgt
                hits.append({"title": a["title"], "link": a["link"], "sentiment": s})
        score = math.tanh(agg / 3.0) if hits else 0.0
        res[coin] = {"score": round(score, 3), "count": len(hits), "headlines": hits[:2]}
    return res

def any_news():
    return len(articles())
