#!/usr/bin/env python3
"""Price levels for the v2 digest: extraction, the source guard (D2), and the
per-ticker ladder image (D3). Same item dicts as digest_v2.py.

Levels are read from the RAW transcript or post (criteria amendment 3). The script
finds every number that could be a price, the model only says whose price it is and what
it does, two independent readings must agree on ticker and price (amendment 4), and every level must pass on the sentence it came from. Our own summary and the
video title do not count as source.
"""
import json
import os
import re

from digest_guard import in_band, text_tiers
from digest_parallel import run_parallel
from digest_passages import candidates, check_quote, mentions, quote_at, squash
from rec.rec_extract import parse_llm_json

DEADLINE_S = 420
KINDS = ("target", "resistance", "support", "breakdown", "short_target")
INDEX_NAMES = {"SPY": "SPY", "QQQ": "QQQ", "S&P": "S&P 500", "S&P 500": "S&P 500",
               "SPX": "S&P 500", "NASDAQ": "Nasdaq", "NDX": "Nasdaq", "IWM": "IWM",
               "DIA": "DIA", "DOW": "Dow"}
ALIASES = {"SPACEX": "SPCX"}

LEVELS_PROMPT = """Below is the raw caption text of one investor video (or post). Every number that
could be a price carries a tag: <<12>>34678 is number 12. Say for EVERY tagged number whether it
is a price level of a named asset. Return ONLY a JSON object, no prose around it:

{"levels": [{"symbol": "TSLA", "said_as": "Tesla", "level": 346.78, "kind": "breakdown",
             "ids": [12, 15], "note": "close below turns him short"}],
 "other": [1, 2, 3]}

RULES
1. A price level is ANY price the speaker puts on that asset's own chart: support, resistance,
   target, stop, entry, trend or channel line, Fibonacci or average, last week's high, low or
   close. List every one, not only the important ones. One entry per asset and price, with all
   the ids where it is said.
2. "other" is everything else: option strikes, dates, counts, percentages, other people's
   prices for something that is not a chart level, and a number the speaker corrects at once
   ("91835 sorry 71835": the first is other).
3. Every id appears exactly once, in "levels" or in "other".
4. level: the price meant, with exactly the digits printed. Captions often lose the decimal
   point: 34678 for a stock trading near 350 is 346.78. Put the point back, never round, never
   add or drop a digit.
5. symbol: the exchange ticker of the asset being discussed at that moment. The speaker moves
   from one asset to the next; use the text around the number. For indexes use S&P 500, and QQQ
   for a Nasdaq price in the hundreds. said_as: the name as printed in the text.
6. kind:
     target        an upside objective, or a level that opens higher objectives
     resistance    the nearest cap above the current price
     support       may hold price on the way down
     breakdown     a close below it turns the speaker bearish
     short_target  a downside objective
   For anything else pick the closest one.
7. note: what happens there, at most 10 words. Keep a condition as a condition.

SOURCE: {who}: {title}
<<<
{text}
>>>
"""


def log(msg):
    print(f"digest v2 levels: {msg}")


def symbol_of(name):
    sym = str(name or "").upper().lstrip("$")
    return INDEX_NAMES.get(sym, ALIASES.get(sym, sym))


def tagged(text, cands):
    out, last = [], 0
    for i, (at, _) in enumerate(cands, 1):
        out += [text[last:at], f"<<{i}>>"]
        last = at
    return "".join(out) + text[last:]


def read_item(item, ask):
    """One reading of one source, one model call: {candidate number: its label}."""
    text = squash(item["raw"])
    cands = candidates(text)
    if not cands:
        return {}
    prompt = (LEVELS_PROMPT.replace("{who}", item["who"]).replace("{title}", item["title"])
              .replace("{text}", tagged(text, cands)))
    raw = parse_llm_json(ask(prompt, ""))
    if not isinstance(raw, dict) or not isinstance(raw.get("levels"), list):
        raise ValueError(f"levels reply for {item['id']} is not the expected JSON")
    labels = {}
    for e in raw["levels"]:
        for i in (e.get("ids") or []) if isinstance(e, dict) else []:
            if isinstance(i, int) and 1 <= i <= len(cands):
                labels.setdefault(i, e)
    skipped = set(range(1, len(cands) + 1)) - set(labels) - {
        i for i in raw.get("other") or [] if isinstance(i, int)}
    log(f"{item['who']} / {item['id']}: {len(cands)} candidate numbers, {len(labels)} read as levels"
        + (f", {len(skipped)} skipped" if skipped else ""))
    return labels


