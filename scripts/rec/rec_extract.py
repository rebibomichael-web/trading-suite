#!/usr/bin/env python3
"""
rec_extract.py — LLM rec extraction with a SOURCE-VERIFICATION GUARD.

SCOPE      Replace the regex extractor that failed G1 at 57.5% (2026-09-17).
           One Claude call per video → structured rec events. Every emitted
           level, quote and ticker is mechanically verified against the source
           text before it is accepted; anything unverifiable is REJECTED and
           logged, never silently kept. Plumbing-agnostic: input is JSONL, the
           LLM call is injectable, output is an append-only JSONL ledger.
LEVEL      Standalone module + CLI. Imports nothing from the platform. The
           Dell wires it into youtube_digest.py (post-summarization, pre-cap)
           or the 04:10 fetcher (over transcripts) — a separate change.
BLOCKERS   None to test (mocked LLM). To run for real: an ask_claude-shaped
           callable — see llm_call() and the --llm flag.
VARIABLES  Exactly ONE variable changes vs the failed pilot: regex → LLM with
           guard. Same 20-video G1 sample, same audit procedure, same scorer
           (the Dell). Source = the same digest SUMMARIES first, so the number
           is apples-to-apples with 57.5%. Transcripts are run 2, separately.

WHAT BROKE IN THE REGEX PILOT, AND WHAT THIS CHANGES
  The pilot assumed one video = one ticker = one rec. Real videos hold zero,
  one or several recs about different names, plus narration full of dollar
  figures (fund AUM, token prices, a fiscal deficit, an S&P target). So:
    - output is a LIST of recs per video, each with its own ticker
    - an explicit not-a-rec class: commentary is emitted as `mentions_not_recs`
      and `not_a_rec_reason`, never as a rec with harvested numbers
    - a `presenter` field (THT is a team channel)
  And the failure mode of an LLM is the mirror image of regex — it may INVENT
  plausible levels rather than harvest wrong ones. Hence the guard: a level
  that does not appear in the source is a hallucination by definition, and is
  dropped with its reason recorded. The LLM's honesty is verified, not trusted.

ACCEPTANCE (pre-defined)
  G1-v2  hand-audit the SAME 20 videos as G1, same 6 fields, same scorer.
         Pass = >=90% field accuracy. The number is compared to 57.5%.
  GUARD  test suite: hallucinated level / off-source ticker / fabricated quote
         are each rejected; valid output passes untouched; a multi-ticker video
         splits into N recs; commentary yields recs=[].
  No score, ranking, or channel claim is produced by this module. It only
  extracts. Scoring is downstream and stays gated (G2 >=30 events/channel).

USAGE
  python3 rec_extract.py --in videos.jsonl --out recs.jsonl [--llm module:func]
                         [--worksheet G1_v2_audit.md] [--dry-run]
  videos.jsonl rows: {"video_id","channel","title","published","source","text"}
    source = "summary" | "transcript"
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone

# ────────────────────────────────────────────────────────────────────────────
# Schema
# ────────────────────────────────────────────────────────────────────────────

DIRECTIONS = {"long", "short", "exit", "hold", "conditional"}
ENTRY_TYPES = {"market", "level", "zone", "conditional"}
STOP_TYPES = {"hard", "close_below", "close_above", "multi_week_close", "unspecified"}
ASSET_CLASSES = {"equity", "crypto", "etf", "index", "option", "other"}

# Same map the pilot used; extend from evidence, never speculatively.
NAME_TO_TICKER = {
    "tesla": "TSLA", "palantir": "PLTR", "moderna": "MRNA",
    "servicenow": "NOW", "nvidia": "NVDA", "apple": "AAPL",
    "microsoft": "MSFT", "amazon": "AMZN", "google": "GOOGL",
    "alphabet": "GOOGL", "meta": "META", "netflix": "NFLX",
    "first solar": "FSLR", "advanced micro": "AMD", "coinbase": "COIN",
    "micron": "MU", "oracle": "ORCL", "salesforce": "CRM",
    "sandisk": "SNDK", "nebius": "NBIS", "bitcoin": "BTC-USD",
    "ethereum": "ETH-USD", "hims": "HIMS", "mercadolibre": "MELI",
    "broadcom": "AVGO", "intel": "INTC", "boeing": "BA",
    "virgin galactic": "SPCE", "snowflake": "SNOW", "applied optoelectronics": "AOI",
    "strategy": "MSTR", "microstrategy": "MSTR", "circle": "CRCL",
}

# ────────────────────────────────────────────────────────────────────────────
# The prompt — THIS is the variable under test. Pre-registered; do not tune it
# after seeing G1-v2 without recording the change as a new variable.
# ────────────────────────────────────────────────────────────────────────────

PROMPT_VERSION = "rec-extract-v1 (2026-09-17)"

PROMPT = """You extract trading recommendations from a YouTube video {source}.

