#!/usr/bin/env python3
"""Price levels for the v2 digest: extraction, the source guard (D2), and the
per-ticker ladder image (D3). Same item dicts as digest_v2.py.

The guard (digest_guard.py) runs against the RAW transcript or post. Our own summary and the video title do not count as source.
"""
import os
import re

from digest_guard import digit_tokens, text_tiers, tier, whole_token
from rec.rec_extract import parse_llm_json

KINDS = ("target", "resistance", "support", "breakdown", "short_target")
INDEX_NAMES = {"SPY": "SPY", "QQQ": "QQQ", "S&P": "S&P 500", "S&P 500": "S&P 500",
               "SPX": "S&P 500", "NASDAQ": "Nasdaq", "NDX": "Nasdaq", "IWM": "IWM",
               "DIA": "DIA", "DOW": "Dow"}

LEVELS_PROMPT = """Below are today's summaries from investor channels, one block per source,
each headed [S1], [S2]... List every PRICE LEVEL a source states as a place where something
happens. Return ONLY a JSON object, no prose around it:

{"levels": [{"symbol": "TSLA", "kind": "resistance", "level": 376.79, "high": null,
             "note": "failed twice this week", "source": "S1"}]}

kind:
  target        an upside objective, or a level that opens higher objectives
  resistance    the nearest cap above today's price, one per symbol; caps further up are targets
  support       may hold price on the way down
  breakdown     a close below it turns the speaker bearish
  short_target  a downside objective
RULES
1. One entry per symbol and level. If a level plays two parts, pick the one that matters
   most at today's price and put the other in the note.
2. symbol: the exchange ticker. For indexes use exactly QQQ, SPY or S&P 500, whichever the
   source names.
3. level (and high, the top of a stated range such as 717-725): the same digits as the
   summary. Skip vague zones ("the 340s", "the 550s", "about 400"). Never compute or round.
4. note: what happens there, at most 10 words, no channel name. For an index say what the
   speaker does there. Keep a condition as a condition ("if it closes above 376.79").
5. Skip price history, fund sizes, percentages, coin counts and anything not a price level.
"""


def log(msg):
    print(f"digest v2 levels: {msg}")


def symbol_of(name):
    sym = str(name or "").upper().lstrip("$")
    return INDEX_NAMES.get(sym, sym)


def well_formed(lv, item):
    values = [v for v in (lv.get("level"), lv.get("high")) if v is not None]
    if item is None or lv.get("kind") not in KINDS or not lv.get("symbol"):
        return "malformed"
    if lv.get("level") is None or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) for v in values):
        return "level is not a number"
    return ""


def guard_levels(levels, resolve):
    """D2. Returns (kept, dropped). dropped = [(level dict, reason)]. A kept level
    carries verified="verbatim"|"digits". A note with an unverified number loses the
    note, not the level."""
    kept, dropped, seen, good, anchors = [], [], set(), [], {}
    for lv in levels:
        item = resolve(lv.get("source"))
        problem = well_formed(lv, item)
        if problem:
            dropped.append((lv, problem))
            continue
        values = [v for v in (lv["level"], lv.get("high")) if v is not None]
        sym = symbol_of(lv["symbol"])
        good.append((lv, item, sym, values))
        anchors.setdefault(sym, set()).update(
            v for v in values if tier(v, item["raw"], ()) == "verbatim")
    for lv, item, sym, values in good:
        near = anchors[sym]
        tiers = [tier(v, item["raw"], near) for v in values]
        if None in tiers:
            why = "not in transcript/post" if item["raw"] else "no transcript to check"
            if any(whole_token(t, item["raw"]) for v in values for t in digit_tokens(v)):
                why += " (digits found, but no verbatim level of this ticker within 0.5x-2x)"
            dropped.append((lv, why))
            continue
        lv = dict(lv, symbol=sym, index=sym in INDEX_NAMES.values(), item=item,
                  verified="digits" if "digits" in tiers else "verbatim",
                  anchors=near)
        if None in text_tiers(lv.get("note"), item["raw"], near).values():
            log(f"note dropped, unverified number: {sym} {lv['level']:g} {lv['note']!r}")
            lv["note"] = ""
        key = (sym, lv["level"], lv.get("high"), item["id"])
        if key not in seen:
            seen.add(key)
            kept.append(lv)
    return kept, dropped


def extract_levels(body, resolve, ask):
    """body = the [S#] blocks; resolve(source id) -> item. Raises on a bad reply."""
    raw = parse_llm_json(ask(LEVELS_PROMPT, body))
    if not isinstance(raw, dict) or not isinstance(raw.get("levels"), list):
        raise ValueError("levels reply is not the expected JSON")
    kept, dropped = guard_levels([x for x in raw["levels"] if isinstance(x, dict)], resolve)
    n2 = sum(lv["verified"] == "digits" for lv in kept)
    log(f"{len(kept)} verified ({len(kept) - n2} verbatim, {n2} digits), "
        f"{len(dropped)} dropped by the source guard")
    for lv in kept:
        if lv["verified"] == "verbatim":
            log(f"  tier 1 verified {lv['symbol']} {span(lv)} ({lv['kind']}), {lv['item']['who']}")
        else:
            log(f"  tier 2 accepted {lv['symbol']} {span(lv)} ({lv['kind']}), {lv['item']['who']}")
    for lv, why in dropped:
        log(f"  dropped {lv.get('symbol')} {lv.get('level')} ({lv.get('kind')}): {why}")
    return kept


def fmt(v):
    return f"{v:,.2f}".removesuffix(".00")


def span(lv):
    return fmt(lv["level"]) + (f"–{fmt(lv['high'])}" if lv.get("high") else "")


def cell(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().replace("|", "\\|") or "—"


def render_index_table(levels, clean):
    rows = [lv for lv in levels if lv["index"]]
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
