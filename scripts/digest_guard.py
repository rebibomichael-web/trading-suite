#!/usr/bin/env python3
"""The v2 digest's two-tier source guard (D2 as amended 2026-12-20).

  verbatim  the rec extractor's own G1-v2 check
  digits    the captions lost the decimal point ("34678" for 346.78). Accepted only
            next to a verbatim level of the same ticker, see tier().

Digest only: scripts/rec keeps its audited guard.
"""
import re
from statistics import median

from rec.rec_extract import level_in_source, source_numbers

MIN_DIGITS = 4
BAND = (0.5, 2.0)          # of the median verbatim level of the same ticker


def digit_tokens(level):
    """The ways captions may print the level without its point: 397.3 -> 39730, 3973.
    Empty for a whole number, which has no point to lose."""
    level = float(level)
    if level == int(level):
        return []
    full = max((f"{level:.2f}", repr(level)), key=len).replace(".", "")
    return [t for t in dict.fromkeys((full, full.rstrip("0"))) if len(t) >= MIN_DIGITS]


def whole_token(token, text):
    """token stands alone: not part of a longer number, a word or a 1,234 / 1.5 form."""
    return re.search(rf"(?<![\w.,]){token}(?!\w|[.,]\d)", text) is not None


def in_band(level, anchors):
    """Tier 2's second half: near the same ticker's anchors. No anchor, no tier 2."""
    if not anchors:
        return False
    mid = median(anchors)
    return BAND[0] * mid <= level <= BAND[1] * mid


def tier(level, raw, anchors, nums=None):
    """"verbatim", "digits", or None (drop). anchors = the same ticker's verbatim levels."""
    if level_in_source(float(level), source_numbers(raw) if nums is None else nums):
        return "verbatim"
    if not in_band(level, anchors):
        return None
    return "digits" if any(whole_token(t, raw) for t in digit_tokens(level)) else None


def text_tiers(text, raw, anchors):
    """{number: tier} for every number in a free-text field."""
    nums = source_numbers(raw)
    return {n: tier(n, raw, anchors, nums) for n in sorted(source_numbers(str(text or "")))}