Return ONLY a JSON object. No prose before or after it.

{{
  "presenter": string|null,
  "recs": [
    {{
      "ticker": string|null,
      "unresolved_name": string|null,
      "asset_class": "equity"|"crypto"|"etf"|"index"|"option"|"other",
      "direction": "long"|"short"|"exit"|"hold"|"conditional",
      "stance_quote": string,
      "entry": {{"type": "market"|"level"|"zone"|"conditional", "levels": [number], "quote": string|null}},
      "targets": [{{"level": number, "quote": string}}],
      "stops": [{{"level": number, "type": "hard"|"close_below"|"close_above"|"multi_week_close"|"unspecified", "quote": string}}],
      "horizon": {{"text": string|null, "days_min": integer|null, "days_max": integer|null}},
      "conditional_trigger": string|null
    }}
  ],
  "mentions_not_recs": [string],
  "not_a_rec_reason": string|null
}}

RULES — each one exists because the previous extractor broke it:
1. A video may contain ZERO, ONE, or SEVERAL recommendations, each about a
   different asset. Emit one rec per (ticker, direction). Never merge levels
   from different assets into one rec.
2. A recommendation REQUIRES all three: (a) a named tradeable asset, (b) the
   speaker's OWN explicit directional stance with an action, (c) at least one
   price level or trigger the speaker states for THAT asset. Price history,
   macro figures, index targets, fund sizes, token prices, earnings numbers,
   and other people's positions are NOT recommendations — list those assets
   in mentions_not_recs instead.
3. Every number you emit as a level MUST appear verbatim in the source. Never
   infer, round, average, or compute a level. A stated range gives two levels.
4. Every quote field MUST be an exact substring of the source.
5. Assign each level to exactly one role: entry, target, or stop. A price the
   speaker already bought at is an entry ONLY if they say to buy there now.
6. direction: long = buy/accumulate/bullish WITH action · short = sell/short/
   bearish WITH action · exit = speaker sold or took profit · conditional =
   action depends on a stated trigger (fill conditional_trigger) · hold =
   explicit hold. A stance with no action is a mention, not a rec.
7. ticker = exchange symbol. If only a company name is said, map it (Tesla →
   TSLA). If you cannot map with confidence, ticker=null and put the name in
   unresolved_name. SpaceX is NOT TSLA. Crypto uses BTC-USD / ETH-USD form.
8. presenter: the speaker's name if stated; null otherwise. Do not guess.
9. If nothing qualifies: recs=[] and one sentence in not_a_rec_reason.

CHANNEL: {channel}
TITLE: {title}

