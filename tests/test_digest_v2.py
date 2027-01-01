"""v2 digest layout (DIGEST_FORMAT=v2), criteria D1-D9. Every model call is faked.

    python -m pytest -q tests/test_digest_v2.py
"""
import datetime
import json
import os
import re
import subprocess
import threading
import sys
import time
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import digest_calls as C          # noqa: E402
import digest_day as DD           # noqa: E402
import digest_guard as G          # noqa: E402
import digest_levels as L         # noqa: E402
import digest_passages as P       # noqa: E402
import digest_v2 as V             # noqa: E402
import make_audio as M            # noqa: E402
import youtube_coverage as YC    # noqa: E402
import youtube_digest as D        # noqa: E402

OK_HEALTH = {"total": 8, "fetched": 8, "errors": 0, "queued": 3, "missing": 0,
             "stale": 0, "table": "| Channel | Feed |\n|---|---|\n| SECRETROW | live |"}
WS = ("TSLA failed twice at 376.79. A close above 376.79 targets 397.30, then 420.17. "
      "Intraday support 357.94. A close below 346.78 targets 269.49.")


@pytest.fixture(autouse=True)
def in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)          # the call store and charts land here

    def offline(symbol):
        raise OSError("no network in tests")
    monkeypatch.setattr(V.P, "fetch_closes", offline)


def items():
    return [
        {"kind": "video", "id": "v1", "who": "Wicked Stocks", "title": "#TSLA tests 376.79",
         "url": "https://y/1", "date": "Dec 18", "summary": WS, "raw": WS},
        {"kind": "video", "id": "v2", "who": "Traders Helping Traders", "title": "SPY & QQQ",
         "url": "https://y/2", "date": "Dec 17",
         "summary": "Bullish if QQQ holds 660 and the S&P 500 holds 730 for two sessions. "
                    "Hedge from 717–725 on the S&P 500.",
         "raw": "QQQ over $660, S&P 500 over $730, hedge 717 to 725, two sessions"},
        {"kind": "x", "id": "pd", "who": "Peter DiCarlo", "title": "X posts",
         "url": "https://x.com/pd", "date": "Dec 19", "summary": "FPS bottom confirmed.",
         "raw": "$FPS reversal and bottom confirmed",
         "posts": [{"text": "$FPS", "title": "$FPS reversal", "url": "https://x.com/pd/status/1",
                    "date": "Dec 19"}]},
    ]


def plan(**kw):
    p = {"tickers": [{"ticker": "TSLA", "state": "range-bound", "bullets": [
            {"label": "Thesis", "text": "Stuck for now.", "source": "S1"},
            {"label": "Setup", "text": "Range 357.94 to 376.79.", "source": "S1"}]}],
         "index": {"state": "wait for confirmation", "bullets": [
            {"label": "Setup", "text": "QQQ above 660 for two sessions.", "source": "S2"}]},
         "stories": [{"name": "FPS", "text": "Bottom confirmed.", "source": "S3"}]}
    p.update(kw)
    return p


def fake_levels(prompt, want):
    """A model that labels the tagged numbers: want = lv() dicts for this source."""
    tags = [(int(i), n.replace(",", "")) for i, n in re.findall(r"<<(\d+)>>(\d[\d,]*(?:\.\d+)?)",
                                                              prompt.split("\nSOURCE: ", 1)[1])]
    out, used = [], set()
    for w in want:
        try:
            forms = {f"{float(w['level']):g}", *G.digit_tokens(float(w["level"]))}
        except (TypeError, ValueError):
            forms = set()
        ids = [i for i, n in tags if n in forms or (n.replace(".", "").isdigit()
               and f"{float(n):g}" in forms)] or [tags[0][0]]
        used |= set(ids)
        out.append({"symbol": w["symbol"], "said_as": w["symbol"], "level": w["level"],
                    "kind": w["kind"], "note": w["note"], "ids": ids})
    return {"levels": out, "other": [i for i, _ in tags if i not in used]}


def asker(assemble=None, levels=None, calls=None):
    """Routes each prompt to a canned reply; an Exception value is raised."""
    def ask(instructions, content):
        if "Regroup them BY TICKER" in instructions:
            r = plan() if assemble is None else assemble
        elif "raw caption text of one investor" in instructions:
            if isinstance(levels, Exception):
                raise levels
            src = next(f"S{i}" for i, it in enumerate(items(), 1)
                       if f"SOURCE: {it['who']}:" in instructions)
            r = fake_levels(instructions, [w for w in (levels or {"levels": []})["levels"]
                                           if w["source"] == src])
        else:
            if isinstance(calls, Exception):
                raise calls
            # calls = {channel: reply}; the sources run in threads, so no ordering
            r = next((v for k, v in (calls or {}).items() if f"CHANNEL: {k}\n" in instructions),
                     {"recs": []})
        if isinstance(r, list):
            r = r.pop(0)
        if isinstance(r, Exception):
            raise r
        return json.dumps(r)
    return ask


def build(**kw):
    health = kw.pop("health", OK_HEALTH)
    return V.build(items(), asker(**kw), "2026-12-20", health)


