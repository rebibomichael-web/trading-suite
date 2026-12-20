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

from digest_levels import cell, fmt, numbers_ok
from rec.rec_extract import extract_one, level_in_source, source_numbers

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


def append_raw(rows, path=STORE):
    """D8: the extractor's rows exactly as returned. Never rewrites a line."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    log(f"appended {len(rows)} raw row(s), {sum(len(r['recs']) for r in rows)} call(s) to {path}")


def guard_call(rec, item):
    """D2 for one call. Returns (cells, dropped). cells is None when the call had
    levels or a trigger and none survived."""
    nums = source_numbers(item["raw"])
    dropped = []

    def levels(values):
        ok = []
        for v in values:
            (ok if level_in_source(float(v), nums) else dropped).append(v)
        return ok

    def text(value):
        if value and not numbers_ok(value, nums):
            dropped.append(value)
            return ""
        return value or ""

    entry = levels((rec.get("entry") or {}).get("levels") or [])
    all_targets = [t["level"] for t in rec.get("targets") or []]
    targets = levels(all_targets)
    stops = [s for s in rec.get("stops") or [] if levels([s["level"]])]
    trigger = text(rec.get("conditional_trigger"))
    if entry and not set(map(float, entry)) & source_numbers(trigger):
        trigger = " · ".join(filter(None, ["–".join(fmt(v) for v in entry), trigger]))
    if not (trigger or targets or stops):
        return None, dropped
    call = str(rec["direction"]).capitalize()
    if rec["direction"] == "conditional":
        # the extractor gives no side for these; the speaker's own words do
        quote = re.sub(r"\s+", " ", rec.get("stance_quote") or "").strip()
        if quote and len(quote) <= 120 and numbers_ok(quote, nums):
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
    }, dropped


def render_calls(rows, items, clean):
    out, n_dropped = [], 0
    for row, item in zip(rows, items):
        who = item["who"] + (" (X)" if item["kind"] == "x" else "")
        speaker = row.get("presenter")
        if speaker and speaker.lower() in item["summary"].lower() and speaker not in who:
            who += f" ({speaker})"
        for rec in row["recs"]:
            cells, dropped = guard_call(rec, item)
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