def said(label):
    """What one reading claims about one number: (ticker, price), or None."""
    if label is None:
        return None
    level = label.get("level")
    if isinstance(level, (int, float)) and not isinstance(level, bool):
        level = float(level)
    else:
        level = str(level)         # malformed: the guard drops it
    return symbol_of(label.get("symbol")), level


def agree(item, one, two):
    """F2. Entries both readings give the same ticker and price, number by number, and
    the contested rest as [(entry, reason)]."""
    text = squash(item["raw"])
    cands = candidates(text)
    entries, contested = {}, []
    for i in sorted(set(one) | set(two)):
        at, token = cands[i - 1]
        quote = quote_at(text, at, at + len(token))
        a, b = said(one.get(i)), said(two.get(i))
        if a == b:
            e = entries.setdefault(a, dict(one[i], symbol=a[0], item=item, quotes=[], second=two[i]))
            e["quotes"].append(quote)
        else:
            claim = a or b
            names = ["not a level" if x is None else f"{x[0]} {x[1]}" for x in (a, b)]
            contested.append((a, b, dict(one.get(i) or two[i], symbol=claim[0], level=claim[1],
                                         item=item, quote=quote),
                              f"contested: reading 1 {names[0]}, reading 2 {names[1]}"))
    # a level agreed on at another place in the text is not lost
    return list(entries.values()), [(e, why) for a, b, e, why in contested
                                    if not ({a, b} - {None} <= set(entries))]


def guard_levels(entries):
    """D2 + A1/A2. Returns (kept, dropped). dropped = [(entry, reason)]. An entry passes
    if one of its quotes does. A kept level carries verified="verbatim"|"digits" and the
    quote it passed on. A note with an unverified number loses the note, not the level."""
    good, dropped, anchors, texts = [], [], {}, {}
    for e in entries:
        level = e.get("level")
        if (e.get("kind") not in KINDS or not e.get("symbol") or isinstance(level, bool)
                or not isinstance(level, (int, float))):
            dropped.append((e, "malformed"))
            continue
        item, sym = e["item"], symbol_of(e["symbol"])
        if item["id"] not in texts:
            text = squash(item["raw"])
            said = {symbol_of(x.get("symbol")): x.get("said_as") for x in entries if x["item"] is item}
            texts[item["id"]] = (text, mentions(text, said))
        text, found = texts[item["id"]]
        results = [(check_quote(float(level), q, sym, text, found), q) for q in e["quotes"]]
        best = min(results, key=lambda r: (r[0][0] is None, bool(r[0][1]), r[0][0] != "verbatim"),
                   default=((None, "no quote"), ""))
        (how, why), quote = best
        if how is None:
            dropped.append((dict(e, quote=quote), why))
            continue
        # a loosely stated price is not shown, but it still says what scale this stock
        # trades at: the tier-2 rule is unchanged by F1
        if any(r[0][0] == "verbatim" for r in results):
            anchors.setdefault(sym, set()).add(float(level))
        if why:
            dropped.append((dict(e, quote=quote), why))
            continue
        good.append((e, sym, how, quote))
    kept = {}
    for e, sym, how, quote in good:
        near = anchors.get(sym, set())
        if how == "digits" and not in_band(e["level"], near):
            dropped.append((dict(e, quote=quote),
                            "digits found, but no verbatim level of this ticker within 0.5x-2x"))
            continue
        note = e.get("note") or ""
        if None in text_tiers(note, e["item"]["raw"], near).values():
            log(f"note dropped, unverified number: {sym} {e['level']:g} {note!r}")
            note = ""
        kept.setdefault((sym, float(e["level"]), e["item"]["id"]), {
            "symbol": sym, "level": float(e["level"]), "high": None, "kind": e["kind"], "note": note,
            "index": sym in INDEX_NAMES.values(), "item": e["item"], "verified": how,
            "anchors": near, "quote": quote,
            "second": {k: (e.get("second") or {}).get(k) for k in ("kind", "note")}})
    return sorted(kept.values(), key=lambda lv: (lv["symbol"], -lv["level"])), dropped


