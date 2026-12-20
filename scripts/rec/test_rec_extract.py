"""
Tests for rec_extract.py — mocked LLM only. No network.

The guard is the thing under test. An LLM's failure mode is inventing
plausible numbers, so every test that matters feeds the validator an
adversarial output and checks it is REJECTED with a recorded reason.
Fixtures use real digest prose from the 2026-09-01 digest and the G1 audit.
"""

import json
import os
import tempfile

import pytest

from rec_extract import (
    source_numbers, level_in_source, quote_in_source, ticker_in_source,
    validate, extract_one, parse_llm_json, build_prompt, worksheet,
    PROMPT_VERSION,
)

FSLR_TEXT = (
    "A trader flagged $5.5M in unusual FSLR call buying expiring June 2028. "
    "FSLR sits inside his \"smart money discount zone\" between a $180 swing "
    "low and $320 swing high. His plan: buy around current levels ($241), "
    "target ~$320 (about 60% upside), and stop out on a multi-week close "
    "below $180 (about 12% downside) — a roughly 5:1 reward-to-risk trade "
    "over the next 6-12 months."
)
FSLR_VIDEO = {"video_id": "fslr1", "channel": "Traders Helping Traders",
              "title": "A Whale Just Bought $5M in FSLR Calls", "published": "2026-08-31",
              "source": "summary", "text": FSLR_TEXT}

GOOD_FSLR = {
    "presenter": None,
    "recs": [{
        "ticker": "FSLR", "unresolved_name": None, "asset_class": "equity",
        "direction": "long",
        "stance_quote": "His plan: buy around current levels ($241)",
        "entry": {"type": "level", "levels": [241],
                  "quote": "buy around current levels ($241)"},
        "targets": [{"level": 320, "quote": "target ~$320"}],
        "stops": [{"level": 180, "type": "multi_week_close",
                   "quote": "stop out on a multi-week close below $180"}],
        "horizon": {"text": "over the next 6-12 months", "days_min": 180, "days_max": 365},
        "conditional_trigger": None,
    }],
    "mentions_not_recs": [],
    "not_a_rec_reason": None,
}

# G1 #1 — the multi-ticker case that broke the regex extractor
MULTI_TEXT = (
    "He'd buy AMD under $360 and thinks it runs to $450. Micron he already "
    "owns from $180. Intel at $70 is a pass. Nvidia's June top was $560 and "
    "he says do not chase it above $650."
)
MULTI_VIDEO = {"video_id": "multi1", "channel": "Traders Helping Traders",
               "title": "Memory Sector Deep Dive", "published": "2026-09-01",
               "source": "summary", "text": MULTI_TEXT}

# G1 #4 — commentary with dollar figures and no rec
NOREC_TEXT = (
    "Grok 4.7 lands in about 3-4 weeks. xAI is burning $1.25 billion a month "
    "and charging $2 per million tokens. This is the one to watch."
)
NOREC_VIDEO = {"video_id": "norec1", "channel": "Brighter with Herbert",
               "title": "No One Knows What Elon Just Showed", "published": "2026-08-31",
               "source": "summary", "text": NOREC_TEXT}


# ───────────────────────────────────────────────── source-number extraction
def test_source_numbers_handles_commas_decimals_and_dollars():
    n = source_numbers("buy at $1,234.56 or $241, target 320.0, 5:1, June 2028")
    assert 1234.56 in n and 241 in n and 320 in n and 5 in n and 2028 in n


def test_level_in_source_tolerance():
    n = source_numbers("target ~$337.91")
    assert level_in_source(337.91, n)
    assert not level_in_source(337.0, n)       # rounding = hallucination


def test_quote_in_source_whitespace_normalized():
    assert quote_in_source("buy around  current levels", "he'd buy around current levels ($241)")
    assert not quote_in_source("buy around $250", FSLR_TEXT)


def test_ticker_in_source_forms():
    assert ticker_in_source("FSLR", "unusual FSLR call buying")
    assert ticker_in_source("TSLA", "Tesla shares are up")          # via name map
    assert ticker_in_source("BTC-USD", "Bitcoin bottom is in")
    assert not ticker_in_source("TSLA", "SpaceX is stuck near $135")  # G1 #17
    assert not ticker_in_source("NBIS", "nothing about it here")


