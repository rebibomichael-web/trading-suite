#!/usr/bin/env python3
"""YouTube digest v2 layout (stage 1), used when DIGEST_FORMAT=v2.

Grouped by ticker, each fact once. Input is what the old path already makes: one
summary per video (and per X account) plus its raw text. Criteria D1-D9:
swing_project/docs/findings/YT_DIGEST_V2_CRITERIA_20261220.md

An item is a dict:
    kind     "video" | "x"
    id       video id / X handle
    who      channel name, or the X author's name
    title, url, date ("Dec 18")
    summary  our plain-language summary (what Claude reads)
    raw      transcript / post text, or "" (what the source guard reads)
"""
import json
import os
import re
import urllib.parse

import digest_calls as C
import digest_levels as L
import digest_prices as P
from digest_scope import IN_SCOPE
from digest_guard import text_tiers
from rec.rec_extract import parse_llm_json, source_numbers
from x_posts import escape_for_issue

V2_MARKER = "<!-- digest:v2 -->"
LABELS = ("Setup", "Thesis", "Next catalyst")
INDEX_WORDS = 35                     # a longer index paragraph is asked for again
INDEX_TITLE = "SPY / QQQ"
INDEX_SYMBOLS = ["SPY", "QQQ"]
REPO = os.environ.get("GITHUB_REPOSITORY", "rebibomichael-web/trading-suite")

ASSEMBLE_PROMPT = """Below are today's summaries from the investor channels I follow, one block
per source, each headed [S1], [S2]... Regroup them BY TICKER for a one-page brief.
Return ONLY a JSON object, no prose around it:

{
  "tickers": [{"ticker": "TSLA", "state": "range-bound",
               "bullets": [{"label": "Setup", "text": "...", "source": "S1"}]}],
  "index":   {"state": "wait for confirmation",
              "bullets": [{"label": "Setup", "text": "...", "source": "S2"}]},
  "stories": [{"name": "SpaceX", "text": "...", "source": "S1"}]
}

RULES
1. tickers: one entry per single stock or coin for which a source states PRICE LEVELS.
   Labels, in this order, each AT MOST ONCE per ticker: "Setup" (the range and the closes
   that decide it, from the source with the most precise levels), "Thesis" (why it moves or
   is stuck; another source's looser price view goes here), "Next catalyst" (the next dated
   event and what each side expects). Leave out a label nobody supports.
2. index: SPY, QQQ, the S&P 500, the Nasdaq or the broad market in ONE "Setup" bullet of one
   or two short plain sentences, UNDER 30 WORDS in all: which way it leans, the one level
   that keeps it going and the one level that breaks it. SPY first, QQQ only if there is
   room. Leave the other levels out, everywhere. null if none.
3. stories: every other ticker or theme, one entry each, one or two short sentences. A
   ticker with no stated price levels goes here, never in tickers. Under 45 words.
4. EACH FACT ONCE in the whole brief. Do not repeat a number with its claim in a second
   bullet or story. If a fact fits two places, put it in the first one.
5. Use only facts and numbers in the summaries, written with the same digits. Do not
   compute, round or infer. Attribute a named person's view to that person. Never join two
   separate claims so that one takes on the other's condition or conclusion.
6. state: at most 3 words, plain. text: plain sentences, no markdown, no label prefix, no
   channel name (the source tag is added for you). Keep bullets under 45 words. Cover the
   facts that matter to an investor, not everything.
7. source: the single [S#] the text comes from.
"""


def log(msg):
    print(f"digest v2: {msg}")


def clean(text):
    """One line of model or source text, safe for a GitHub issue."""
    text = re.sub(r"\s+", " ", str(text or "")).replace("`", "").strip()
    return escape_for_issue(text)


def link(label, url):
    label = clean(label).replace("[", "(").replace("]", ")")
    return f"[{label}]({url})" if url else label


def post_title(text):
    """First words of a post, without links, as its Sources label."""
    flat = " ".join(re.sub(r"https?://\S+", "", text).split())
    return flat if len(flat) <= 70 else flat[:70].rsplit(" ", 1)[0] + "…"


def who(item):
    return item["who"] + (" on X" if item["kind"] == "x" else "")


def material(items):
    return "\n\n---\n\n".join(
        f"[S{i}] {who(it)}: {it['title']} ({it['date']})\n{it['summary']}"
        for i, it in enumerate(items, 1))


def source_item(items, sid):
    m = re.fullmatch(r"\[?S(\d+)\]?", str(sid or "").strip())
    n = int(m.group(1)) if m else 0
    return items[n - 1] if 1 <= n <= len(items) else None


# ── assembly (prose) ────────────────────────────────────────────────────────