def extract_levels(items, ask, seconds=DEADLINE_S, trace=None):
    """Every verified level of today's sources, from their raw text. Raises if a source
    cannot be read: a missing chart must say so, not look like a quiet day."""
    got = run_parallel({(it["id"], n): (lambda it=it: read_item(it, ask))
                        for it in items for n in (1, 2)}, seconds)
    for value in got.values():
        if isinstance(value, Exception):
            raise value
    entries, contested = [], []
    for it in items:
        same, other = agree(it, got[it["id"], 1], got[it["id"], 2])
        entries += same
        contested += other
    kept, dropped = guard_levels(entries)
    dropped += contested
    n2 = sum(lv["verified"] == "digits" for lv in kept)
    log(f"{len(kept)} verified ({len(kept) - n2} verbatim, {n2} digits), "
        f"{len(dropped)} dropped ({len(contested)} contested between the two readings)")
    for lv in kept:
        tier_no = "tier 1 verified" if lv["verified"] == "verbatim" else "tier 2 accepted"
        log(f"  {tier_no} {lv['symbol']} {span(lv)} ({lv['kind']}), {lv['item']['who']}")
    for e, why in dropped:
        log(f"  dropped {e.get('symbol')} {e.get('level')} ({e.get('kind')}): {why}")
    if trace:
        with open(trace, "w") as fh:
            json.dump({"kept": [dict({k: lv[k] for k in ("symbol", "level", "kind", "note", "verified",
                                                         "quote", "second")}, source=lv["item"]["id"]) for lv in kept],
                       "dropped": [{"symbol": e.get("symbol"), "level": e.get("level"), "why": why,
                                    "quote": e.get("quote"), "source": e["item"]["id"]}
                                   for e, why in dropped]}, fh, indent=1)
    return kept


def join_ranges(rows):
    """"717 to 725" in the text makes one table row of two verified levels."""
    out, used = [], set()
    for lo in rows:
        for hi in rows:
            if (lo["symbol"] == hi["symbol"] and lo["item"] is hi["item"] and lo["level"] < hi["level"]
                    and re.search(rf"(?<![\w.,]){re.escape(fmt(lo['level']))}\s*(?:to|-|–)\s*\$?"
                                  rf"{re.escape(fmt(hi['level']))}(?![\w]|[.,]\d)", squash(lo["item"]["raw"]))):
                out.append(dict(lo, high=hi["level"]))
                used |= {id(lo), id(hi)}
    return out + [r for r in rows if id(r) not in used]


def fmt(v):
    return f"{v:,.2f}".removesuffix(".00")


def span(lv):
    return fmt(lv["level"]) + (f"–{fmt(lv['high'])}" if lv.get("high") else "")