def table(recs, its=None):
    """The calls table, which the digest does not show until stage 2."""
    its = its or items()
    return C.render_calls(C.extract_rows(its, asker(calls={"Wicked Stocks": {"recs": recs}})), its, V.clean)


# ── a: structure, D1, D6, D7 ────────────────────────────────────────────────

def test_section_order_and_sources_once():
    md = build()
    marks = ["1 X post · by ticker", "## TSLA · range-bound", "- **Setup:**", "- **Thesis:**",
             "## SPY / QQQ · wait for confirmation", "## Stories", "## Sources", "<details>"]
    at = [md.index(m) for m in marks]
    assert at == sorted(at)
    assert "Today's read" not in md and "### " not in md
    assert md.count("](https://y/1)") == 1
    assert "`Wicked Stocks`" in md


def test_repeated_number_triggers_one_retry():
    bad = plan(stories=[{"name": "X", "text": "Again 376.79.", "source": "S1"}])
    md = build(assemble=[bad, plan()])
    assert md.count("376.79") == 2       # the Setup bullet and the source title


def test_unsupported_number_is_dropped_after_the_retry():
    bad = plan(stories=[{"name": "X", "text": "Goes to 999.", "source": "S1"}])
    assert "999" not in build(assemble=[bad, json.loads(json.dumps(bad))])


def test_state_longer_than_three_words_is_omitted():
    p = plan()
    p["tickers"][0]["state"] = "stuck in a range"
    assert "## TSLA\n" in build(assemble=p)


def test_health_one_line_when_ok_table_when_not():
    md = build()
    assert "8/8 fetched · 0 errors" in md and "SECRETROW" not in md
    for change in ({"fetched": 7}, {"errors": 2}, {"missing": 1}, {"stale": 1}):
        assert "SECRETROW" in build(health=dict(OK_HEALTH, **change))


def test_model_text_cannot_mention_or_break_out():
    p = plan(stories=[{"name": "X", "text": "ask @someone about #12 <!-- roster -->",
                       "source": "S1"}])
    md = build(assemble=p)
    assert "@someone" not in md and "#12" not in md
    assert md.count("<!-- roster -->") == 1


def test_audio_reads_prose_only():
    say = M.md_to_speech(build(), "youtube")
    for bad in ("Setup", "Thesis", "|", "`", "SECRETROW", "Channel health", "http",
                "by ticker", "Sources", "SPY & QQQ", "![", "digest:v2"):
        assert bad not in say, bad
    assert "TSLA: range-bound." in say
    assert "Range 357.94 to 376.79. From Wicked Stocks." in say
    assert "Bottom confirmed. From Peter DiCarlo on X." in say


def test_listen_link_joins_line_one(tmp_path):
    (tmp_path / "d.md").write_text(build())
    os.makedirs("audio/youtube")
    plain = DD.issue_body("d.md", "2026-12-20", "1", "o/r")
    assert "Listen" not in plain
    (tmp_path / "audio/youtube/2026-12-20.mp3").write_text("x")
    body = DD.issue_body("d.md", "2026-12-20", "1", "o/r")
    assert "audio/youtube/2026-12-20.mp3) · 2 videos · 1 X post" in body
    assert "Podcast feed" not in body


# ── b: levels and the source guard (D2) ─────────────────────────────────────

def lv(symbol, kind, level, source="S1", note="n"):
    return {"symbol": symbol, "kind": kind, "level": level, "note": note, "source": source}


def guard(*levels, its=None):
    """The wanted levels through read_item (fake model) and the guard."""
    entries = []
    for i, it in enumerate(its or items(), 1):
        want = [w for w in levels if w["source"] == f"S{i}"]
        if want:
            one = L.read_item(it, lambda p, c: json.dumps(fake_levels(p, want)))
            entries += L.agree(it, one, one)[0]
    return L.guard_levels(entries)


def test_lost_decimal_is_accepted_next_to_a_verbatim_level():
    its = items()
    its[0]["raw"] = "Tesla: a settlement below 34678. resistance at 376.79"
    kept, dropped = guard(lv("TSLA", "breakdown", 346.78), lv("TSLA", "resistance", 376.79), its=its)
    assert [(k["level"], k["verified"]) for k in kept] == [(376.79, "verbatim"), (346.78, "digits")]
    assert not dropped


def test_guard_checks_the_cited_source_only():
    kept, dropped = guard(lv("TSLA", "target", 660, source="S1"))
    assert not kept and dropped[0][1] == "number not in quote"


def test_bad_note_is_removed_and_the_level_kept():
    kept, _ = guard(lv("S&P", "support", 717, "S2", note="sell at 999"))
    assert kept[0]["symbol"] == "S&P 500" and kept[0]["note"] == ""


def test_guard_rejects_malformed_entries():
    for bad in ("376.79", True):
        kept, dropped = guard(lv("TSLA", "target", bad))
        assert not kept and [why for _, why in dropped] == ["malformed"]
    assert guard(lv("TSLA", "moon", 376.79))[0] == []


