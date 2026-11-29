"""H-1 title-date fix (F3): the summary prompt carries the show date for the title line.

Offline: ask_claude is stubbed; no network, no Claude call.
Criteria: swing_project docs/findings/H1_TITLE_DATE_FIX_CRITERIA_20261129.md (frozen c432e01).

    python -m unittest tests.test_halftime_title_date -v
"""
import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import halftime_pipeline as HP  # noqa: E402


class TitleDatePrompt(unittest.TestCase):
    def render(self, show_date, title="Halftime Report 11/30/26"):
        seen = {}

        def fake(prompt, transcript):
            seen["prompt"], seen["transcript"] = prompt, transcript
            return "ok"
        real, HP.ask_claude = HP.ask_claude, fake
        try:
            HP.summarize("TRANSCRIPT", title, show_date)
        finally:
            HP.ask_claude = real
        return seen

    def test_show_date_in_title_instruction(self):
        p = self.render(datetime.date(2026, 11, 30))["prompt"]
        line = [ln for ln in p.splitlines() if ln.startswith("Title line date:")]
        self.assertEqual(len(line), 1)
        self.assertIn("Nov 30, 2026", line[0])
        self.assertIn("2026-11-30", p)

    def test_otherwise_identical_to_pre_fix_rendering(self):
        title = "Halftime Report 11/30/26"
        seen = self.render(datetime.date(2026, 11, 30), title)
        before = f"{HP.SUMMARY_PROMPT}\nEpisode title: {title}"   # the pre-fix expression, verbatim
        self.assertTrue(seen["prompt"].startswith(before))
        added = seen["prompt"][len(before):].split("\n")
        self.assertEqual(added, ["", "Show date: 2026-11-30 (Nov 30, 2026).",
                                 "Title line date: use exactly Nov 30, 2026, not today's date or any other date."])
        self.assertEqual(seen["transcript"], "TRANSCRIPT")

    def test_single_digit_day(self):
        p = self.render(datetime.date(2026, 12, 4))["prompt"]
        self.assertIn("use exactly Dec 4, 2026,", p)


if __name__ == "__main__":
    unittest.main()
