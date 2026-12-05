# Y-4 — CHANNELS roster: one source + label/author mismatch WARN

Criteria authored 2026-12-06, BEFORE the build (ROADMAP row Y-4,
sha256 a0a50923). Build commits must satisfy every line below; nothing
here may be loosened after the fact without a new dated note.

## STEP 0 finding (read-only, 2026-12-06)
- Dict drift: NONE. `fetch_youtube_transcripts.CHANNELS` == `youtube_digest.CHANNELS`
  (8 entries, identical keys, IDs and order). `youtube_coverage.py` already imports.
- Live RSS `<author><name>` vs label: 7/8 match exactly. `Kaspa Silver`
  (UCv8-2oyrfqDigJAKjZ_RCzQ) reports author `Kaspa Silver 𐤊 ` (trailing
  U+1090A PHOENICIAN LETTER KAF). Same channel; a display-name decoration,
  not a wrong ID. NOT fixed here: the label is the snapshot/state/ledger key,
  so renaming it is not a spelling fix. Under rule (b) it WARNs from day one.

## Criteria
- (a) Single source. `scripts/fetch_youtube_transcripts.py` imports `CHANNELS`
  from `youtube_digest`; no `CHANNELS = {` dict literal remains in the fetcher
  (grep-checkable). `youtube_digest.py` stays the only roster literal.
  The workflow `.github/workflows/youtube-digest.yml` runs `youtube_digest.py`
  directly, so it resolves the same single source with no workflow edit.
- (b) Per successfully fetched feed: compare `<author><name>` with the dict key
  after trim + internal-whitespace collapse + casefold. Unequal, or `<author>`
  absent → one stderr line
  `WARN channel-mismatch: label=<key> id=<id> author=<name|MISSING>`.
- (c) Run summary line on stdout every run:
  `Roster check: N channels, M mismatched` (+ the mismatched labels when M>0,
  + count of channels unverified because the feed itself errored).
  A mismatched channel is never counted as covered silently: it is always named.
- (d) Behaviour = **WARN only, still fetch** (default). Transcripts and the
  snapshot entry for a mismatched channel are still written; exit code unchanged.
  Why not skip: a cosmetic author drift (today's Kaspa case) would silently
  drop real transcripts and let the snapshot ride on stale entries.
- (e) Offline tests on fixture feeds: exact match; case/space-only difference
  (= match); real mismatch (WARN + counted); missing `<author>` (WARN, MISSING,
  counted). Existing snapshot tests stay green. Run under the cron interpreter
  `~/trading-suite/.venv/bin/python` and system `python3`.
- (f) Live proof (observed only, OPEN until seen): `~/trading-suite-cron` at
  the build commit; next 04:10 `cron_rc.log` line `rc=0
  fetch_youtube_transcripts@10_4_*_*_*` plus a `Roster check:` line in
  `~/youtube_transcripts.log` from that run. Keyed on log lines, never pgrep.

## Out of scope
No channel added, no ID changed, no label renamed, no cron edit, no ROADMAP edit.