def _texts(plan):
    """Every (container, entry) holding prose, in reading order."""
    for block in plan["tickers"] + ([plan["index"]] if plan["index"] else []):
        for b in block["bullets"]:
            yield block["bullets"], b
    for s in plan["stories"]:
        yield plan["stories"], s


def normalize_plan(raw, items):
    """Force the model's JSON into the expected shape; drop what does not fit."""
    if not isinstance(raw, dict):
        raise ValueError("assembly returned no JSON object")

    def bullets(block):
        out = []
        for b in (block or {}).get("bullets") or []:
            if (isinstance(b, dict) and b.get("label") in LABELS and b.get("text")
                    and source_item(items, b.get("source"))):
                out.append(dict(b))
        return sorted(out, key=lambda b: LABELS.index(b["label"]))

    def state(block):
        words = str((block or {}).get("state") or "").split()
        return " ".join(words) if len(words) <= 3 else ""

    tickers = []
    for t in raw.get("tickers") or []:
        if isinstance(t, dict) and t.get("ticker") and bullets(t):
            tickers.append({"ticker": L.symbol_of(t["ticker"]),
                            "state": state(t), "bullets": bullets(t)})
    idx = raw.get("index")
    idx = {"state": state(idx), "bullets": bullets(idx)[:1]} if isinstance(idx, dict) else None
    stories = [dict(s) for s in raw.get("stories") or []
               if isinstance(s, dict) and s.get("name") and s.get("text")
               and source_item(items, s.get("source"))]
    plan = {"tickers": tickers, "index": idx if idx and idx["bullets"] else None,
            "stories": stories}
    if not any(True for _ in _texts(plan)):
        raise ValueError("assembly returned no usable section")
    return plan


def claim_numbers(text):
    """Numbers worth saying once. "S&P 500" is a name; a year or a small whole
    number (counts, "3 to 5 weeks") repeats innocently."""
    nums = source_numbers(re.sub(r"S&P 500", "", text))
    return {n for n in nums if n != int(n) or (n >= 100 and not 1990 <= n <= 2100)}


def plan_problems(plan, items):
    """(repeats, invented). repeats: a number named in two different prose lines,
    which is how a fact said twice shows up (D1). invented: entries with a number
    that is not in the summary they cite."""
    seen, repeats, invented = {}, [], []
    for _, entry in _texts(plan):
        nums = source_numbers(entry["text"])
        known = source_numbers(source_item(items, entry["source"])["summary"])
        if nums - known:
            invented.append((entry, sorted(nums - known)))
        for n in claim_numbers(entry["text"]):
            if n in seen:
                repeats.append((n, seen[n], entry["text"]))
            seen.setdefault(n, entry["text"])
    return repeats, invented


def index_words(plan):
    return sum(len(b["text"].split()) for b in (plan["index"] or {"bullets": []})["bullets"])


def assemble(items, ask):
    """Ticker-grouped prose. One retry when a fact repeats or a number is not in
    the summaries; after that an entry with an unsupported number is dropped."""
    body = material(items)
    plan = normalize_plan(parse_llm_json(ask(ASSEMBLE_PROMPT, body)), items)
    repeats, invented = plan_problems(plan, items)
    if repeats or invented or index_words(plan) > INDEX_WORDS:
        notes = [f"- {n:g} appears in both: \"{a}\" AND \"{b}\". Keep it in one."
                 for n, a, b in repeats]
        notes += [f"- {nums} not in the cited source: \"{e['text']}\"" for e, nums in invented]
        if index_words(plan) > INDEX_WORDS:
            notes.append(f"- the index text has {index_words(plan)} words. Cut it to under 30.")
        log(f"assembly retry: {len(repeats)} repeated, {len(invented)} unsupported, "
            f"{index_words(plan)} words on the index")
        try:
            again = normalize_plan(parse_llm_json(ask(
                ASSEMBLE_PROMPT + "\nYour previous answer was:\n" + json.dumps(plan)
                + "\nFix ONLY these problems and return the full JSON again:\n"
                + "\n".join(notes), body)), items)
            r2, i2 = plan_problems(again, items)
            if len(r2) + len(i2) <= len(repeats) + len(invented):
                plan, repeats, invented = again, r2, i2
        except Exception as e:
            log(f"assembly retry failed ({e!r}); keeping the first answer")
    for container, entry in [(c, e) for c, e in _texts(plan)]:
        if any(entry is e for e, _ in invented):
            container.remove(entry)
            log(f"dropped prose with an unsupported number: {entry['text']!r}")
    plan["tickers"] = [t for t in plan["tickers"] if t["bullets"]]
    if plan["index"] and not plan["index"]["bullets"]:
        plan["index"] = None
    log(f"assembly: {len(plan['tickers'])} ticker section(s), index="
        f"{bool(plan['index'])}, {len(plan['stories'])} stories, "
        f"{len(repeats)} number(s) still in two lines")
    return plan