# ───────────────────────────────────────────────── guard: accept the honest case
def test_valid_output_passes_untouched():
    acc, rej, meta = validate(FSLR_VIDEO, GOOD_FSLR)
    assert len(acc) == 1 and rej == []
    r = acc[0]
    assert r["ticker"] == "FSLR" and r["direction"] == "long"
    assert r["entry"]["levels"] == [241]
    assert r["targets"][0]["level"] == 320
    assert r["stops"][0]["level"] == 180
    assert r["n_falsifiable"] == 3


# ───────────────────────────────────────────────── guard: reject hallucinations
def _bad(**patch):
    raw = json.loads(json.dumps(GOOD_FSLR))
    raw["recs"][0].update(patch)
    return raw


def test_hallucinated_target_level_is_rejected():
    raw = _bad(targets=[{"level": 350, "quote": "target ~$320"}])   # 350 never said
    acc, rej, _ = validate(FSLR_VIDEO, raw)
    assert acc == [] and len(rej) == 1
    assert "target 350 not in source" in rej[0].detail


def test_hallucinated_entry_level_is_rejected():
    raw = _bad(entry={"type": "level", "levels": [240],
                      "quote": "buy around current levels ($241)"})
    acc, rej, _ = validate(FSLR_VIDEO, raw)
    assert acc == [] and "entry level 240 not in source" in rej[0].detail


def test_fabricated_quote_is_rejected():
    raw = _bad(stance_quote="He is extremely bullish on FSLR here")   # not in source
    acc, rej, _ = validate(FSLR_VIDEO, raw)
    assert acc == [] and "stance_quote not in source" in rej[0].detail


def test_off_source_ticker_is_rejected():
    raw = _bad(ticker="TSLA")     # G1 #17 class: wrong subject
    acc, rej, _ = validate(FSLR_VIDEO, raw)
    assert acc == [] and "ticker TSLA not in source" in rej[0].detail


def test_bad_enum_is_rejected():
    raw = _bad(direction="bullish")
    acc, rej, _ = validate(FSLR_VIDEO, raw)
    assert acc == [] and "direction='bullish'" in rej[0].detail


def test_rec_with_no_falsifiable_level_is_rejected():
    raw = _bad(entry={"type": "market", "levels": [], "quote": None},
               targets=[], stops=[], conditional_trigger=None)
    acc, rej, _ = validate(FSLR_VIDEO, raw)
    assert acc == [] and "no falsifiable level" in rej[0].detail


def test_half_hallucinated_rec_is_dropped_whole():
    """One bad level poisons the rec — a half-verified rec is unscoreable."""
    raw = _bad(targets=[{"level": 320, "quote": "target ~$320"},
                        {"level": 400, "quote": "target ~$320"}])
    acc, rej, _ = validate(FSLR_VIDEO, raw)
    assert acc == [] and len(rej) == 1


# ───────────────────────────────────────────────── the pilot's two design failures
def test_multi_ticker_video_splits_into_separate_recs():
    raw = {
        "presenter": None,
        "recs": [
            {"ticker": "AMD", "unresolved_name": None, "asset_class": "equity",
             "direction": "long", "stance_quote": "He'd buy AMD under $360",
             "entry": {"type": "level", "levels": [360], "quote": "buy AMD under $360"},
             "targets": [{"level": 450, "quote": "runs to $450"}], "stops": [],
             "horizon": {"text": None, "days_min": None, "days_max": None},
             "conditional_trigger": None},
            {"ticker": "NVDA", "unresolved_name": None, "asset_class": "equity",
             "direction": "conditional", "stance_quote": "do not chase it above $650",
             "entry": {"type": "conditional", "levels": [650], "quote": "do not chase it above $650"},
             "targets": [], "stops": [],
             "horizon": {"text": None, "days_min": None, "days_max": None},
             "conditional_trigger": "above $650"},
        ],
        "mentions_not_recs": ["MU", "INTC"],
        "not_a_rec_reason": None,
    }
    acc, rej, meta = validate(MULTI_VIDEO, raw)
    assert [r["ticker"] for r in acc] == ["AMD", "NVDA"]
    assert rej == []
    # levels never cross-contaminate: AMD carries no 70/180/560
    assert acc[0]["targets"][0]["level"] == 450 and acc[0]["entry"]["levels"] == [360]
    assert meta["mentions_not_recs"] == ["MU", "INTC"]