def test_index_is_one_plain_paragraph_without_a_table():
    p = plan()
    p["index"]["bullets"] = [{"label": "Setup", "text": "Bullish while QQQ holds 660.", "source": "S2"},
                             {"label": "Thesis", "text": "Hedge from 717.", "source": "S2"}]
    md = build(assemble=p, levels={"levels": [lv("QQQ", "resistance", 660, "S2")]})
    assert ("## SPY / QQQ · wait for confirmation\n\n"
            "Bullish while QQQ holds 660. `Traders Helping Traders`\n\n## Stories") in md
    assert "717" not in md and "| Index |" not in md
    assert "Bullish while QQQ holds 660." in M.md_to_speech(md, "youtube")


def test_long_index_text_is_asked_for_again():
    long_ = plan()
    long_["index"]["bullets"][0]["text"] = "QQQ above 660 " + "and so on " * 15
    md = build(assemble=[long_, plan()])
    assert "so on" not in md and "QQQ above 660 for two sessions." in md


# ── c: calls table (D4) and raw store (D8) ──────────────────────────────────

def rec(**kw):
    r = {"ticker": "TSLA", "unresolved_name": None, "asset_class": "equity",
         "direction": "conditional", "stance_quote": "A close above 376.79",
         "entry": {"type": "conditional", "levels": [], "quote": None},
         "targets": [{"level": 397.30, "quote": "targets 397.30"}],
         "stops": [{"level": 346.78, "type": "close_below", "quote": "close below 346.78"}],
         "horizon": {"text": None}, "conditional_trigger": "A close above 376.79"}
    r.update(kw)
    return r


def test_calls_table_and_dashes():
    md = table([rec()])
    assert ("| Wicked Stocks | TSLA | Conditional: “A close above 376.79” | A close above 376.79 "
            "| 397.30 | Close below 346.78 | — |") in md


def test_call_levels_are_checked_against_raw():
    it = dict(items()[0], raw="close above 376.79, then 420.17 and 39730")
    cells, dropped, _ = C.guard_call(rec(
        targets=[{"level": 397.30}, {"level": 420.17}], horizon={"text": "next week"}), it)
    assert cells["target"] == "420.17" and cells["stop"] == ""      # no anchors given
    assert cells["horizon"] == ""          # it may describe the dropped target
    assert dropped == [397.30, 346.78]


def test_call_with_nothing_verified_is_not_shown_but_is_stored(tmp_path):
    its = items()
    its[0]["raw"] = "no numbers at all"
    assert "No new TSLA or index calls with a verified" in table([rec()], its)
    V.build(its, asker(calls={"Wicked Stocks": {"recs": [rec()]}}), "2026-12-20", OK_HEALTH)
    rows = [json.loads(x) for x in open(C.STORE)]
    assert rows[0]["recs"][0] == dict(rec(), n_falsifiable=3)   # the extractor's own field


def row(vid, n=0, err=None):
    return {"video_id": vid, "channel": "c", "recs": [rec()] * n, "rejects": [], "llm_error": err}


def test_store_is_append_only_and_one_row_per_day_and_source():
    its = items()[:2]
    C.append_raw([row("v1", 1), row("v2", err="down")], its, "2026-12-20")
    first = open(C.STORE).read()
    assert len(first.splitlines()) == 1            # the failed source can come back later
    C.append_raw([row("v1", 1), row("v2")], its, "2026-12-20")
    C.append_raw([row("v1")], its, "2026-12-21")
    after = open(C.STORE).read()
    assert after.startswith(first)
    assert [(r["digest_day"], r["video_id"]) for r in map(json.loads, after.splitlines())] == [
        ("2026-12-20", "v1"), ("2026-12-20", "v2"), ("2026-12-21", "v1")]


def test_entry_zone_is_shown_next_to_a_trigger_without_it():
    it = items()[1]
    cells, _, _ = C.guard_call(rec(ticker="S&P 500", targets=[], stops=[],
        entry={"type": "zone", "levels": [717, 725]},
        conditional_trigger="remove above 730"), it)
    assert cells["trigger"] == "717–725 · remove above 730"


# ── d: ladder image (D3) ────────────────────────────────────────────────────

TSLA = [lv("TSLA", "target", 397.30), lv("TSLA", "resistance", 376.79),
        lv("TSLA", "support", 357.94), lv("TSLA", "breakdown", 346.78)]


def test_chart_sits_under_the_ticker_bullets():
    md = build(levels={"levels": TSLA})
    img = ("![TSLA price levels](https://raw.githubusercontent.com/rebibomichael-web/"
           "trading-suite/main/charts/youtube/2026-12-20-TSLA.png)")
    assert md.index("- **Thesis:**") < md.index(img) < md.index("## SPY / QQQ")
    assert open("charts/youtube/2026-12-20-TSLA.png", "rb").read(4) == b"\x89PNG"
    say = M.md_to_speech(md, "youtube")
    assert "price levels" not in say and "png" not in say


def test_two_levels_make_no_chart():
    assert "![" not in build(levels={"levels": TSLA[:2]})


def test_index_levels_never_make_a_ladder():
    kept, _ = guard(lv("S&P 500", "resistance", 730, "S2"), lv("S&P 500", "support", 717, "S2"),
                    lv("S&P 500", "target", 725, "S2"))
    assert len(kept) == 3 and L.chart_levels(kept) == {}


