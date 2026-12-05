#!/usr/bin/env python3
"""Daily CNBC Halftime Report summarizer.

Polls the show's podcast RSS feed for today's episode, transcribes it with
faster-whisper, summarizes with the Claude API, and writes the summary to
summary.md for the GitHub Actions workflow to deliver.

Exit codes: 0 = summary written (or no episode today — writes NO_EPISODE
marker instead), nonzero = real failure.
"""
import datetime
import os
import re
import subprocess
import sys
import time
import urllib.request

from halftime_day import halftime_day

FEED_URL = "https://feeds.simplecast.com/qltQrd_8"
POLL_MINUTES = 80          # show can post 1:07-1:50pm ET; covers EST/EDT drift
POLL_INTERVAL_SEC = 300
ANTHROPIC_MODEL = "claude-sonnet-5"

SUMMARY_PROMPT = """You are summarizing today's episode of CNBC's Halftime Report
(host Scott Wapner and the Investment Committee) from an auto-generated
transcript. Regular panelists include Josh Brown, Stephanie Link, Jim Lebenthal,
Joe Terranova, Jenny Harrington, Malcolm Etheridge, Kevin Simpson, Bill Baruch,
Shannon Saccocia, Jason Snipe, Rob Sechan, and Steve Weiss — the transcript may
misspell names (e.g. "Wopner" = Wapner); silently correct them.

Format the summary EXACTLY like this:
1. Title line: episode title and date.
2. "Overview:" — 2-3 plain, simple sentences on the episode's main themes.
3. A bullet list of who said what: one bullet per panelist/guest with their key
   calls, trades, price targets, and notable quotes. Include a bullet for any
   featured segments (Calls of the Day, Best Stocks in the Market, guest
   interviews) and always end with a Final Trades bullet listing each
   panelist's pick.
Be specific about tickers, numbers, and targets. Keep it tight and readable.

TRANSCRIPT:
"""


def fetch(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "halftime-summary/1.0"})
    return urllib.request.urlopen(req, timeout=timeout).read()


def find_todays_episode(target_date, limit=5):
    """Return (title, mp3_url) for the episode matching target_date, else None.
    Scans the newest `limit` items; None = the whole feed (back-catalog
    dispatch — the feed carries every episode since 2020)."""
    xml = fetch(FEED_URL).decode("utf-8", "ignore")
    m_d_yy = f"{target_date.month}/{target_date.day}/{target_date.strftime('%y')}"
    # digit-bounded, so 1/2/26 never matches an 11/2/26 title on a full scan
    date_re = re.compile(rf"(?<!\d){re.escape(m_d_yy)}(?!\d)")
    for item in re.findall(r"<item>.*?</item>", xml, re.S)[:limit]:
        title_m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", item)
        url_m = re.search(r'<enclosure[^>]*url="([^"]+)"', item)
        pub_m = re.search(r"<pubDate>(.*?)</pubDate>", item)
        if not (title_m and url_m and pub_m):
            continue
        title = title_m.group(1).strip()
        pub = datetime.datetime.strptime(
            pub_m.group(1).strip(), "%a, %d %b %Y %H:%M:%S %z"
        ).date()
        if date_re.search(title) or pub == target_date:
            return title, url_m.group(1).replace("&amp;", "&")
    return None


def transcribe(mp3_path):
    from faster_whisper import WhisperModel

    model = WhisperModel("small", device="cpu", compute_type="int8", cpu_threads=4)
    segments, _ = model.transcribe(mp3_path, language="en", vad_filter=True)
    return "\n".join(seg.text.strip() for seg in segments)


def _clean_credentials():
    """Strip whitespace/newlines that sneak into pasted secrets.

    A token pasted into GitHub with a line-wrap produces an invalid HTTP
    header ("Header has invalid value") — seen in the wild on this repo.
    """
    for var in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
        value = os.environ.get(var)
        if value:
            cleaned = "".join(value.split())
            if cleaned != value:
                print(f"Note: removed whitespace from {var}")
                os.environ[var] = cleaned


