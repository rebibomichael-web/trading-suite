#!/usr/bin/env python3
"""Today's new calls for the v2 digest (D4) and the raw call store (D8).

Extraction is scripts/rec/rec_extract.py unchanged, fed the per-video summary,
which is the input its G1-v2 audit passed on (97.7%). Every level is then checked
again against the raw transcript or post (D2). Nothing here scores or ranks.
"""
import json
import os
import re
import threading
import time

from digest_guard import text_tiers, tier
from digest_levels import cell, fmt, symbol_of
from rec.rec_extract import extract_one, source_numbers

STORE = os.path.join("ledger", "rec_calls.jsonl")   # append-only, one row per source
WORKERS = 4              # model calls at once
DEADLINE_S = 420         # the job has 30 minutes in all; a section gets at most this
STOP_WORDS = {"close_below": "Close below ", "close_above": "Close above ",
              "multi_week_close": "Multi-week close at "}


def log(msg):
    print(f"digest v2 calls: {msg}")


def run_parallel(jobs, seconds, workers=WORKERS):
    """{name: fn} -> {name: result or the Exception}. Daemon threads on purpose: a
    hung model call must not hold up the digest, nor the process at exit."""
    out, slots = {}, threading.Semaphore(workers)

    def go(name, fn):
        with slots:
            try:
                out[name] = fn()
            except Exception as e:
                out[name] = e

    threads = [threading.Thread(target=go, args=j, daemon=True) for j in jobs.items()]
    end = time.monotonic() + seconds
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0, end - time.monotonic()))
    return {name: out.get(name, TimeoutError(f"no answer in {seconds:g}s")) for name in jobs}


def extract_rows(items, ask, seconds=DEADLINE_S):
    """One extractor row per item, in item order. Raises if every source failed."""
    def one(it):
        return extract_one(
            {"video_id": it["id"], "channel": it["who"], "title": it["title"],
             "published": it.get("published") or it["date"],
             "source": "summary" if it["kind"] == "video" else "x_post",
             "text": it["summary"] if it["kind"] == "video" else it["raw"]},
            lambda prompt: ask(prompt, ""))
    done = run_parallel({i: (lambda it=it: one(it)) for i, it in enumerate(items)}, seconds)
    rows = [r if isinstance(r, dict) else
            {"video_id": it["id"], "channel": it["who"], "recs": [], "rejects": [],
             "llm_error": repr(r)}
            for it, r in ((items[i], done[i]) for i in done)]
    for r in rows:
        if r["llm_error"]:
            log(f"{r['channel']} / {r['video_id']}: {r['llm_error']}")
        for j in r["rejects"]:
            log(f"extractor rejected {r['channel']} {j['ticker']}: {j['detail']}")
    if rows and all(r["llm_error"] for r in rows):
        raise RuntimeError("extractor failed on every source")
    return rows


def rec_levels(rec):
    """(role, level) for every level the extractor put in a call."""
    return ([("entry", v) for v in (rec.get("entry") or {}).get("levels") or []]
            + [("target", t["level"]) for t in rec.get("targets") or []]
            + [("stop", s["level"]) for s in rec.get("stops") or []])


def ticker_of(rec):
    return symbol_of(rec.get("ticker") or rec.get("unresolved_name"))


def call_anchors(rows, items):
    """{ticker: its verbatim levels across today's calls}, the tier-2 anchors."""
    out = {}
    for row, item in zip(rows, items):
        for rec in row["recs"]:
            out.setdefault(ticker_of(rec), set()).update(
                v for _, v in rec_levels(rec) if tier(v, item["raw"], ()) == "verbatim")
    return out


def level_checks(row, item, anchors):
    """The guard's verdict per level, stored beside the untouched recs. strict is the
    verbatim verdict; decimal_restored marks a tier-2 acceptance."""
    out = []
    for i, rec in enumerate(row["recs"]):
        for role, v in rec_levels(rec):
            t = tier(v, item["raw"], anchors.get(ticker_of(rec)))
            out.append({"rec": i, "role": role, "level": v, "strict": t == "verbatim",
                        "decimal_restored": t == "digits"})
    return out