def measure_bullets(plan, items, levels):
    """D2c, measurement only: numbers in prose bullets that fail the tiered guard.
    Logged, never acted on. Returns [(section, number, bullet text)]."""
    blocks = [(t["ticker"], t) for t in plan["tickers"]]
    if plan["index"]:
        blocks.append((INDEX_TITLE, plan["index"]))
    failed, total = [], 0
    for name, block in blocks:
        anchors = {v for lv in levels for v in lv["anchors"]
                   if (lv["index"] if name == INDEX_TITLE else lv["symbol"] == name)}
        for b in block["bullets"]:
            tiers = text_tiers(b["text"], source_item(items, b["source"])["raw"], anchors)
            total += len(tiers)
            failed += [(name, n, b["text"]) for n, t in tiers.items() if t is None]
    log(f"D2c (measure only): {len(failed)} of {total} numbers in bullets fail the guard")
    for name, n, text in failed:
        log(f"  D2c {name} {n:g}: {text!r}")
    return failed


# ── rendering ───────────────────────────────────────────────────────────────

def heading(name, state, tags=()):
    """tags: [(symbol, price tag)]; the symbol is named when the section has several."""
    named = " / " in name
    prices = "".join(f" · {sym} {t}" if named else f" · {t}" for sym, t in tags)
    return f"## {clean(name)}{prices}" + (f" · {clean(state)}" if state else "")


def render_bullets(bullets, items):
    return "\n".join(
        f"- **{b['label']}:** {clean(b['text'])} `{who(source_item(items, b['source']))}`"
        for b in bullets)


def render_index(bullets, items):
    """The index view as one plain paragraph: no label, no levels table."""
    b = bullets[0]
    return f"{clean(b['text'])} `{who(source_item(items, b['source']))}`"


def chart_image(ticker, path):
    """The repo is public, so the raw URL renders for everyone, as the mp3 link does."""
    return f"![{clean(ticker)} price levels](https://raw.githubusercontent.com/{REPO}/main/{path})"


def top_line(items, day, x_unavailable):
    """Line 1. digest_day.issue_body prepends the Listen link once the mp3 exists."""
    videos = sum(1 for it in items if it["kind"] == "video")
    posts = sum(len(it.get("posts") or [1]) for it in items if it["kind"] == "x")
    ask = (f"https://github.com/{REPO}/issues/new"
           f"?title={urllib.parse.quote(f'Q: YouTube digest {day}')}"
           f"&body={urllib.parse.quote(f'@claude Regarding the {day} YouTube digest:' + chr(10) * 2)}")
    return " · ".join([
        f"{videos} video" + ("" if videos == 1 else "s"),
        "X posts unavailable" if x_unavailable else f"{posts} X post" + ("" if posts == 1 else "s"),
        "by ticker, each fact once",
        f"[Ask Claude about today]({ask})"])


def story_symbols(story, items):
    it = source_item(items, story["source"])
    return P.resolve(story["name"], f"{it['summary']}\n{it['raw']}")


def render_stories(stories, items, prices):
    """A ticker's price follows the name of the first story about it."""
    lines = []
    for s in stories:
        it = source_item(items, s["source"])
        symbols = story_symbols(s, items)
        if not symbols:
            prices.unnamed.append(s["name"])
        name, tags = clean(s["name"]), prices.take(symbols)
        if len(symbols) > 1:
            price = "".join(f" · {sym} {t}" for sym, t in tags)
        else:
            price = "".join(f" · {t}" for _, t in tags)
            if tags and not re.search(rf"\b{re.escape(symbols[0])}\b", name):
                name += f" ({symbols[0]})"
        lines.append(f"**{name}**{price} — {clean(s['text'])} {link(who(it), it['url'])}")
    return "## Stories\n\n" + "\n\n".join(lines)


def render_sources(items):
    lines = []
    for it in items:
        if it["kind"] == "x":
            for p in it.get("posts") or []:
                lines.append(f"- {link(p['title'], p['url'])} · {clean(who(it))} · {p['date']}")
        else:
            note = f" · *{it['note']}*" if it.get("note") else ""
            lines.append(f"- {link(it['title'], it['url'])} · {clean(it['who'])} · {it['date']}{note}")
    return "## Sources\n\n" + "\n".join(lines)


def render_health(health):
    """D7. health = {"total", "fetched", "errors", "queued", "missing", "stale",
    "table"}. One collapsed line when healthy, the full table only when not.
    The roster markers keep all of it out of the narration."""
    ok = (health["fetched"] == health["total"]
          and not (health["errors"] or health["missing"] or health["stale"]))
    line = (f"Channel health · {health['fetched']}/{health['total']} fetched · "
            f"{health['errors']} errors · {health['queued']} videos queued")
    if ok:
        body = f"<details><summary>{line}</summary>\n\nAll channels fetched, no missing videos.\n\n</details>"
    else:
        line += f" · {health['missing']} missing · {health['stale']} stale"
        body = f"<details open><summary>{line}</summary>\n\n{health['table']}\n\n</details>"
    return f"<!-- roster -->\n{body}\n<!-- /roster -->"