def ask_claude(instructions, content):
    """Run a summarization prompt via whichever credential is configured.

    ANTHROPIC_API_KEY        -> Claude API (pay-as-you-go)
    CLAUDE_CODE_OAUTH_TOKEN  -> Claude Code CLI using the user's Claude
                                subscription (no extra cost)
    """
    _clean_credentials()
    if os.environ.get("ANTHROPIC_API_KEY"):
        return _ask_api(instructions, content)
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return _ask_cli(instructions, content)
    raise RuntimeError(
        "Set the ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN repo secret"
    )


def _ask_api(instructions, content):
    import json

    body = json.dumps({
        "model": ANTHROPIC_MODEL,
        "max_tokens": 3000,
        "messages": [{"role": "user", "content": f"{instructions}\n\n{content}"}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "content-type": "application/json",
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
        },
    )
    resp = json.loads(urllib.request.urlopen(req, timeout=300).read())
    return "".join(block["text"] for block in resp["content"] if block["type"] == "text")


def _ask_cli(instructions, content):
    # The digest step's environment also holds X_BEARER_TOKEN. The Claude
    # subprocess does not need it, and must not receive it.
    env = os.environ.copy()
    env.pop("X_BEARER_TOKEN", None)
    result = subprocess.run(
        ["claude", "-p", f"{instructions}\n\nThe transcript follows on stdin."],
        input=content,
        capture_output=True,
        text=True,
        timeout=900,
        env=env,
    )
    if result.returncode != 0:
        # The CLI prints auth/API errors to stdout, not stderr.
        raise RuntimeError(
            f"claude CLI failed: {result.stdout[:500]} {result.stderr[:500]}".strip()
        )
    return result.stdout.strip()


def preflight_auth():
    """Fail fast on bad credentials before the ~20-min transcription."""
    reply = ask_claude("Reply with exactly: OK", "ping")
    print(f"Auth preflight passed ({reply[:20]!r})")


def summarize(transcript, title, show_date):
    # H-1 title-date fix (2026-11-29): the show date (America/New_York day key)
    # goes into the prompt; before this the model wrote its own "today" (often
    # the run's UTC date) into the title line.
    long_date = f"{show_date.strftime('%b')} {show_date.day}, {show_date.year}"
    return ask_claude(f"{SUMMARY_PROMPT}\nEpisode title: {title}"
                      f"\nShow date: {show_date.isoformat()} ({long_date})."
                      f"\nTitle line date: use exactly {long_date}, not today's date"
                      f" or any other date.", transcript)


def main():
    preflight_auth()
    # Optional override for back-catalog runs: HALFTIME_DATE=YYYY-MM-DD
    override = os.environ.get("HALFTIME_DATE", "").strip()
    if override:
        target = datetime.date.fromisoformat(override)
        episode = find_todays_episode(target, limit=None)
        if not episode:
            if os.environ.get("HALFTIME_SWEEP") == "1":
                # hourly catch-up sweep: a missing episode is a ledger row,
                # not a red run (the deliver step records it)
                open("summary.md", "w").write("NO_EPISODE")
                print(f"No episode found for {target} (sweep) — recording a no-episode row.")
                return
            print(f"No episode found for {target}", file=sys.stderr)
            sys.exit(1)
    else:
        # the job's one day key (HALFTIME_DAY, America/New_York) — PROV-HTDATE-01
        target = datetime.date.fromisoformat(halftime_day())
        deadline = time.time() + POLL_MINUTES * 60
        episode = find_todays_episode(target)
        while not episode and time.time() < deadline:
            print(f"Episode for {target} not posted yet; waiting...")
            time.sleep(POLL_INTERVAL_SEC)
            episode = find_todays_episode(target)
        if not episode:
            # Market holiday or preempted show — succeed quietly.
            open("summary.md", "w").write("NO_EPISODE")
            print(f"No episode for {target} after {POLL_MINUTES} min — assuming holiday.")
            return

    title, mp3_url = episode
    print(f"Episode: {title}")
    open("episode.mp3", "wb").write(fetch(mp3_url, timeout=300))
    print("Downloaded; transcribing (~20 min)...")
    transcript = transcribe("episode.mp3")
    print(f"Transcript: {len(transcript)} chars; summarizing...")
    summary = summarize(transcript, title, target)
    open("summary.md", "w").write(summary)
    open("transcript.txt", "w").write(transcript)
    print("Summary written to summary.md")


if __name__ == "__main__":
    main()
