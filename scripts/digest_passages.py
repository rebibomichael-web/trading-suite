#!/usr/bin/env python3
"""Where a price sits in a raw transcript: candidate numbers, the quote around one, and
whose passage it is in (criteria amendment 3, A1/A2). No model involved.

All positions refer to squash(raw), the whitespace-normalised text.
"""
import re

from digest_guard import digit_tokens

QUOTE_WORDS = 25
# names as the captions print them; "strategy" and "circle" are left out on purpose,
# they are ordinary words
NAMES = {
    "META": r"meta", "MU": r"micron", "AMZN": r"amazon", "PLTR": r"pal+[auo]n?t\w+",
    "INTC": r"intel", "AVGO": r"broadcom", "AMD": r"amd|advanced micro", "MSFT": r"microsoft",
    "TSM": r"tsm|tsmc|taiwan semi\w*", "GOOGL": r"google|googl|alphabet", "NVDA": r"nvidia",
    "AAPL": r"apple", "TSLA": r"tesla|tsla", "MRNA": r"moderna", "NOW": r"servicenow",
    "NFLX": r"netflix", "FSLR": r"first solar", "COIN": r"coinbase", "ORCL": r"oracle",
    "CRM": r"salesforce", "SNDK": r"sandisk", "NBIS": r"nebius", "BTC": r"bitcoin|btc",
    "ETH": r"ethereum|eth", "HIMS": r"hims", "MELI": r"mercadolibre", "BA": r"boeing", "SPCX": r"spacex|space x|spcx",
    "SPCE": r"virgin galactic", "SNOW": r"snowflake", "AOI": r"applied optoelectronics",
    "QQQ": r"qqq|nasdaq", "S&P 500": r"s&p|spy|spx", "IWM": r"iwm|russell", "DIA": r"dia|dow",
}
FAMILY = {"SPY": "S&P 500", "Nasdaq": "QQQ", "Dow": "DIA", "GOOG": "GOOGL", "SPACEX": "SPCX",
          "BTC-USD": "BTC", "ETH-USD": "ETH"}
NUMBER = re.compile(r"(?<![\w.,/])\$?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?![\w%/]|[.,]\d)")
NOT_A_PRICE = re.compile(
    r"\s*-?\s*(?:percent|%|days?|weeks?|months?|years?|hours?|minutes?|sessions?|shares?|delta|"
    r"basis|hikes?|times|people|million|billion|trillion|thousand|miles|cars|vehicles|robots|"
    r"contracts|countries|states|videos?)\b", re.I)
INDEX_NAME_BEFORE = re.compile(r"(?:S&P|Nasdaq|Russell|Dow)\s+$", re.I)


def squash(raw):
    return " ".join((raw or "").split())


def candidates(text):
    """[(start, token)] for every number that could be a price. Years, percentages,
    counts with a unit and the 500 of "S&P 500" are not."""
    out = []
    for m in NUMBER.finditer(text):
        tok = m[1]
        value = float(tok.replace(",", ""))
        whole = "." not in tok
        if ((whole and value < 10) or (whole and 2015 <= value <= 2035)
                or NOT_A_PRICE.match(text, m.end())
                or (tok in ("500", "100", "2000", "30") and INDEX_NAME_BEFORE.search(text[:m.start()]))):
            continue
        out.append((m.start(1), tok))
    return out


def ambiguous(text, start, end):
    """Another bare number right next to it, only a space between: "540 273"."""
    return bool(re.search(r"\d\s+\$?$", text[max(0, start - 12):start])
                or re.match(r"\s+\$?\d", text[end:end + 12]))


LOOSE = re.compile(r"(?:areas?|around|about|roughly|approximately|\d+s)", re.I)
LOOSE_WORDS = 3


def unfit(text, start, end):
    """Amendment 4, F1: why a number that is in the source is still not shown, or ""."""
    if re.fullmatch(r"[\d,]+\.\d{3,}", text[start:end]):
        return "filtered: more than 2 decimals"
    left = re.split(r"(?<=[.?!])\s+", text[:start])[-1].split()[-LOOSE_WORDS:]
    right = re.split(r"(?<=[.?!])\s+", text[end:], maxsplit=1)[0].split()[:LOOSE_WORDS]
    for word in left + right:
        if LOOSE.fullmatch(word.strip(".,;:?!$\"'")):
            return f"filtered: approximate wording ({word.strip('.,;:?!')})"
    return ""


def quote_at(text, start, end):
    """The sentence around a number, at most QUOTE_WORDS words."""
    left = re.split(r"(?<=[.?!])\s+", text[:start])[-1].split(" ")
    right = re.split(r"(?<=[.?!])\s+", text[end:], maxsplit=1)[0].split(" ")
    room = QUOTE_WORDS - 1
    before = min(len(left) - 1, max(room // 2, room - (len(right) - 1)))
    return (" ".join(left[len(left) - 1 - before:]) + text[start:end]
            + " ".join(right[:1 + room - before]))


def mentions(text, extra=None):
    """[(position, family)] of every company or index named in the text. extra adds
    {symbol: name as spoken} for tickers not in NAMES."""
    table = dict(NAMES)
    for sym, name in (extra or {}).items():
        if FAMILY.get(sym, sym) not in table:
            table[sym] = "|".join(re.escape(x.lower()) for x in (sym, name) if x)
    return sorted((m.start(), sym) for sym, rx in table.items()
                  for m in re.finditer(rf"(?<![a-z0-9])(?:{rx})(?![a-z0-9])", text.lower()))


def owners(found, pos):
    """The tickers named last before and first after a position."""
    before = [s for p, s in found if p <= pos][-1:]
    after = [s for p, s in found if p > pos][:1]
    return set(before + after)


def check_quote(level, quote, symbol, text, found):
    """A1/A2 and F1 for one quote. Returns ("verbatim"|"digits", "") to show the level,
    ("verbatim"|"digits", "filtered: ...") for a level that is in the source but not fit
    to show, or (None, reason). The tier-2 anchor is the caller's business."""
    quote = squash(quote)
    if not quote or len(quote.split()) > QUOTE_WORDS + 1:
        return None, "quote missing or too long"
    places = [m.start() for m in re.finditer(re.escape(quote), text)]
    if not places:
        return None, "quote not in source"
    forms = digit_tokens(level)
    hits = [(m.start(1), m.end(1), "verbatim" if abs(float(m[1].replace(",", "")) - level) < 0.005
             else "digits") for m in NUMBER.finditer(quote)
            if abs(float(m[1].replace(",", "")) - level) < 0.005 or m[1] in forms]
    if not hits:
        return None, "number not in quote"
    reason, filtered = "ambiguous number in quote", None
    for at in places:
        for a, b, how in hits:
            if ambiguous(text, at + a, at + b):
                continue
            if FAMILY.get(symbol, symbol) in owners(found, at + a):
                why = unfit(text, at + a, at + b)
                if not why:
                    return how, ""
                filtered = filtered or (how, why)
                continue
            reason = "quote is in another ticker's passage"
    return filtered or (None, reason)