def unavailable(what):
    return f"*{what} unavailable today*"


def safe(what, fn):
    """D5: a section that throws becomes one line; the digest goes on."""
    try:
        return fn()
    except Exception as e:
        log(f"{what} FAILED, replaced by one line: {e!r}")
        return unavailable(what)


def narrow(plan):
    """Display only: a ticker outside the scope becomes one Stories line."""
    out = [t for t in plan["tickers"] if t["ticker"] not in IN_SCOPE]
    plan["tickers"] = [t for t in plan["tickers"] if t["ticker"] in IN_SCOPE]
    for t in out:
        b = next((b for b in t["bullets"] if b["label"] == "Thesis"), t["bullets"][0])
        plan["stories"].append({"name": t["ticker"], "text": b["text"], "source": b["source"]})
    if out:
        log(f"scope: {len(out)} ticker(s) moved to Stories")


def fetch_prices(plan, extra, items, day):
    """Prices for what the issue names, and nothing else. Never costs the digest."""
    names = [t["ticker"] for t in plan["tickers"]] + list(extra)
    symbols = [s for n in names for s in P.resolve(n)]
    if plan["index"]:
        symbols += INDEX_SYMBOLS
    for s in plan["stories"]:
        symbols += story_symbols(s, items)
    try:
        prices = P.Prices(symbols, day)
    except Exception as e:
        log(f"prices FAILED, none shown: {e!r}")
        prices = P.Prices()
        prices.failed = {s: "price step failed" for s in symbols}
    prices.unnamed += [n for n in names if not P.resolve(n)]
    return prices


def build(items, ask, day, health, x_unavailable=False, store=C.STORE, root=".",
          seconds=C.DEADLINE_S, trace=None):
    """The whole v2 digest as markdown. Raises only if the prose itself cannot be
    assembled; the caller then posts the old format."""
    got = C.run_parallel({
        "prose": lambda: assemble(items, ask),
        "levels": lambda: L.extract_levels(items, ask, seconds - 5, trace),
        "calls": lambda: C.extract_rows(items, ask, seconds - 5),
    }, seconds)
    plan, levels, rows = got["prose"], got["levels"], got["calls"]
    if isinstance(plan, Exception):
        raise plan

    def need(value):
        if isinstance(value, Exception):
            raise value
        return value

    if not isinstance(levels, Exception):
        safe("bullet measurement", lambda: measure_bullets(plan, items, levels))

    narrow(plan)
    charts = safe("chart selection", lambda: L.chart_levels(need(levels)))

    def chart(ticker):
        if isinstance(charts, str):            # the levels step failed
            raise RuntimeError("no levels")
        rungs = charts.get(ticker)
        return chart_image(ticker, L.save_chart(ticker, rungs, day, root)) if rungs else ""

    def store_raw():
        C.append_raw(rows, items, day, store)
        return ""

    if isinstance(rows, Exception):
        log(f"calls FAILED, nothing stored today: {rows!r}")
    else:
        safe("raw call store", store_raw)
    # the chart follows from the verified levels alone, so a ticker the prose left out
    # still gets its own
    chart_only = sorted(set(charts) & IN_SCOPE - {t["ticker"] for t in plan["tickers"]}
                        if isinstance(charts, dict) else ())
    prices = fetch_prices(plan, chart_only, items, day)

    def priced(name, state, symbols=None):
        return heading(name, state, prices.take(P.resolve(name) if symbols is None else symbols))

    parts = [V2_MARKER, top_line(items, day, x_unavailable)]
    for t in plan["tickers"]:
        parts += [priced(t["ticker"], t["state"]), render_bullets(t["bullets"], items),
                  safe("chart", lambda: chart(t["ticker"]))]
    for ticker in chart_only:
        parts += [priced(ticker, ""), safe("chart", lambda: chart(ticker))]
    if plan["index"]:
        parts += [priced(INDEX_TITLE, plan["index"]["state"], INDEX_SYMBOLS),
                  render_index(plan["index"]["bullets"], items)]
    # the calls table is not shown until stage 2 fixes its extractor; every call is still
    # stored above
    if plan["stories"]:
        parts.append(render_stories(plan["stories"], items, prices))
    prices.report()
    parts.append(render_sources(items))
    if health:
        parts.append(safe("channel health", lambda: render_health(health)))
    return "\n\n".join(p for p in parts if p) + "\n"