def test_second_run_does_not_overwrite_the_first_chart():
    kept, _ = guard(*TSLA)
    a = L.save_chart("TSLA", kept, "2026-12-20")
    b = L.save_chart("TSLA", kept, "2026-12-20")
    assert a != b and os.path.exists(a) and os.path.exists(b)


def rung(kind, level, note=""):
    return {"kind": kind, "level": float(level), "note": note}


def test_zones_group_rows_by_the_key_level():
    got = L.zones([rung("target", 400), rung("resistance", 395), rung("support", 392.5),
                   rung("resistance", 391.5), rung("support", 388), rung("short_target", 387.5),
                   rung("breakdown", 385), rung("short_target", 383)])
    assert [(t, [r["high"] for r in rows]) for t, _, rows in got] == [
        ("Above 391.50", [400, 395, 392.5]), ("Key level", [391.5]),
        ("Support", [388, 387.5, 385]), ("Downside targets", [383])]
    assert got[0][2][1]["kind"] == "target"          # a cap above the nearest one


def test_zones_without_a_cap_or_without_support():
    got = L.zones([rung("target", 400), rung("support", 390), rung("short_target", 380)])
    assert [t for t, _, _ in got] == ["Upside", "Support", "Downside targets"]
    assert [t for t, _, _ in L.zones([rung("target", p) for p in (1, 2, 3)])] == ["Upside"]
    assert [t for t, _, _ in L.zones([rung("short_target", p) for p in (1, 2, 3)])] == ["Downside targets"]


def test_close_levels_of_one_kind_share_a_row():
    rows = L.merge_close([rung("target", 396.5, "if 395 breaks"), rung("target", 396.25, "next if 395 breaks"),
                          rung("support", 396.2), rung("target", 393)])
    assert [(r["low"], r["high"]) for r in rows] == [(396.25, 396.5), (396.2, 396.2), (393, 393)]
    assert rows[0]["note"] == "next if 395 breaks"


# ── e: fail-safes (D5) and the flag (D9) ────────────────────────────────────

BOOM = RuntimeError("forced")


def test_levels_failure_costs_only_the_chart():
    md = build(levels=BOOM)
    assert "*chart unavailable today*" in md
    assert "## SPY / QQQ" in md and "## Stories" in md
    assert "unavailable" not in M.md_to_speech(md, "youtube")


def test_guard_failure(monkeypatch):
    monkeypatch.setattr(L, "guard_levels", mock.Mock(side_effect=BOOM))
    assert "*chart unavailable today*" in build(levels={"levels": TSLA})


def test_chart_failure_keeps_the_rest(monkeypatch):
    monkeypatch.setattr(L, "draw_ladder", mock.Mock(side_effect=BOOM))
    md = build(levels={"levels": TSLA + [lv("QQQ", "resistance", 660, "S2")]})
    assert "*chart unavailable today*" in md and "QQQ above 660" in md


def test_missing_matplotlib_is_a_chart_failure(monkeypatch):
    monkeypatch.setitem(sys.modules, "matplotlib", None)
    assert "*chart unavailable today*" in build(levels={"levels": TSLA})


def test_extractor_failure_costs_nothing_on_the_page(capsys):
    md = build(calls=BOOM)
    assert "## Stories" in md and "unavailable" not in md
    assert "calls FAILED, nothing stored today" in capsys.readouterr().out


def test_store_failure_does_not_cost_the_digest(monkeypatch):
    monkeypatch.setattr(C, "append_raw", mock.Mock(side_effect=OSError("disk")))
    assert "## Stories" in build(calls={"Wicked Stocks": {"recs": [rec()]}})


def test_a_hung_model_call_is_cut_off():
    ask = asker()
    def slow(instructions, content):
        if "raw caption text of one investor" in instructions:
            time.sleep(30)
        return ask(instructions, content)
    t = time.monotonic()
    md = V.build(items(), slow, "2026-12-20", OK_HEALTH, seconds=0.5)
    assert time.monotonic() - t < 5 and "*chart unavailable today*" in md


def run_main(monkeypatch, flag, ask=None):
    """youtube_digest.main() with one new video; network and Claude faked."""
    now = datetime.datetime.now(datetime.timezone.utc)
    first = next(iter(D.CHANNELS.values()))
    video = {"id": "v1", "title": "T1", "published": now, "description": "d"}
    monkeypatch.setenv("DIGEST_DAY", "2026-12-20")
    monkeypatch.setenv("DIGEST_FORMAT", flag)
    monkeypatch.setattr(D, "preflight_auth", lambda: None)
    monkeypatch.setattr(D, "fetch_feed", lambda cid: [dict(video)] if cid == first else [])
    monkeypatch.setattr(D, "list_via_ytdlp", lambda cid: [])
    monkeypatch.setattr(D, "fetch_transcript", lambda vid: WS)
    monkeypatch.setattr(D, "collect_x_posts", lambda s, a: {"status": "empty", "section": ""})
    v2 = ask or asker(assemble=plan(index=None, stories=[]))
    monkeypatch.setattr(D, "ask_claude",
                        lambda i, c: WS if i.startswith("Summarize this") else v2(i, c))
    D.main()
    return open("digest.md").read()


