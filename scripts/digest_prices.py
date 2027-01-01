#!/usr/bin/env python3
"""Last close and day % next to the v2 digest's tickers (Mike's request 2027-01-01).
Display only.

Close = the last completed US session before the digest day; % = against the session
before it. Source: Yahoo's chart API, the same one fetch_youtube_transcripts.py uses for
prices/daily_closes.json. That file itself is not read: the Dell writes it at 22:00
Israel time, while the US market is open, so its newest row is not a close.

No price beats a wrong price: a name that does not resolve, an instrument that is not a
US-dollar stock or ETF, or a symbol without both sessions gets none, and is counted.
"""
import datetime
import json
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

from digest_levels import ALIASES
from digest_passages import NAMES
from rec.rec_extract import NAME_TO_TICKER

NY = ZoneInfo("America/New_York")
CLOSED_AFTER = datetime.time(16, 15)        # ET; the official close is in by then
CALENDAR = "SPY"                            # its rows say which days were sessions
URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}?range=3mo&interval=1d"

# ── name -> symbol ──────────────────────────────────────────────────────────

# caption and model spellings of one name (ROADMAP Y-2)
MANGLED = [(re.compile(r"\bSPCE X\b|\bSpace X\b", re.I), "SpaceX"),
           (re.compile(r"\bQ QQ\b|\bQQ Q\b"), "QQQ")]
ORDINARY = {"strategy", "circle"}           # in NAME_TO_TICKER, but everyday words
COMPANIES = {n: t for n, t in NAME_TO_TICKER.items() if n not in ORDINARY}
COMPANIES.update({n.lower(): t for n, t in ALIASES.items()})
# Coins: BTC and ETH are also US-listed funds, so the bare symbol finds the wrong price.
# A coin has no US session close either. Indexes are not tradeable symbols.
NEVER = set("BTC ETH SOL XRP DOGE ADA KAS LINK HYPE LTC SUI AVAX BNB USDT USDC "
            "VIX DXY SPX NDX DJI RUT".split())
# Words that are also someone's symbol: only with a $, or the company's name, in the source.
DENY = set("AI AGI API ATH BEAD BS CEO CFO CPI DC DOJ EPS ETF EU EV EVS FAA FBI FCC FDA FED "
           "FOMC FSD GDP GOLD GPU IPO IRS IT LLM METR NASA NATO NFP NOW OIL OPEC OPEN PCE PE PM "
           "PPI Q QE QQ QT RSI SEC TA UAE UK US USA USD WTI YTD".split())
KNOWN = (set(NAME_TO_TICKER.values()) | {s for s in NAMES if s.isalpha()} | {"SPY", "GOOG"}) - DENY
SYMBOL = r"[A-Z]{1,5}(?:[.-][A-Z])?"
TOKEN = re.compile(rf"(?<![A-Za-z0-9$.])(\$?)({SYMBOL})(?![A-Za-z0-9])")
ONLY_SYMBOLS = re.compile(rf"\$?{SYMBOL}(?:(?:\s*[,/&+]\s*|\s+and\s+|\s*,\s*and\s+)\$?{SYMBOL})*")


def resolve(name, source=""):
    """Symbols a section or story NAME stands for, in reading order. source is the text
    the entry came from; it decides the doubtful ones."""
    for rx, good in MANGLED:
        name = rx.sub(good, name)
    found = []
    for company, sym in COMPANIES.items():
        for m in re.finditer(rf"(?<![A-Za-z0-9]){re.escape(company)}(?![A-Za-z0-9])", name, re.I):
            if name[m.start()].isupper():
                found.append((m.start(), sym))
    whole = bool(ONLY_SYMBOLS.fullmatch(name.strip()))
    for m in TOKEN.finditer(name):
        sym = ALIASES.get(m[2], m[2])
        cashtag = bool(m[1]) or bool(re.search(rf"\${re.escape(m[2])}(?![A-Za-z0-9])", source))
        spoken = any(t == sym and n in source.lower() for n, t in COMPANIES.items())
        if sym == "SPCE" and not spoken:
            continue                        # most likely SpaceX, misheard as "SPCE X"
        if cashtag or spoken or sym in KNOWN or (whole and len(sym) > 1 and sym not in DENY):
            found.append((m.start(), sym))
    out = []
    for _, sym in sorted(found):
        if sym not in out and sym.split("-")[0] not in NEVER:
            out.append(sym)
    return out


