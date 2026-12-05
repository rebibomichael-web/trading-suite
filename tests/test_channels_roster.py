"""Y-4: CHANNELS single source + label/author mismatch WARN.

Run (both interpreters; the cron uses the venv):
    .venv/bin/python -m unittest tests.test_channels_roster -v
    python3 -m unittest tests.test_channels_roster -v
"""
import datetime
import io
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import fetch_youtube_transcripts as F  # noqa: E402
import youtube_digest as D  # noqa: E402

NOW = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


def feed_xml(author_block):
    """Minimal YouTube Atom feed; author_block is inserted verbatim."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">
 <title>channel title</title>
 {author_block}
 <entry>
  <yt:videoId>vid00000001</yt:videoId>
  <title>A video</title>
  <author><name>ENTRY-LEVEL AUTHOR MUST NOT BE READ FIRST</name></author>
  <published>{NOW.isoformat()}</published>
  <media:group><media:description>desc</media:description></media:group>
 </entry>
</feed>"""


def author(name):
    return f"<author>\n  <name>{name}</name>\n  <uri>https://x</uri>\n </author>"


class SingleSource(unittest.TestCase):
    def test_fetcher_uses_digest_dict(self):
        self.assertIs(F.CHANNELS, D.CHANNELS)

    def test_no_literal_in_fetcher(self):
        with open(F.__file__) as fh:
            src = fh.read()
        self.assertIsNone(re.search(r"^CHANNELS\s*=", src, re.M))

    def test_digest_holds_the_only_literal(self):
        with open(D.__file__) as fh:
            self.assertEqual(len(re.findall(r"^CHANNELS\s*=\s*\{", fh.read(), re.M)), 1)


class ParseAndCompare(unittest.TestCase):
    def test_match(self):
        f = F.parse_feed(feed_xml(author("Wicked Stocks")))
        self.assertEqual(f.author, "Wicked Stocks")
        self.assertEqual(len(f), 1)                   # videos still parsed
        self.assertTrue(F.author_matches("Wicked Stocks", f.author))

    def test_case_space_only_is_match(self):
        f = F.parse_feed(feed_xml(author("  wicked   STOCKS \n")))
        self.assertTrue(F.author_matches("Wicked Stocks", f.author))

    def test_html_entity_author(self):
        f = F.parse_feed(feed_xml(author("Matt Pocius on Tesla Stock &amp; Money")))
        self.assertTrue(F.author_matches("Matt Pocius on Tesla Stock & Money", f.author))

    def test_real_mismatch(self):
        f = F.parse_feed(feed_xml(author("Fundstrat Capital")))
        self.assertFalse(F.author_matches("Fundstrat", f.author))   # no prefix match

    def test_decoration_is_mismatch_without_override(self):
        # a label with no EXPECTED_AUTHOR entry: trim+casefold only, so a decoration WARNs
        self.assertNotIn("Wicked Stocks", D.EXPECTED_AUTHOR)
        self.assertFalse(F.author_matches("Wicked Stocks", "Wicked Stocks \U0001090A "))


class KaspaOverride(unittest.TestCase):
    """Y-4 (b), Mike 2026-12-06: exact expected-author override, Kaspa Silver only."""
    KASPA = "Kaspa Silver \U0001090a "      # U+0020 U+1090A U+0020 tail, as fetched 12-06

    def test_override_is_kaspa_only_and_exact_string(self):
        self.assertEqual(D.EXPECTED_AUTHOR, {"Kaspa Silver": self.KASPA})
        self.assertEqual([hex(ord(c)) for c in self.KASPA[-3:]], ["0x20", "0x1090a", "0x20"])
        self.assertTrue(set(D.EXPECTED_AUTHOR) <= set(D.CHANNELS))

    def test_override_matches_via_parsed_feed(self):
        f = F.parse_feed(feed_xml(author(self.KASPA)))
        self.assertEqual(f.author, self.KASPA)
        self.assertTrue(F.author_matches("Kaspa Silver", f.author))

    def test_other_authors_still_mismatch(self):
        for other in ("Kaspa Silver",                 # undecorated: no fallback to trim+casefold
                      "Kaspa Silver \U0001090a",      # trailing space dropped
                      "kaspa silver \U0001090a ",     # case differs
                      "Kaspa Silver \U0001090b ",     # different letter
                      "Somebody Else"):
            self.assertFalse(F.author_matches("Kaspa Silver", other), repr(other))
        self.assertFalse(F.author_matches("Kaspa Silver", None))

    def test_missing_author(self):
        f = F.parse_feed(feed_xml(""))
        self.assertIsNone(f.author)
        self.assertFalse(F.author_matches("Wicked Stocks", f.author))
        self.assertEqual(len(f), 1)


