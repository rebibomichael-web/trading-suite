"""Close and day % next to the digest's tickers. Acceptance A1, A2, A4 of Mike's request
2027-01-01. Prices are mocked.

    python -m pytest -q tests/test_digest_prices.py
"""
import datetime
import json
import os
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import digest_prices as P          # noqa: E402
import digest_v2 as V              # noqa: E402
import make_audio as M             # noqa: E402

UTC = datetime.timezone.utc
DAY = "2026-12-30"                 # its session is 12-29, against 12-28
CLOSES = {
    "SPY": (738.58, 736.27), "QQQ": (678.67, 674.72), "TSLA": (385.83, 384.24),
    "SPCX": (154.47, 154.50), "ZETA": (36.55, 36.76), "FPS": (23.74, 22.84), "NFLX": (100, 100)}
TSLA, SPCX = "$384.24 ▼−0.41%", "$154.50 ▲0.02%"


def rows(symbol):
    if symbol not in CLOSES:
        raise OSError("404")
    before, last = CLOSES[symbol]
    return {"2026-12-24": 1.0, "2026-12-28": before, "2026-12-29": last, "2026-12-30": 999.0}


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(P, "fetch_closes", rows)


def story(name, text="Something happened."):
    return {"name": name, "text": text, "source": "S1"}


def build(stories=(), raw="", ticker="TSLA", index=True):
    items = [{"kind": "video", "id": "v", "who": "Ch", "title": "t", "url": "https://y/1",
              "date": "Dec 29", "summary": "", "raw": raw}]
    plan = {"tickers": [{"ticker": ticker, "state": "two-sided, volatile", "bullets": [
                {"label": "Setup", "text": "TSLA needs a close above its range.", "source": "S1"}]}],
            "index": {"state": "bounce attempt", "bullets": [
                {"label": "Setup", "text": "SPY leads, QQQ lags.", "source": "S1"}]} if index else None,
            "stories": list(stories)}
    with mock.patch.object(V, "assemble", lambda *a: plan), \
            mock.patch.object(V.L, "extract_levels", lambda *a: []), \
            mock.patch.object(V.C, "extract_rows", lambda *a: []):
        return V.build(items, None, DAY, None)


def test_a1_every_heading_once():
    md = build()
    assert f"## TSLA · {TSLA} · two-sided, volatile\n" in md
    assert "## SPY / QQQ · SPY $736.27 ▼−0.31% · QQQ $674.72 ▼−0.58% · bounce attempt\n" in md
    assert md.count("%") - md.count("%2") - md.count("%3") - md.count("%4") - md.count("%0") == 3


def test_a2_stories_once_on_first_mention():
    md = build([story("SpaceX risks"), story("SpaceX filing", "SPCX again."), story("Tesla news"),
                story("ZETA and FPS"), story("NFLX"), story("Tesla's SpaceX stake")])
    assert f"**SpaceX risks (SPCX)** · {SPCX} — " in md
    assert "**SpaceX filing** — SPCX again." in md
    assert "**Tesla news** — " in md                   # its heading already has it
    assert "**ZETA and FPS** · ZETA $36.76 ▲0.57% · FPS $22.84 ▼−3.79% — " in md
    assert "**NFLX** · $100.00 0.00% — " in md
    assert "**Tesla's SpaceX stake** — " in md
    assert md.count(SPCX) == md.count(TSLA) == 1


def test_a4_unresolved_has_no_price_and_is_counted(capsys):
    md = build([story("Anthropic compute deal"), story("RDDT"), story("NFLX")])
    assert "**Anthropic compute deal** — " in md and "**RDDT** — " in md
    out = capsys.readouterr().out
    assert "::warning::digest v2 prices: 2 shown without a price: RDDT (" in out
    assert "'Anthropic compute deal'" in out


def test_no_warning_when_everything_is_priced(capsys):
    build([story("NFLX")])
    assert "::warning::" not in capsys.readouterr().out