# ── symbol -> close and % ───────────────────────────────────────────────────

def fetch_closes(symbol):
    """{"YYYY-MM-DD" (New York): close} of a US-dollar stock or ETF; raises otherwise."""
    url = URL.format(urllib.parse.quote(symbol.replace(".", "-")))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=10) as reply:
                result = json.load(reply)["chart"]["result"][0]
            break
        except Exception as e:
            if attempt == 2 or getattr(e, "code", None) == 404:
                raise
    meta = result["meta"]
    if meta.get("currency") != "USD" or meta.get("instrumentType") not in ("EQUITY", "ETF"):
        raise ValueError(f"not a US-dollar stock or ETF ({meta.get('instrumentType')})")
    return {datetime.datetime.fromtimestamp(ts, NY).strftime("%Y-%m-%d"): float(c)
            for ts, c in zip(result["timestamp"], result["indicators"]["quote"][0]["close"])
            if c is not None}


def last_sessions(days, digest_day, now=None):
    """(session, the one before): the last two completed sessions before digest_day."""
    now = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(NY)
    today = now.strftime("%Y-%m-%d")
    done = sorted(d for d in days if d < digest_day
                  and (d < today or (d == today and now.time() >= CLOSED_AFTER)))
    if len(done) < 2:
        raise ValueError("fewer than two completed sessions")
    return done[-1], done[-2]


def tag(close, before):
    """$389.99 ▲0.63% / $151.00 ▼−2.27% / $10.00 0.00%"""
    pct = round((close / before - 1) * 100, 2)
    sign = "▲" if pct > 0 else "▼−" if pct < 0 else ""
    return f"${close:,.2f} {sign}{abs(pct):.2f}%"


class Prices:
    """Price tags for one issue. Each symbol's tag is handed out once, in reading order."""

    def __init__(self, symbols=(), digest_day="", now=None, fetch=None):
        self.tags, self.failed, self.unnamed, self.used = {}, {}, [], set()
        symbols = sorted(set(symbols))
        if not symbols:
            return
        fetch = fetch or fetch_closes

        def one(sym):
            try:
                return fetch(sym)
            except Exception as e:
                return e

        with ThreadPoolExecutor(8) as pool:
            got = dict(zip([CALENDAR] + symbols, pool.map(one, [CALENDAR] + symbols)))
        try:
            if isinstance(got[CALENDAR], Exception):
                raise got[CALENDAR]
            session, before = last_sessions(got[CALENDAR], digest_day, now)
        except Exception as e:
            self.failed = {s: f"session unknown: {e!r}" for s in symbols}
            return
        for sym in symbols:
            rows = got[sym]
            if isinstance(rows, Exception):
                self.failed[sym] = repr(rows)
            elif not (rows.get(session) and rows.get(before)):
                self.failed[sym] = f"no close for both {before} and {session}"
            else:
                self.tags[sym] = tag(rows[session], rows[before])
        log(f"closes of {session} against {before}: {len(self.tags)} of {len(symbols)} symbols")

    def take(self, symbols):
        """[(symbol, tag)] for those not shown yet."""
        new = [s for s in symbols if s in self.tags and s not in self.used]
        self.used.update(new)
        return [(s, self.tags[s]) for s in new]

    def report(self):
        """The run-log count of everything shown without a price."""
        n = len(self.failed) + len(self.unnamed)
        if n:
            why = [f"{s} ({e})" for s, e in sorted(self.failed.items())]
            why += [f"{name!r} (no listed ticker in the name)" for name in self.unnamed]
            print(f"::warning::digest v2 prices: {n} shown without a price: " + "; ".join(why))
        return n


def log(msg):
    print(f"digest v2 prices: {msg}")
