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

## Note 2026-12-06 — Kaspa Silver ruling (b), Mike (append-only; lines above unchanged)
- Ruling (b): an explicit expected-author override for `Kaspa Silver` ONLY.
  `youtube_digest.EXPECTED_AUTHOR = {"Kaspa Silver": "Kaspa Silver \U0001090a "}`,
  stored beside `CHANNELS` (the one roster file). The value is the exact current feed
  author: `Kaspa Silver` + U+0020 + U+1090A PHOENICIAN LETTER KAF + U+0020 (15 chars),
  read from the live RSS on 2026-12-06.
- Amends (b) for override labels only: a label present in `EXPECTED_AUTHOR` matches
  iff the feed author EQUALS the override string, byte for byte (no trim, no casefold,
  no fallback to the label). Any other author for that label, the undecorated
  `Kaspa Silver` included, still WARNs and is counted. Labels absent from the
  override keep the trim + collapse + casefold rule. (c), (d) and (f) unchanged.
- Adding a second override is a new ruling + a new dated note, not a code edit.
- Tests (e) extended: override matches (unit + `main()` run → `8 channels, 0 mismatched`);
  undecorated / trailing-space-dropped / case / other-letter / other-name / missing
  authors all still mismatch, and a different Kaspa author WARNs while still fetching.
  Both interpreters (.venv + system python3).
- Expected live from the next 04:10 run: `Roster check: 8 channels, 0 mismatched,
  0 unverified (feed error)` (read-only live check 12-06 already shows this).