def test_flag_off_is_the_old_format(monkeypatch):
    for flag in ("", "v1"):
        if os.path.exists(D.STATE_PATH):
            os.remove(D.STATE_PATH)
        md = run_main(monkeypatch, flag)
        assert md.startswith("Daily summaries") and V.V2_MARKER not in md
    assert not os.path.exists(C.STORE) and not os.path.exists("charts")


def test_flag_on_writes_v2_and_the_store(monkeypatch):
    md = run_main(monkeypatch, "v2")
    assert md.startswith(V.V2_MARKER) and "1 video · 0 X posts" in md
    assert os.path.exists(C.STORE)
    assert json.load(open(D.STATE_PATH))["seen"] == ["v1"]
    # the archived v2 file still counts as "summarized" for the coverage check
    DD.archive("digest.md", "summaries/youtube/2026-12-20.md")
    assert YC.summarized_ids() == {"v1": ("2026-12-20", "transcript")}


def test_description_only_video_is_labelled(monkeypatch):
    real = D._v2_digest
    def no_captions(videos, *a):
        return real([(c, dict(v, transcript=None)) for c, v in videos], *a)
    monkeypatch.setattr(D, "_v2_digest", no_captions)
    assert "*(captions unavailable)*" in run_main(monkeypatch, "v2")
    DD.archive("digest.md", "summaries/youtube/2026-12-20.md")
    assert YC.summarized_ids()["v1"][1] == "fallback"


def test_prose_failure_falls_back_to_the_old_format(monkeypatch):
    md = run_main(monkeypatch, "v2", ask=asker(assemble=BOOM))
    assert md.startswith("Daily summaries") and "Channel roster" in md
    assert json.load(open(D.STATE_PATH))["seen"] == ["v1"]


# ── tier 2 (amendment 1, 2026-12-20) ────────────────────────────────────────

A = (376.79, 420.17)


@pytest.mark.parametrize("level, raw, anchors, want", [
    (346.78, "below 34678.", A, "digits"),
    (397.30, "test 39730", A, "digits"),
    (397.30, "test 3973 soon", A, "digits"),
    (376.79, "at 376.79", (), "verbatim"),
    (346.78, "below 34678", (), None),              # no anchor
    (346.78, "id 134678", A, None),                 # inside a longer number
    (346.78, "346789 shares", A, None),
    (346.78, "1,34678 or 34678.5", A, None),
    (3467.8, "below 34678", A, None),               # wrong magnitude
    (34.678, "below 34678", A, None),
    (7.25, "at 725", (7.5,), None),                 # under 4 digits
    (346.0, "at 34600", A, None),                   # whole number: no point to lose
])
def test_tiers(level, raw, anchors, want):
    assert G.tier(level, raw, anchors) == want


def test_guard_reads_raw_not_summary_or_title():
    its = items()
    its[0]["raw"] = "Tesla resistance at 376.79"
    kept, dropped = guard(lv("TSLA", "target", 397.30), its=its)
    assert not kept and len(dropped) == 1
    assert [k["level"] for k in guard(lv("TSLA", "resistance", 376.79), its=its)[0]] == [376.79]


def test_an_anchor_of_another_ticker_does_not_count():
    its = items()
    its[0]["raw"] = "Apple 376.79 and Tesla 34678"
    kept, _ = guard(lv("AAPL", "target", 376.79), lv("TSLA", "breakdown", 346.78), its=its)
    assert [k["symbol"] for k in kept] == ["AAPL"]


def test_calls_use_the_tickers_anchors_and_the_ledger_keeps_the_strict_verdict(capsys):
    its = items()
    its[0]["raw"] = "close above 376.79 then 39730. a close below 34678 targets 26949"
    long_ = rec(stops=[])
    short = rec(entry={"type": "conditional", "levels": [346.78], "quote": None}, stops=[],
                targets=[{"level": 269.49, "quote": "targets 269.49"}],
                conditional_trigger="A close below 346.78", stance_quote="A close below 346.78")
    md = table([long_, short], its)
    # neither level of the short call is verbatim; the long call's 376.79 is not a level there
    assert "| A close below 346.78 |" not in md
    long_["entry"]["levels"] = [376.79]
    md = table([long_, short], its)
    V.build(its, asker(calls={"Wicked Stocks": {"recs": [long_, short]}}), "2026-12-21", OK_HEALTH)
    assert "| A close below 346.78 | 269.49 |" in md
    assert "digits" not in md and "restored" not in md
    assert "tier 2 accepted Wicked Stocks TSLA: 269.49, 346.78" in capsys.readouterr().out
    last = [json.loads(x) for x in open(C.STORE) if '"2026-12-21"' in x][0]
    assert [(c["level"], c["strict"], c["decimal_restored"]) for c in last["level_checks"]] == [
        (376.79, True, False), (397.30, False, True), (346.78, False, True), (269.49, False, True)]


