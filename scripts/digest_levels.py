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


def fmt(v):
    return f"{v:,.2f}".removesuffix(".00")


def span(lv):
    return fmt(lv["level"]) + (f"–{fmt(lv['high'])}" if lv.get("high") else "")


def cell(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().replace("|", "\\|") or "—"


# ── D3: the ladder image ────────────────────────────────────────────────────

MIN_LEVELS = 3
CHART_DIR = "charts/youtube"
COLOR = {"target": "#1a7f37", "resistance": "#0969da", "support": "#59636e",
         "breakdown": "#cf222e", "short_target": "#cf222e"}
PLAIN = {"target": "target", "resistance": "resistance", "support": "support",
         "breakdown": "close below turns bearish", "short_target": "short target"}
W, HEAD, ZONE, ROW, GAP = 780, 40, 26, 25, 12     # px: width, title, zone title, row, zone gap
NOTE_CHARS = 78                                   # fits right of the price column
MERGE = 0.0015                                    # same-kind prices this close share a row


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


def merge_close(rungs):
    """Rows high to low: neighbours of one kind within MERGE become one "low–high" row."""
    rows = []
    for r in rungs:
        note = " ".join(str(r.get("note") or PLAIN[r["kind"]]).split())
        last = rows[-1] if rows else None
        if (last and last["kind"] == r["kind"] != "resistance"
                and last["high"] - r["level"] <= MERGE * last["high"]):
            last["low"] = r["level"]
            if note.lower() not in last["note"].lower():
                last["note"] = (note if last["note"].lower() in note.lower()
                                else f"{last['note']}; {note}")
        else:
            rows.append({"kind": r["kind"], "low": r["level"], "high": r["level"], "note": note})
    return rows


def zones(rungs):
    """[(title, colour, rows high to low)], split at the nearest cap, or without one at
    the highest support. Downside targets are the short targets under every support."""
    caps = [r["level"] for r in rungs if r["kind"] == "resistance"]
    floors = [r["level"] for r in rungs if r["kind"] in ("support", "breakdown")]
    key = min(caps) if caps else None
    # caps above the nearest one are where a breakout goes next
    rungs = [dict(r, kind="target") if r["kind"] == "resistance" and r["level"] > key else r
             for r in sorted(rungs, key=lambda r: -r["level"])]
    split = key if caps else max(floors, default=None)
    if split is None:
        split = max((r["level"] for r in rungs if r["kind"] == "short_target"), default=0)
    lowest = min((f for f in floors if f <= split), default=split)
    out = [("Upside" if key is None else f"Above {fmt(key)}", COLOR["target"], []),
           ("Key level", COLOR["resistance"], []),
           ("Support", COLOR["support"], []),
           ("Downside targets", COLOR["short_target"], [])]
    for r in rungs:
        if r["level"] == key:
            n = 1
        elif r["level"] > split:
            n = 0
        else:
            n = 3 if r["kind"] == "short_target" and r["level"] <= lowest else 2
        out[n][2].append(r)
    return [(title, color, merge_close(rows)) for title, color, rows in out if rows]


def draw_ladder(ticker, rungs, dest):
    """Price levels as evenly spaced rows, high to low, grouped by what price has to do."""
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib.figure import Figure

    groups = zones(rungs)
    height = HEAD + sum(ZONE + ROW * len(rows) + GAP for _, _, rows in groups)
    fig = Figure(figsize=(W / 100, height / 100), dpi=200, facecolor="white")
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, W)
    ax.set_ylim(height, 0)
    ax.axis("off")
    px = 72 / 100                              # 1 mock px in points

    def text(x, y, words, size, color="#1f2328", bold=False, ha="left"):
        ax.text(x, y, words, fontsize=size * px, color=color, ha=ha, va="center",
                fontweight="bold" if bold else "normal", parse_math=False)

    who = list(dict.fromkeys(f"{r['item']['who']}, {r['item']['date']}" for r in rungs))
    text(16, HEAD / 2, f"{ticker} · {'; '.join(who)}", 15, bold=True)
    y = HEAD
    for title, color, rows in groups:
        end = y + ZONE + ROW * len(rows)
        ax.fill_between([16, 20], y, end, color=color, linewidth=0)
        text(32, y + ZONE / 2, title, 12, color, bold=True)
        y += ZONE
        for r in rows:
            ax.plot([32, W - 16], [y, y], color="#d8dee4", linewidth=0.6 * px)
            price = fmt(r["low"]) + (f"–{fmt(r['high'])}" if r["high"] > r["low"] else "")
            text(152, y + ROW / 2, price, 14, COLOR[r["kind"]], bold=True, ha="right")
            note = r["note"][:1].upper() + r["note"][1:]
            if len(note) > NOTE_CHARS:
                note = note[:NOTE_CHARS - 1].rsplit(" ", 1)[0] + "…"
            text(170, y + ROW / 2, note, 13, bold=r["kind"] == "resistance")
            y += ROW
        y += GAP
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