SOURCE ({source}):
<<<
{text}
>>>
"""

# ────────────────────────────────────────────────────────────────────────────
# Source-verification guard
# ────────────────────────────────────────────────────────────────────────────

NUM_RE = re.compile(r"(?<![A-Za-z])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?")


def source_numbers(text: str) -> set[float]:
    """Every number literally present in the source, as floats."""
    out = set()
    for m in NUM_RE.finditer(text):
        whole = m.group(1).replace(",", "")
        frac = m.group(2)
        try:
            out.add(float(f"{whole}.{frac}" if frac else whole))
        except ValueError:
            pass
    return out


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def quote_in_source(quote: str, text: str) -> bool:
    if not quote:
        return False
    return _norm(quote) in _norm(text)


def level_in_source(level: float, nums: set[float]) -> bool:
    return any(abs(level - n) < 0.005 for n in nums)


def ticker_in_source(ticker: str, text: str) -> bool:
    """Ticker literally present ($T, #T, or bare T as a word), OR a company
    name that maps to it is present."""
    if not ticker:
        return False
    t = ticker.upper()
    base = t.split("-")[0]          # BTC-USD -> BTC
    if re.search(rf"(?<![A-Za-z0-9]){re.escape(base)}(?![A-Za-z0-9])", text):
        return True
    low = text.lower()
    return any(name in low for name, tk in NAME_TO_TICKER.items() if tk == t)


@dataclass
class Reject:
    video_id: str
    ticker: str | None
    reason: str
    detail: str


def validate(video: dict, raw: dict) -> tuple[list[dict], list[Reject], dict]:
    """Enforce the guard. Returns (accepted_recs, rejects, meta).
    A rec with ANY unverifiable level/quote/ticker is dropped whole — a rec
    that is half-hallucinated is not a rec you can score."""
    text = video["text"]
    nums = source_numbers(text)
    vid = video["video_id"]
    accepted: list[dict] = []
    rejects: list[Reject] = []

    recs = raw.get("recs")
    if not isinstance(recs, list):
        rejects.append(Reject(vid, None, "schema", "recs is not a list"))
        recs = []

    for r in recs:
        if not isinstance(r, dict):
            rejects.append(Reject(vid, None, "schema", "rec is not an object"))
            continue
        tk = r.get("ticker")
        problems: list[str] = []

        if r.get("direction") not in DIRECTIONS:
            problems.append(f"direction={r.get('direction')!r}")
        if r.get("asset_class") not in ASSET_CLASSES:
            problems.append(f"asset_class={r.get('asset_class')!r}")

        if tk:
            if not ticker_in_source(tk, text):
                problems.append(f"ticker {tk} not in source")
        elif not r.get("unresolved_name"):
            problems.append("no ticker and no unresolved_name")

        sq = r.get("stance_quote")
        if not quote_in_source(sq, text):
            problems.append("stance_quote not in source")

        entry = r.get("entry") or {}
        e_levels = entry.get("levels") or []
        if entry.get("type") not in ENTRY_TYPES:
            problems.append(f"entry.type={entry.get('type')!r}")
        for L in e_levels:
            if not isinstance(L, (int, float)) or not level_in_source(float(L), nums):
                problems.append(f"entry level {L} not in source")
        if entry.get("quote") and not quote_in_source(entry["quote"], text):
            problems.append("entry.quote not in source")

        for t in r.get("targets") or []:
            L = t.get("level")
            if not isinstance(L, (int, float)) or not level_in_source(float(L), nums):
                problems.append(f"target {L} not in source")
            if not quote_in_source(t.get("quote"), text):
                problems.append(f"target quote for {L} not in source")

        for s in r.get("stops") or []:
            L = s.get("level")
            if not isinstance(L, (int, float)) or not level_in_source(float(L), nums):
                problems.append(f"stop {L} not in source")
            if s.get("type") not in STOP_TYPES:
                problems.append(f"stop.type={s.get('type')!r}")
            if not quote_in_source(s.get("quote"), text):
                problems.append(f"stop quote for {L} not in source")

        n_falsifiable = sum(
            1 for x in (e_levels, r.get("targets") or [], r.get("stops") or [],
                        [r.get("conditional_trigger")] if r.get("conditional_trigger") else [])
            if x
        )
        if n_falsifiable == 0:
            problems.append("no falsifiable level or trigger (rule 2c)")

        if problems:
            rejects.append(Reject(vid, tk, "guard", "; ".join(problems)))
            continue

        r = dict(r)
        r["n_falsifiable"] = n_falsifiable
        accepted.append(r)

    meta = {
        "presenter": raw.get("presenter"),
        "mentions_not_recs": raw.get("mentions_not_recs") or [],
        "not_a_rec_reason": raw.get("not_a_rec_reason"),
    }
    return accepted, rejects, meta


# ────────────────────────────────────────────────────────────────────────────
# LLM call (injectable) + JSON hardening
# ────────────────────────────────────────────────────────────────────────────

def load_llm(spec: str | None):
    """--llm module:func → callable(prompt:str)->str. Default tries the
    platform's halftime_pipeline.ask_claude; the Dell adapts the one line if
    its signature differs."""
    if spec:
        mod, fn = spec.split(":")
        return getattr(importlib.import_module(mod), fn)
    try:
        from halftime_pipeline import ask_claude  # type: ignore
        return ask_claude
    except Exception:
        return None


JSON_BLOCK = re.compile(r"\{.*\}", re.S)


def parse_llm_json(s: str) -> dict | None:
    """Tolerate fences and prose around the object; refuse anything else."""
    if not s:
        return None
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s.strip(), flags=re.M)
    m = JSON_BLOCK.search(s)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def build_prompt(video: dict) -> str:
    return PROMPT.format(
        source=video.get("source", "summary"),
        channel=video.get("channel", ""),
        title=video.get("title", ""),
        text=video["text"],
    )


def extract_one(video: dict, llm) -> dict:
    """One video → ledger row. Never raises on LLM/JSON failure; records it."""
    prompt = build_prompt(video)
    row = {
        "video_id": video["video_id"], "channel": video.get("channel"),
        "title": video.get("title"), "published": video.get("published"),
        "source": video.get("source", "summary"),
        "prompt_version": PROMPT_VERSION,
        "extracted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "recs": [], "rejects": [], "presenter": None,
        "mentions_not_recs": [], "not_a_rec_reason": None, "llm_error": None,
    }
    try:
        out = llm(prompt)
    except Exception as e:  # noqa: BLE001 — record, don't crash the batch
        row["llm_error"] = f"llm call failed: {e!r}"
        return row
    raw = parse_llm_json(out if isinstance(out, str) else json.dumps(out))
    if raw is None:
        row["llm_error"] = "LLM returned no parseable JSON object"
        row["llm_raw"] = (out or "")[:500] if isinstance(out, str) else str(out)[:500]
        return row
    accepted, rejects, meta = validate(video, raw)
    row["recs"] = accepted
    row["rejects"] = [asdict(x) for x in rejects]
    row.update(meta)
    return row


# ────────────────────────────────────────────────────────────────────────────
# G1-v2 worksheet — SAME shape as the pilot's, so the Dell scores it the same way
# ────────────────────────────────────────────────────────────────────────────

def worksheet(rows: list[dict], path: str) -> None:
    with open(path, "w") as fh:
        fh.write("# G1-v2 HAND AUDIT — LLM extractor with source guard\n\n")
        fh.write(f"prompt: {PROMPT_VERSION}\n\n")
        fh.write("Score exactly as G1: 6 fields per rec (ticker, direction, entries, "
                 "targets, stops, horizon). Videos with recs=[] are scored on ONE "
                 "field: was 'no rec' correct? Pass = >=90%. Baseline = 57.5%.\n\n")
        n = 0
        for r in rows:
            fh.write(f"## {r['title']}\n- {r['channel']} · {r.get('published','')} · "
                     f"source={r['source']} · presenter={r.get('presenter')}\n")
            if r.get("llm_error"):
                fh.write(f"- LLM ERROR: {r['llm_error']}\n\n---\n\n")
                continue
            if not r["recs"]:
                fh.write(f"- **NO REC** — reason: {r.get('not_a_rec_reason')}   "
                         f"[ ] correct  [ ] wrong (missed a rec)\n")
                fh.write(f"- mentions: {r.get('mentions_not_recs')}\n")
            for i, rec in enumerate(r["recs"], 1):
                n += 1
                fh.write(f"\n### rec {i}: {rec.get('ticker') or rec.get('unresolved_name')}\n")
                fh.write(f"- ticker: **{rec.get('ticker')}**   [ ] ok  [ ] wrong\n")
                fh.write(f"- direction: **{rec.get('direction')}**   [ ] ok  [ ] wrong\n")
                fh.write(f"  > {rec.get('stance_quote')}\n")
                e = rec.get("entry") or {}
                fh.write(f"- entries: {e.get('levels')} ({e.get('type')})   [ ] ok  [ ] wrong\n")
                fh.write(f"- targets: {[t['level'] for t in rec.get('targets') or []]}   [ ] ok  [ ] wrong\n")
                fh.write(f"- stops: {[(s['level'], s['type']) for s in rec.get('stops') or []]}   [ ] ok  [ ] wrong\n")
                h = rec.get("horizon") or {}
                fh.write(f"- horizon: {h.get('text')}   [ ] ok  [ ] wrong\n")
                if rec.get("conditional_trigger"):
                    fh.write(f"- trigger: {rec['conditional_trigger']}\n")
            if r["rejects"]:
                fh.write("\n- GUARD REJECTED (not scored — these are the extractor "
                         "being caught, count them separately):\n")
                for j in r["rejects"]:
                    fh.write(f"  - {j['ticker']}: {j['detail']}\n")
            fh.write("\n---\n\n")
        fh.write(f"\nTOTAL RECS TO SCORE: {n}\n")


# ────────────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True, help="videos.jsonl")
    ap.add_argument("--out", required=True, help="recs.jsonl (append)")
    ap.add_argument("--llm", default=None, help="module:func returning str")
    ap.add_argument("--worksheet", default=None)
    ap.add_argument("--dry-run", action="store_true", help="print prompts, call nothing")
    a = ap.parse_args()

    videos = [json.loads(l) for l in open(a.inp) if l.strip()]
    if a.dry_run:
        for v in videos:
            print("=" * 70); print(build_prompt(v)[:1500]); print("...")
        return 0

    llm = load_llm(a.llm)
    if llm is None:
        print("no LLM callable: pass --llm module:func (see load_llm)", file=sys.stderr)
        return 2

    rows = []
    with open(a.out, "a") as fh:
        for v in videos:
            row = extract_one(v, llm)
            rows.append(row)
            fh.write(json.dumps(row) + "\n")
            fh.flush()

    n_recs = sum(len(r["recs"]) for r in rows)
    n_rej = sum(len(r["rejects"]) for r in rows)
    n_err = sum(1 for r in rows if r.get("llm_error"))
    n_none = sum(1 for r in rows if not r["recs"] and not r.get("llm_error"))
    print(f"videos={len(rows)} recs_accepted={n_recs} guard_rejected={n_rej} "
          f"no_rec={n_none} llm_errors={n_err} prompt={PROMPT_VERSION}")
    if n_rej:
        by = {}
        for r in rows:
            for j in r["rejects"]:
                k = j["detail"].split(";")[0][:40]
                by[k] = by.get(k, 0) + 1
        print("reject reasons (top):")
        for k, c in sorted(by.items(), key=lambda x: -x[1])[:8]:
            print(f"  {c:>3}  {k}")

    if a.worksheet:
        worksheet(rows, a.worksheet)
        print(f"worksheet: {a.worksheet}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