def append_raw(rows, items, day, path=STORE):
    """D8: one line per (day, source), the extractor's row as returned plus digest_day
    and level_checks. Never rewrites a line and never adds a second one for a source. A
    source the extractor failed on is not stored, so a re-run can still add it."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    have = set()
    if os.path.exists(path):
        with open(path) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                have.add((r.get("digest_day"), r.get("video_id")))
    anchors = call_anchors(rows, items)
    added = calls = 0
    with open(path, "a") as fh:
        for row, item in zip(rows, items):
            key = (day, row["video_id"])
            if row["llm_error"] or key in have:
                log(f"not stored, {'extractor error' if row['llm_error'] else 'already there'}: {key}")
                continue
            have.add(key)
            fh.write(json.dumps(dict(row, digest_day=day, level_checks=level_checks(
                row, item, anchors))) + "\n")
            added, calls = added + 1, calls + len(row["recs"])
    log(f"appended {added} raw row(s), {calls} call(s) to {path}")


def guard_call(rec, item, anchors=()):
    """D2 for one call. Returns (cells, dropped, restored). cells is None when the call
    had levels or a trigger and none survived. anchors = the ticker's verbatim levels."""
    raw = item["raw"]
    dropped, restored = [], set()

    def levels(values):
        ok = []
        for v in values:
            t = tier(v, raw, anchors)
            (ok if t else dropped).append(v)
            if t == "digits":
                restored.add(v)
        return ok

    def text_ok(value):
        tiers = text_tiers(value, raw, anchors)
        if None in tiers.values():
            return False
        restored.update(n for n, t in tiers.items() if t == "digits")
        return True

    def text(value):
        if value and not text_ok(value):
            dropped.append(value)
            return ""
        return value or ""

    entry = levels((rec.get("entry") or {}).get("levels") or [])
    all_targets = [t["level"] for t in rec.get("targets") or []]
    targets = levels(all_targets)
    stops = [s for s in rec.get("stops") or [] if levels([s["level"]])]
    trigger = text(rec.get("conditional_trigger"))
    if entry and not set(map(float, entry)) & source_numbers(trigger):
        # only a stated zone is a range; otherwise these are separate entries
        joint = "–" if rec["entry"].get("type") == "zone" else " / "
        trigger = " · ".join(filter(None, [joint.join(fmt(v) for v in entry), trigger]))
    if not (trigger or targets or stops):
        return None, dropped, restored
    call = str(rec["direction"]).capitalize()
    if rec["direction"] == "conditional":
        # the extractor gives no side for these; the speaker's own words do
        quote = re.sub(r"\s+", " ", rec.get("stance_quote") or "").strip()
        if quote and len(quote) <= 120 and text_ok(quote):
            call += f": “{quote}”"
    # a horizon speaks about the targets as a set: with one of them dropped it would
    # attach to the wrong price
    horizon = (text((rec.get("horizon") or {}).get("text"))
               if len(targets) == len(all_targets) else "")
    return {
        "ticker": rec.get("ticker") or rec.get("unresolved_name"),
        "call": call, "trigger": trigger,
        "target": " → ".join(fmt(v) for v in targets),
        "stop": ", ".join(STOP_WORDS.get(s["type"], "") + fmt(s["level"]) for s in stops),
        "horizon": horizon,
    }, dropped, restored


def render_calls(rows, items, clean):
    out, n_dropped = [], 0
    anchors = call_anchors(rows, items)
    for row, item in zip(rows, items):
        who = item["who"] + (" (X)" if item["kind"] == "x" else "")
        speaker = row.get("presenter")
        if speaker and speaker.lower() in item["summary"].lower() and speaker not in who:
            who += f" ({speaker})"
        for rec in row["recs"]:
            cells, dropped, restored = guard_call(rec, item, anchors[ticker_of(rec)])
            if restored:
                log(f"tier 2 accepted {item['who']} {ticker_of(rec)}: "
                    + ", ".join(fmt(v) for v in sorted(restored)))
            n_dropped += len(dropped)
            for d in dropped:
                log(f"source guard dropped {item['who']} {rec.get('ticker')}: {d!r}")
            if cells is None:
                log(f"call not shown, nothing verified: {item['who']} "
                    f"{rec.get('ticker')} {rec['direction']}")
                continue
            out.append([who] + [cells[k] for k in
                                ("ticker", "call", "trigger", "target", "stop", "horizon")])
    log(f"{len(out)} call(s) shown, {n_dropped} level(s)/field(s) dropped by the source guard")
    failed = sum(1 for r in rows if r["llm_error"])
    note = f"\n\n*{failed} of {len(rows)} sources could not be checked for calls today*" if failed else ""
    if not out:
        return "No new calls with a verified level or trigger today." + note
    return "\n".join(
        ["| Who | Ticker | Call | Trigger | Target | Flip / stop | Horizon |",
         "|---|---|---|---|---|---|---|"]
        + ["| " + " | ".join(cell(clean(c)) if c else "—" for c in r) + " |" for r in out]) + note