class RunSummary(unittest.TestCase):
    """Drive main() with fixture feeds per channel id (no network, no git)."""

    def run_main(self, authors):
        """authors: {channel label: author block or Exception}; others match."""
        ids = {cid: lbl for lbl, cid in F.CHANNELS.items()}

        def fake_feed(cid):
            lbl = ids[cid]
            blk = authors.get(lbl, author(D.EXPECTED_AUTHOR.get(lbl, lbl)))
            if isinstance(blk, Exception):
                raise blk
            return F.parse_feed(feed_xml(blk).replace("vid00000001", cid[-11:]))

        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as repo, \
             mock.patch.object(F, "fetch_feed", side_effect=fake_feed), \
             mock.patch.object(F, "fetch_transcript", return_value="words"), \
             mock.patch.object(F, "update_prices", return_value=None), \
             mock.patch.object(F, "commit_and_push"), \
             mock.patch.object(F.time, "sleep"), \
             mock.patch.object(sys, "argv", ["x", "--repo", repo, "--no-git"]), \
             redirect_stdout(out), redirect_stderr(err):
            F.main()
            saved = sorted(os.listdir(os.path.join(repo, F.TRANSCRIPT_DIR)))
        return out.getvalue(), err.getvalue(), saved

    def test_all_match(self):
        out, err, _ = self.run_main({})
        self.assertIn("Roster check: 8 channels, 0 mismatched, 0 unverified", out)
        self.assertNotIn("channel-mismatch", err)

    def test_case_space_only(self):
        out, err, _ = self.run_main({"Wicked Stocks": author(" wicked  stocks ")})
        self.assertIn("8 channels, 0 mismatched", out)
        self.assertNotIn("channel-mismatch", err)

    def test_real_mismatch_warns_counts_still_fetches(self):
        cid = F.CHANNELS["Fundstrat"]
        out, err, saved = self.run_main({"Fundstrat": author("Somebody Else")})
        self.assertIn(f"WARN channel-mismatch: label=Fundstrat id={cid} "
                      f"author=Somebody Else", err)
        self.assertIn("8 channels, 1 mismatched (Fundstrat)", out)
        self.assertIn(f"{cid[-11:]}.txt", saved)        # WARN only, still fetch
        self.assertEqual(len(saved), 8)

    def test_kaspa_live_author_is_not_a_mismatch(self):
        out, err, _ = self.run_main({"Kaspa Silver": author("Kaspa Silver \U0001090a ")})
        self.assertIn("Roster check: 8 channels, 0 mismatched, 0 unverified", out)
        self.assertNotIn("channel-mismatch", err)

    def test_kaspa_different_author_still_warns(self):
        cid = F.CHANNELS["Kaspa Silver"]
        out, err, saved = self.run_main({"Kaspa Silver": author("Kaspa Silver")})
        self.assertIn(f"WARN channel-mismatch: label=Kaspa Silver id={cid} "
                      f"author=Kaspa Silver", err)
        self.assertIn("8 channels, 1 mismatched (Kaspa Silver)", out)
        self.assertEqual(len(saved), 8)                 # WARN only, still fetch

    def test_missing_author(self):
        cid = F.CHANNELS["Kaspa Silver"]
        out, err, saved = self.run_main({"Kaspa Silver": ""})
        self.assertIn(f"WARN channel-mismatch: label=Kaspa Silver id={cid} "
                      f"author=MISSING", err)
        self.assertIn("1 mismatched (Kaspa Silver)", out)
        self.assertEqual(len(saved), 8)

    def test_feed_error_is_unverified_not_mismatch(self):
        out, err, _ = self.run_main({"Wicked Stocks": RuntimeError("down"),
                                     "Fundstrat": author("X")})
        self.assertIn("8 channels, 1 mismatched (Fundstrat), 1 unverified", out)


if __name__ == "__main__":
    unittest.main()