def test_bullet_measurement_changes_nothing(capsys):
    p = plan()
    p["tickers"][0]["bullets"][0]["text"] = "Goes to 357.94."
    its = items()
    its[0]["raw"] = "resistance 376.79"
    md = V.build(its, asker(assemble=p), "2026-12-20", OK_HEALTH)
    assert "Goes to 357.94." in md
    assert "D2c TSLA 357.94" in capsys.readouterr().out


# ── workflow: dry run and the manual format override ────────────────────────

WF = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".github", "workflows",
                  "youtube-digest.yml")


def step(name):
    """The run: script of a workflow step (plain text, no yaml dependency)."""
    lines = open(WF).read().split(f"- name: {name}\n")[1].split("\n      - ")[0].split("\n")
    start = next(i for i, l in enumerate(lines) if l.strip() == "run: |") + 1
    return "\n".join(l[10:] for l in lines[start:])


@pytest.mark.parametrize("dry", ["true", ""])
def test_dry_run_never_touches_git_or_issues(tmp_path, monkeypatch, dry):
    os.makedirs("bin")
    for tool in ("git", "gh", "python"):
        with open(f"bin/{tool}", "w") as fh:
            fh.write(f'#!/bin/sh\necho "{tool} $*" >> "{tmp_path}/calls"\n')
        os.chmod(f"bin/{tool}", 0o755)
    for path in ("charts/youtube/x.png", "ledger/rec_calls.jsonl"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").write("x")
    open("digest.md", "w").write(build())
    env = {"PATH": f"{tmp_path}/bin:/usr/bin:/bin", "DIGEST_DRY_RUN": dry, "DIGEST_DAY": "2026-12-20",
           "GITHUB_REF_NAME": "main", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "1"}
    r = subprocess.run(["bash", "-c", step("Deliver digest")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    calls = open("calls").read() if os.path.exists("calls") else ""
    if dry:
        assert calls == "" and "## TSLA" in r.stdout
    else:      # the same script does deliver without the flag, so the check means something
        assert "git add charts/youtube/" in calls and "gh issue" in calls


def test_v2_dry_run_builds_the_digest_but_not_the_state(monkeypatch):
    monkeypatch.setenv("DIGEST_DRY_RUN", "true")
    assert run_main(monkeypatch, "v2").startswith(V.V2_MARKER)
    assert not os.path.exists(D.STATE_PATH)


def test_old_format_dry_run_is_still_the_x_check_only(monkeypatch):
    monkeypatch.setenv("DIGEST_DRY_RUN", "true")
    assert run_main(monkeypatch, "") == "NOTHING"


def test_schedule_unchanged_and_override_is_manual_only():
    text = open(WF).read()
    assert "- cron: '15 20 * * *'" in text
    assert ("DIGEST_FORMAT: ${{ github.event_name == 'workflow_dispatch' && "
            "inputs.digest_format != 'default' && inputs.digest_format || vars.DIGEST_FORMAT }}") in text


# ── found by the first Actions dry run (nine tickers in one video) ──────────

def test_two_separate_entries_are_not_shown_as_a_range():
    it = dict(items()[0], raw="long above 393 and again above 524")
    r = rec(direction="long", targets=[], stops=[], conditional_trigger=None,
            entry={"type": "level", "levels": [393, 524], "quote": None})
    assert C.guard_call(r, it)[0]["trigger"] == "393 / 524"


def test_bullet_measurement_uses_the_guards_own_anchors(capsys):
    its = items()
    its[0]["raw"] = "Tesla: buy 720, profit at 97406"
    p = plan()
    p["tickers"][0]["bullets"] = [{"label": "Setup", "text": "Target 974.06.", "source": "S1"}]
    V.build(its, asker(assemble=p, levels={"levels": [
        lv("TSLA", "support", 720), lv("TSLA", "target", 974.06)]}), "2026-12-20", OK_HEALTH)
    out = capsys.readouterr().out
    assert "tier 2 accepted TSLA 974.06" in out and "D2c TSLA" not in out


def test_exact_digits_line_is_v2_only(monkeypatch):
    for flag, want in (("", False), ("v2", True)):
        monkeypatch.setenv("DIGEST_FORMAT", flag)
        asked = []
        monkeypatch.setattr(D, "fetch_transcript", lambda vid: WS)
        monkeypatch.setattr(D, "ask_claude", lambda i, c: asked.append(i) or "ok")
        now = datetime.datetime.now(datetime.timezone.utc)
        D.summarize_video("c", {"id": "v", "title": "t", "published": now}, now)
        assert (D.V2_LEVELS_LINE in asked[0]) is want
        assert asked[0].startswith(D.SUMMARY_INSTRUCTIONS)


# ── amendment 3, step A: levels from the raw text ───────────────────────────

RAW = ("Let's look at Micron. Support is 720.69 and the target is 97406. Now Broadcom, we hold "
       "386.69 and then 540 273 within months. Palantir next, above 20958 we go to 25878.")


def check(level, quote, sym, raw=RAW):
    text = P.squash(raw)
    return P.check_quote(level, quote, sym, text, P.mentions(text))


def test_quote_must_be_in_the_source():
    assert check(720.69, "Support  is 720.69", "MU") == ("verbatim", "")     # spaces normalised
    assert check(720.69, "Support at 720.69", "MU") == (None, "quote not in source")


def test_number_must_be_in_the_quote():
    assert check(720.69, "Let's look at Micron.", "MU") == (None, "number not in quote")
    assert check(720, "Support is 720.69", "MU") == (None, "number not in quote")   # rounded


def test_quote_from_another_tickers_passage():
    assert check(386.69, "we hold 386.69", "AVGO")[0] == "verbatim"
    raw = "Micron is fine. Alphabet had a low of 259 last week. Apple too. Palantir goes to 25878."
    assert check(259, "a low of 259 last week", "PLTR", raw) == (
        None, "quote is in another ticker's passage")


def test_ambiguous_number_is_never_read():
    for level in (540, 540.73, 273):
        assert check(level, "and then 540 273 within months.", "AVGO")[0] is None
    assert check(540, "and then 540 273 within months.", "AVGO")[1] == "ambiguous number in quote"
    raw = "AMD can rally to 627.89. If we close above 627.89 89. it runs"
    assert check(627.89, "AMD can rally to 627.89.", "AMD", raw)[0] == "verbatim"   # clean elsewhere


def test_lost_decimal_needs_a_verbatim_level_of_the_same_ticker():
    its = items()
    its[0]["raw"] = RAW
    kept, dropped = guard(lv("MU", "support", 720.69), lv("MU", "target", 974.06),
                          lv("PLTR", "target", 258.78), its=its)
    assert [(k["symbol"], k["level"], k["verified"]) for k in kept] == [
        ("MU", 974.06, "digits"), ("MU", 720.69, "verbatim")]
    assert dropped[0][1].startswith("digits found, but no verbatim level")


def test_candidates_skip_what_is_not_a_price():
    text = "S&P 500 at 730, 3 to 5 weeks, 35% of 2026, 340s, 200 shares, Fib 58, 26949"
    assert [t for _, t in P.candidates(text)] == ["730", "58", "26949"]


def test_quotes_are_short_and_come_from_the_text():
    text = P.squash("word " * 60 + "at 376.79 " + "word " * 60)
    at = text.index("376.79")
    q = P.quote_at(text, at, at + 6)
    assert q in text and "376.79" in q and len(q.split()) <= P.QUOTE_WORDS


def test_same_verified_set_same_chart_even_without_a_prose_section():
    md = build(assemble=plan(tickers=[]), levels={"levels": TSLA})
    assert "## TSLA\n\n![TSLA price levels]" in md
    assert "price levels" not in M.md_to_speech(md, "youtube")
    a, _ = guard(*TSLA)
    b, _ = guard(*reversed(TSLA))
    assert L.chart_levels(a) == L.chart_levels(b)


def test_one_unreadable_source_is_reported_not_hidden():
    def ask(instructions, content):
        if "SOURCE: Traders Helping Traders:" in instructions and "raw caption" in instructions:
            return "sorry"
        return asker(levels={"levels": TSLA})(instructions, content)
    assert "*chart unavailable today*" in V.build(items(), ask, "2026-12-20", OK_HEALTH)


# ── amendment 4, F1: deterministic filters ──────────────────────────────────

@pytest.mark.parametrize("level,quote,why", [
    (253.543, "Micron stop at 253.543 minus 2.53", "more than 2 decimals"),
    (253.54, "Micron stop at 253.543 minus 2.53", "more than 2 decimals"),
    (600, "Micron, the low 600 area is in play", "approximate wording (area)"),
    (548.13, "Micron tested at 54813 roughly a month ago", "approximate wording (roughly)"),
    (600, "Micron 600 or the 620s", "approximate wording (620s)"),
])
def test_f1_filters(level, quote, why):
    how, reason = check(level, quote, "MU", quote)
    assert how and reason == "filtered: " + why


def test_f1_looks_three_words_away_and_judges_each_occurrence():
    raw = "Micron holds 720.69 and that could be about right. Micron sits around 700."
    assert check(720.69, "Micron holds 720.69 and that could be about right.", "MU", raw) == ("verbatim", "")
    its = items()
    its[0]["raw"] = "Palantir to the low 200 area. This 25878 area is next. Palantir, 25878 is resistance."
    kept, dropped = guard(lv("PLTR", "support", 200), lv("PLTR", "target", 258.78), its=its)
    assert [k["level"] for k in kept] == [258.78]          # 200 is not shown but still anchors
    assert dropped[0][1] == "filtered: approximate wording (area)"


def test_spacex_and_spcx_are_one_ticker():
    its = items()
    raw = "SpaceX holds 134.86 and 141.87, target 181.98."
    its[0]["raw"] = raw
    p = plan(tickers=[{"ticker": "SPACEX", "state": "bullish", "bullets": [
        {"label": "Setup", "text": "Holds support.", "source": "S1"}]}])
    md = V.build(its, asker(assemble=p, levels={"levels": [
        lv("SpaceX", "support", 134.86), lv("SPCX", "support", 141.87), lv("SPCX", "target", 181.98)]}),
        "2026-12-20", OK_HEALTH, trace="t.json")
    assert md.count("**SPCX** — Holds support.") == 1 and "**SPACEX**" not in md
    assert {k["symbol"] for k in json.load(open("t.json"))["kept"]} == {"SPCX"}


# ── amendment 4, F2: two readings must agree ────────────────────────────────

def two_reads(raw, first, second):
    """kept levels and {level: reason dropped}, from two different model answers."""
    it = dict(items()[0], raw=raw)
    answers, lock = [first, second], threading.Lock()

    def ask(prompt, _):
        with lock:
            return json.dumps(fake_levels(prompt, answers.pop()))
    kept = L.extract_levels([it], ask, 5, trace="levels.json")
    assert not answers                       # exactly two calls for the source
    got = json.load(open("levels.json"))
    return [(k["symbol"], k["level"]) for k in kept], {d["level"]: d["why"] for d in got["dropped"]}


APPLE = "Alphabet again. The upside for Apple: above 297.77 we go. Until Alphabet clears 329.59 it can fall."


def test_two_readings_that_agree():
    a = [lv("GOOGL", "target", 297.77), lv("GOOGL", "resistance", 329.59)]
    assert two_reads(APPLE, a, a) == ([("GOOGL", 329.59), ("GOOGL", 297.77)], {})


def test_two_readings_disagree_on_the_ticker():
    a = [lv("GOOGL", "target", 297.77), lv("GOOGL", "resistance", 329.59)]
    b = [lv("AAPL", "target", 297.77), lv("GOOGL", "resistance", 329.59)]
    kept, dropped = two_reads(APPLE, a, b)
    assert kept == [("GOOGL", 329.59)]
    assert "GOOGL 297.77" in dropped[297.77] and "AAPL 297.77" in dropped[297.77]


def test_two_readings_disagree_on_the_price():
    raw = "Micron support 720.69 and then 97406 is the target"
    it = dict(items()[0], raw=raw)
    label = {"symbol": "MU", "kind": "target", "note": ""}
    same, contested = L.agree(it, {2: dict(label, level=974.06)}, {2: dict(label, level=97.406)})
    assert not same and contested[0][1] == "contested: reading 1 MU 974.06, reading 2 MU 97.406"


def test_one_reading_misses_a_level():
    a = [lv("GOOGL", "target", 297.77), lv("GOOGL", "resistance", 329.59)]
    kept, dropped = two_reads(APPLE, a, a[1:])
    assert kept == [("GOOGL", 329.59)] and "not a level" in dropped[297.77]


def test_contested_once_but_agreed_elsewhere_is_kept():
    raw = "Micron has 720.69 as support. Micron above 720.69 runs."
    label = {"symbol": "MU", "kind": "support", "note": "", "level": 720.69}
    same, contested = L.agree(dict(items()[0], raw=raw), {1: label, 2: label}, {2: label})
    assert len(same) == 1 and len(same[0]["quotes"]) == 1 and not contested


# ── amendment 4, F3: display scope ──────────────────────────────────────────

def test_out_of_scope_ticker_is_one_stories_line_with_no_chart(monkeypatch):
    its = items()
    its[0]["raw"] = "Micron holds 718.35 and 720.69, target 974.06."
    p = plan(tickers=[{"ticker": "MU", "state": "bullish", "bullets": [
        {"label": "Setup", "text": "Holds 720.69.", "source": "S1"},
        {"label": "Thesis", "text": "Memory is tight.", "source": "S1"}]}])
    mu = {"levels": [lv("MU", "support", 718.35), lv("MU", "support", 720.69), lv("MU", "target", 974.06)]}
    md = V.build(its, asker(assemble=p, levels=mu), "2026-12-20", OK_HEALTH, trace="t.json")
    assert "## MU" not in md and "![MU" not in md and "**MU** — Memory is tight." in md
    assert not os.path.exists("charts/youtube/2026-12-20-MU.png")
    assert len(json.load(open("t.json"))["kept"]) == 3      # the gate sees the unscoped set


def test_out_of_scope_call_is_stored_but_not_shown():
    its = items()
    its[0]["raw"] += " $MU holds. A close above 720.69 goes to 974.06."
    its[0]["summary"] += " MU: a close above 720.69 goes to 974.06."
    mu = rec(ticker="MU", stance_quote="a close above 720.69", conditional_trigger="a close above 720.69",
             targets=[{"level": 974.06, "quote": "goes to 974.06"}], stops=[])
    md = V.build(its, asker(calls={"Wicked Stocks": {"recs": [rec(), mu]}}), "2026-12-20", OK_HEALTH)
    assert "New calls" not in md and "| Wicked Stocks |" not in md     # no table until stage 2
    calls = table([rec(), mu], its)
    assert "| TSLA |" in calls and "MU" not in calls
    stored = [json.loads(x) for x in open("ledger/rec_calls.jsonl")]
    assert {r["ticker"] for row in stored for r in row["recs"]} == {"TSLA", "MU"}


def test_workflow_never_touches_the_private_repo():
    wf = open(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows", "youtube-digest.yml")).read()
    assert "trading-data" not in wf and "TRADING_DATA_TOKEN" not in wf