def test_total_price_failure_costs_only_the_prices(monkeypatch, capsys):
    monkeypatch.setattr(P, "Prices", mock.Mock(side_effect=[RuntimeError("x"), P.Prices()]))
    md = build([story("NFLX")])
    assert "## TSLA · two-sided, volatile" in md and "**NFLX** — " in md and "$" not in md
    assert "4 shown without a price" in capsys.readouterr().out


@pytest.mark.parametrize("name,source,want", [
    ("SPCE X launch", "", ["SPCX"]), ("SpaceX", "", ["SPCX"]),
    ("SPCE", "spce x is going public", []),            # SpaceX misheard, not Virgin Galactic
    ("SPCE", "Virgin Galactic flies", ["SPCE"]),
    ("Q QQ", "", ["QQQ"]),
    ("AI agents", "", []), ("AI", "", []), ("AI", "I like $AI here", ["AI"]),
    ("Trading strategy", "", []), ("BEAD subsidies", "", []), ("US strike", "", []),
    ("BTC", "$BTC", []), ("Bitcoin", "", []), ("ETH and SOL", "$ETH $SOL", []),
    ("NOW", "", []), ("NOW", "servicenow beat", ["NOW"]), ("OPEN", "$OPEN -77%", ["OPEN"]),
    ("MU earnings", "", ["MU"]), ("Semiconductors", "MU fell", []),
    ("S&P 500", "", []), ("Nasdaq", "", []), ("$HOOD and AMD", "", ["HOOD", "AMD"]),
    ("Short-term trend", "", []), ("Starlink", "", []), ("GOOG", "", ["GOOG"])])
def test_resolve(name, source, want):
    assert P.resolve(name, source) == want


def test_session_is_the_last_completed_one():
    days = ["2026-12-29", "2026-12-30", "2026-12-31"]
    at = lambda *a: datetime.datetime(*a, tzinfo=UTC)                                   # noqa: E731
    # nominal fire time 20:15 UTC = 15:15 in New York: today's row is not a close
    assert P.last_sessions(days, "2026-12-31", at(2026, 12, 31, 20, 15))[0] == "2026-12-30"
    # even if the day key already points past it
    assert P.last_sessions(days, "2027-01-01", at(2026, 12, 31, 20, 15))[0] == "2026-12-30"
    assert P.last_sessions(days, "2027-01-01", at(2027, 1, 1, 1, 20)) == ("2026-12-31", "2026-12-30")
    # 01-01 is a holiday: the next issue still shows 12-31
    assert P.last_sessions(days, "2027-01-02", at(2027, 1, 2, 1, 20))[0] == "2026-12-31"


def test_a_symbol_without_the_session_is_not_priced_from_an_older_one():
    p = P.Prices(["OLD"], DAY, fetch=lambda s: rows("SPY") if s == "SPY" else
                 {"2026-12-24": 5.0, "2026-12-28": 5.0})
    assert not p.tags and "OLD" in p.failed


def test_only_us_dollar_stocks_and_etfs(monkeypatch):
    monkeypatch.undo()
    def reply(currency, kind):
        r = {"meta": {"currency": currency, "instrumentType": kind}, "timestamp": [1798727400],
             "indicators": {"quote": [{"close": [389.99]}]}}
        m = mock.MagicMock()
        m.__enter__.return_value.read.return_value = json.dumps({"chart": {"result": [r]}}).encode()
        return mock.patch.object(P.urllib.request, "urlopen", return_value=m)
    with reply("USD", "EQUITY"):
        assert P.fetch_closes("TSLA") == {"2026-12-31": 389.99}
    for bad in (("USD", "CRYPTOCURRENCY"), ("ILS", "EQUITY")):
        with reply(*bad), pytest.raises(ValueError):
            P.fetch_closes("X")


def test_narration_is_unchanged():
    say = M.md_to_speech(build([story("ZETA and FPS"), story("NFLX")]), "youtube")
    assert "TSLA: two-sided, volatile." in say and "SPY and QQQ: bounce attempt." in say
    assert "$" not in say and "▼" not in say and "%" not in say