def cell(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().replace("|", "\\|") or "—"


def render_index_table(levels, clean):
    rows = join_ranges([lv for lv in levels if lv["index"]])
    if not rows:
        return ""
    rows.sort(key=lambda lv: (lv["symbol"] != "QQQ", lv["symbol"], -lv["level"]))
    return "\n".join(
        ["| Index | Level | What happens there | Source |", "|---|---:|---|---|"]
        + [f"| **{cell(clean(lv['symbol']))}** | {span(lv)} | "
           f"{cell(clean(lv.get('note')))} | {cell(clean(lv['item']['who']))} |" for lv in rows])


# ── D3: the ladder image ────────────────────────────────────────────────────

MIN_LEVELS = 3
CHART_DIR = "charts/youtube"
# colour, line width, dashed, bold label: the canvas board 6 styles
STYLE = {
    "target": ("#1a7f37", 2.0, False, False),
    "far_target": ("#1a7f37", 1.5, True, False),
    "resistance": ("#1f2328", 2.5, False, True),
    "support": ("#59636e", 1.5, False, False),
    "breakdown": ("#cf222e", 2.0, False, False),
    "short_target": ("#cf222e", 1.5, True, False),
}
PLAIN = {"target": "target", "resistance": "resistance", "support": "support",
         "breakdown": "close below turns bearish", "short_target": "short target"}
W, H, TOP, BOTTOM = 780, 380, 26, 354      # px; the plot spans TOP..BOTTOM
X0, X1, ROW = 80, 400, 15                  # line start / end, minimum label spacing


def chart_levels(levels):
    """{ticker: [levels high to low]}, for tickers with enough verified levels.
    Two channels naming one price make one rung."""
    by = {}
    for lv in levels:
        if not lv["index"]:
            by.setdefault(lv["symbol"], {}).setdefault(lv["level"], lv)
    out = {}
    for sym, rungs in by.items():
        if len(rungs) >= MIN_LEVELS:
            out[sym] = [rungs[p] for p in sorted(rungs, reverse=True)]
        else:
            log(f"{sym}: {len(rungs)} verified level(s), fewer than {MIN_LEVELS}: no chart")
    return out


def spread(ys, gap=ROW, lo=10, hi=H - 8):
    """Label positions: as close to ys (ascending) as a minimum gap allows."""
    out = []
    for y in ys:
        out.append(max(y, out[-1] + gap) if out else max(y, lo))
    if out and out[-1] > hi:
        out[-1] = hi
        for i in range(len(out) - 2, -1, -1):
            out[i] = min(out[i], out[i + 1] - gap)
    return out


def draw_ladder(ticker, rungs, dest):
    """Horizontal price ladder, y strictly proportional to price."""
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib.figure import Figure

    prices = [r["level"] for r in rungs]
    top, bottom = max(prices), min(prices)
    if top == bottom:
        raise ValueError("ladder needs two different prices")

    def y(p):
        return TOP + (top - p) / (top - bottom) * (BOTTOM - TOP)

    title_h = 34
    extra = max(0, len(rungs) * ROW - H)       # many rungs: grow, do not overlap
    fig = Figure(figsize=(W / 100, (H + title_h + extra) / 100), dpi=200, facecolor="white")
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, W)
    ax.set_ylim(H + extra, -title_h)
    ax.axis("off")
    px = 72 / 100                              # 1 mock px in points
    who = list(dict.fromkeys(f"{r['item']['who']}, {r['item']['date']}" for r in rungs))
    ax.text(16, -14, f"{ticker} · {'; '.join(who)}", fontsize=14 * px, fontweight="bold",
            color="#1f2328", va="center", parse_math=False)

    # one heavy line only: the nearest cap. Caps above it are where a breakout goes next.
    resist = [r["level"] for r in rungs if r["kind"] == "resistance"]
    rungs = [dict(r, kind="target") if r["kind"] == "resistance" and r["level"] > min(resist)
             else r for r in rungs]
    below = [r["level"] for r in rungs if r["kind"] == "support" and resist
             and r["level"] < min(resist)]
    if below:
        a, b = y(min(resist)), y(max(below))
        ax.fill_between([X0, X1], a, b, color="#eaeef2", linewidth=0, zorder=0)
        if b - a >= 15:
            ax.text(X0 + 8, (a + b) / 2, "support to resistance", fontsize=11 * px, color="#59636e", va="center")

    targets = sorted(r["level"] for r in rungs if r["kind"] == "target")
    ys = [y(r["level"]) for r in rungs]
    for r, yy, ly in zip(rungs, ys, spread(ys, hi=H + extra - 8)):
        kind = "far_target" if r["kind"] == "target" and r["level"] in targets[2:] else r["kind"]
        color, width, dashed, bold = STYLE[kind]
        ax.plot([X0, X1], [yy, yy], color=color, linewidth=width * px,
                linestyle=(0, (5, 4)) if dashed else "-", solid_capstyle="butt")
        if abs(ly - yy) > 1:                   # label moved: tie it to its line
            for xs in ((X0 - 6, X0), (X1 + 10, X1)):
                ax.plot(xs, [ly, yy], color="#8c959f", linewidth=0.8 * px)
        ax.text(X0 - 8, ly, span(r), ha="right", va="center", fontsize=12.5 * px,
                fontweight="bold", color=color)
        note = " ".join(str(r.get("note") or PLAIN[r["kind"]]).split())
        room = 42 if bold else 52              # characters that fit right of the lines
        note = note if len(note) <= room else note[:room - 1].rsplit(" ", 1)[0] + "…"
        ax.text(X1 + 12, ly, note, va="center", fontsize=12.5 * px, color="#1f2328",
                fontweight="bold" if bold else "normal", parse_math=False)
    fig.savefig(dest, facecolor="white")


def save_chart(ticker, rungs, day, root="."):
    """Draw to charts/youtube/<day>-<ticker>.png. A second run on one day gets its
    own file: the first issue's image is never overwritten. Returns the repo path."""
    safe = re.sub(r"[^A-Za-z0-9.-]", "", ticker) or "chart"
    os.makedirs(os.path.join(root, CHART_DIR), exist_ok=True)
    n, rel = 1, f"{CHART_DIR}/{day}-{safe}.png"
    while os.path.exists(os.path.join(root, rel)):
        n += 1
        rel = f"{CHART_DIR}/{day}-{safe}-{n}.png"
    draw_ladder(ticker, rungs, os.path.join(root, rel))
    log(f"drew {rel} ({len(rungs)} levels)")
    return rel