def test_commentary_yields_no_recs_not_harvested_numbers():
    raw = {"presenter": None, "recs": [], "mentions_not_recs": ["xAI"],
           "not_a_rec_reason": "Product commentary; no tradeable asset or stance."}
    acc, rej, meta = validate(NOREC_VIDEO, raw)
    assert acc == [] and rej == []
    assert meta["not_a_rec_reason"].startswith("Product commentary")


def test_commentary_dressed_as_rec_is_caught_by_guard():
    """If the LLM DID try to make a rec out of G1 #4, the guard still blocks it:
    'VIRAL' is not in the source and 1.25 is a burn rate, but the ticker rule
    fails first."""
    raw = {"presenter": None, "recs": [{
        "ticker": "VIRAL", "unresolved_name": None, "asset_class": "equity",
        "direction": "long", "stance_quote": "This is the one to watch.",
        "entry": {"type": "level", "levels": [1.25], "quote": "$1.25 billion a month"},
        "targets": [], "stops": [],
        "horizon": {"text": "3-4 weeks", "days_min": 21, "days_max": 28},
        "conditional_trigger": None}],
        "mentions_not_recs": [], "not_a_rec_reason": None}
    acc, rej, _ = validate(NOREC_VIDEO, raw)
    assert acc == [] and "ticker VIRAL not in source" in rej[0].detail


# ───────────────────────────────────────────────── LLM plumbing robustness
def test_parse_tolerates_fences_and_prose():
    s = "Sure! ```json\n" + json.dumps(GOOD_FSLR) + "\n``` hope that helps"
    assert parse_llm_json(s)["recs"][0]["ticker"] == "FSLR"
    assert parse_llm_json("no json here") is None
    assert parse_llm_json("[1,2,3]") is None


def test_extract_one_records_llm_failure_instead_of_crashing():
    def boom(_): raise RuntimeError("429")
    row = extract_one(FSLR_VIDEO, boom)
    assert row["llm_error"].startswith("llm call failed")
    assert row["recs"] == [] and row["prompt_version"] == PROMPT_VERSION


def test_extract_one_records_garbage_output():
    row = extract_one(FSLR_VIDEO, lambda _: "I cannot help with that.")
    assert "no parseable JSON" in row["llm_error"]


def test_extract_one_end_to_end_with_mock():
    row = extract_one(FSLR_VIDEO, lambda _: json.dumps(GOOD_FSLR))
    assert row["llm_error"] is None
    assert len(row["recs"]) == 1 and row["rejects"] == []
    assert row["source"] == "summary"


def test_prompt_carries_source_channel_title_and_rules():
    p = build_prompt(FSLR_VIDEO)
    assert "Traders Helping Traders" in p and "FSLR Calls" in p
    assert "SpaceX is NOT TSLA" in p          # the G1 #17 rule is in the prompt
    assert "ZERO, ONE, or SEVERAL" in p       # the multi-rec rule


def test_worksheet_matches_g1_scoring_shape():
    rows = [extract_one(FSLR_VIDEO, lambda _: json.dumps(GOOD_FSLR)),
            extract_one(NOREC_VIDEO, lambda _: json.dumps(
                {"presenter": None, "recs": [], "mentions_not_recs": ["xAI"],
                 "not_a_rec_reason": "commentary"}))]
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "w.md")
        worksheet(rows, p)
        t = open(p).read()
        assert "ticker: **FSLR**" in t and "[ ] ok  [ ] wrong" in t
        assert "**NO REC**" in t
        assert "TOTAL RECS TO SCORE: 1" in t
        assert "Baseline = 57.5%" in t
