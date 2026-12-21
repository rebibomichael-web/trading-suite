#!/usr/bin/env python3
"""Daily YouTube digest: simple summaries of new videos from followed channels.

For each channel, lists recent videos from the channel RSS feed. If that feed
fails or returns nothing, lists the channel's uploads playlist with yt-dlp
instead (flat listing, approximate upload dates; not the RSS endpoint). If
that also fails, uses the Dell feed snapshot. Finds videos not yet seen, pulls the auto-generated
captions, and asks Claude for a short plain-language summary (no per-speaker
breakdown). Writes digest.md for the workflow to deliver, and updates
summaries/youtube/state.json so videos are only summarized once.

To keep cost bounded, only MAX_PER_CHANNEL videos are summarized per channel
per run. Any surplus is remembered in state["pending"] and summarized on a
later run (oldest first), so a busy day or a skipped run never silently drops
videos. Unseen videos stay eligible back through CATCHUP_DAYS, so a multi-day
feed outage does not permanently drop them once a listing works again.

Exit codes: 0 = digest written (or NOTHING if there is nothing new at all —
no videos and no X posts), nonzero = real failure. X failures never fail
the run: the digest still ships, with one line "X posts unavailable".
"""
import datetime
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request

from halftime_pipeline import ask_claude, preflight_auth
from digest_day import digest_day
from x_posts import collect_x_posts, unavailable_section

CHANNELS = {
    "Brighter with Herbert": "UC4DBLlq1x0AKmip1QJUcbXg",
    "Matt Pocius on Tesla Stock & Money": "UCF1iS7Bp9_hsQphNF6o8qwQ",
    "Fundstrat": "UCcBzKSM4A-pIHMJWSnxmi_g",
    "Fundstrat Capital": "UCQxFhbPxp6VtAMGEF8OWG5g",
    "Mr. FIRED Up Wealth": "UCqqHGGPbhISeKkpEx8676sw",
    "Kaspa Silver": "UCv8-2oyrfqDigJAKjZ_RCzQ",
    "Wicked Stocks": "UCQSiWKh7o9oRtApc4YjRssg",
    "Traders Helping Traders": "UCMno7bbQKigk6RxiO0uv78g",
    "Rey Jay's Trades": "UClGy2KQicZBAcNWVk1pOKYA",
}

# Y-4 (b), Mike 2026-12-06: explicit expected feed <author><name> for a label
# whose channel display name is decorated. EXACT string match, no normalising:
# any other author for that label (the undecorated name included) still WARNs.
# Labels absent here use the trim+casefold rule. Keep to entries Mike ruled.
EXPECTED_AUTHOR = {
    "Kaspa Silver": "Kaspa Silver \U0001090a ",   # trailing U+1090A + space, as fetched 12-06
}

STATE_PATH = "summaries/youtube/state.json"
FEED_SNAPSHOT_PATH = os.path.join("feeds", "youtube_feed.json")
MAX_PER_CHANNEL = 3          # cost guard: videos summarized per channel per run
FIRST_RUN_WINDOW_H = 36      # without state, only look this far back
WINDOW_DAYS = 4              # coverage: an unseen video older than this, and not
                             # yet pending, is MISSING. The digest intakes further
                             # than this (CATCHUP_DAYS); do not widen WINDOW_DAYS
                             # or the coverage pass rule changes with it.
CATCHUP_DAYS = 14            # with state, queue unseen videos back through here.
                             # Covers a ~10-day RSS outage plus a few days of
                             # slack. Older than this stays dropped: quiet
                             # channels' RSS pages go back months, and the
                             # pending cap is what bounds a real backlog.
PENDING_CAP_PER_CHANNEL = 30  # bound the carry-over backlog so state can't grow forever
NEW_CHANNEL_BACKFILL = 5     # Y-5 (Mike 2026-12-05): a channel added to CHANNELS
                             # starts with its latest 5 unseen videos, not the
                             # 14-day CATCHUP window (which would queue ~10 nights
                             # of old videos ahead of its fresh ones). Deeper
                             # history: the manual youtube-backfill workflow.
YTDLP_LIST_LIMIT = 40        # first page of the uploads playlist is ~30; 40 covers
                             # CATCHUP_DAYS on a channel posting about twice a day
SNAPSHOT_MAX_AGE_H = 72      # per-channel: a snapshot channel whose feed last
                             # succeeded longer ago than this is LABELLED stale
                             # (never omitted — ruled 2026-09-17)
GRACE_HOURS = 40             # wait this long for captions before settling for the description

SUMMARY_INSTRUCTIONS = (
    "Summarize this YouTube video transcript in SIMPLE terms for a busy "
    "investor. Write 2-6 plain sentences: what the video is about and the "
    "main takeaways or calls. Be specific about tickers, price targets, and "
    "numbers. No per-speaker breakdown, no headers, no bullet lists — just "
    "the sentences. If the transcript is very short (a Short/clip), one or "
    "two sentences suffice."
)

# v2 layout only: its source guard compares levels with the transcript, so a
# rounded level (292 for 292.12) is dropped or, worse, matches another number.
V2_LEVELS_LINE = (
    " Copy every price level digit for digit from the transcript: never round, "
    "shorten or write 'about' for a level the speaker gives exactly. Captions "
    "often lose the decimal point (34678 means 346.78); write such a level "
    "with its point and all its digits."
)

FALLBACK_INSTRUCTIONS = (
    "Captions were unavailable for this YouTube video, so summarize what it "
    "is about in 1-3 plain sentences using ONLY its title and description "
    "below. Do not invent specifics that are not stated."
)

OVERVIEW_INSTRUCTIONS = (
    "Below are today's per-video summaries from the investor YouTube channels "
    "I follow. Write ONE tight TL;DR paragraph (3-6 sentences; two paragraphs "
    "only if the videos split into genuinely unrelated threads) that "
    "synthesizes ACROSS them the way a sharp market-brief editor would: find "
    "the through-line or tension of the day, play theses against their "
    "counterweights, keep the concrete numbers (price targets, unit counts, "
    "odds, dates, levels), and attribute claims briefly to their channel or "
    "video. Opinionated connective framing is welcome ('the skeptical "
    "counterweight', 'the palate cleanser') but NEVER invent facts that are "
    "not in the summaries. No headers, no bullet lists — flowing prose only. "
    "If an X posts section is appended, mention it only when it adds a "
    "concrete ticker, level, or call the videos do not already cover."
)


def load_state():
    """Load state, tolerating a missing or corrupt file (a truncated write
    must not brick every future run)."""
    data = {}
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH) as fh:
                data = json.load(fh)
        except (ValueError, OSError) as e:
            print(f"WARN: state.json unreadable ({e!r}); starting fresh")
            data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("seen", [])
    data.setdefault("pending", [])
    return data


def save_state(state):
    """Persist state atomically: write a temp file then rename, so a crash
    mid-write leaves the previous good state intact."""
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    state["seen"] = state["seen"][-500:]
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=0)
    os.replace(tmp, STATE_PATH)


def fetch_feed(channel_id):
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    xml = urllib.request.urlopen(url, timeout=30).read().decode("utf-8", "ignore")
    videos = []
    for entry in re.findall(r"<entry>.*?</entry>", xml, re.S):
        vid = re.search(r"<yt:videoId>([^<]+)</yt:videoId>", entry)
        title = re.search(r"<title>([^<]+)</title>", entry)
        pub = re.search(r"<published>([^<]+)</published>", entry)
        desc = re.search(r"<media:description>(.*?)</media:description>", entry, re.S)
        if not (vid and title and pub):
            continue
        try:
            published = datetime.datetime.fromisoformat(pub.group(1))
        except ValueError:
            # one malformed timestamp shouldn't drop the whole channel
            continue
        videos.append({
            "id": vid.group(1),
            "title": html.unescape(title.group(1)),
            "published": published,
            "description": html.unescape(desc.group(1).strip()) if desc else "",
        })
    return videos


def videos_from_flat_entries(entries):
    """Map a yt-dlp flat uploads-playlist result onto the feed dict shape.

    Entries without an id or a timestamp are skipped: the digest windows on
    published time, and a flat listing only carries one when approximate_date
    is enabled. Timestamps from that mode are day-granular ("3 days ago"),
    which is enough to admit or reject a video at the CATCHUP_DAYS horizon.
    """
    videos = []
    for entry in entries or []:
        if not entry or not entry.get("id") or not entry.get("timestamp"):
            continue
        try:
            published = datetime.datetime.fromtimestamp(
                int(entry["timestamp"]), datetime.timezone.utc)
        except (TypeError, ValueError, OSError):
            continue
        desc = entry.get("description") or ""
        videos.append({
            "id": entry["id"],
            "title": entry.get("title") or entry["id"],
            "published": published,
            "description": desc.strip() if isinstance(desc, str) else "",
        })
    return videos


def list_via_ytdlp(channel_id, limit=YTDLP_LIST_LIMIT):
    """Recent uploads via yt-dlp's flat listing of the channel uploads playlist.

    The playlist id is the channel id with UC replaced by UU — the same list
    the /videos tab is built from, requested directly. The tab page itself is
    not a reliable latest-uploads list: on 2026-11-10 Fundstrat's /videos tab
    contained 1 of its 5 newest RSS videos, while this playlist contained all
    5. One request, no download and no player JS. Dates come from youtubetab's
    approximate_date (the relative "N days ago" label), so they are day-granular.
    Raises if yt-dlp itself fails; an empty list means nothing usable came back.
    """
    import yt_dlp
    if not (channel_id.startswith("UC") and len(channel_id) > 2):
        raise ValueError(f"not a YouTube channel id: {channel_id!r}")
    url = f"https://www.youtube.com/playlist?list=UU{channel_id[2:]}"
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": True,
        "playlistend": limit,
        "extractor_args": {"youtubetab": {"approximate_date": [""]}},
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    return videos_from_flat_entries(info.get("entries"))


def resolve_channel_videos(channel, channel_id, snapshot, snap_meta):
    """List one channel's recent videos and say which source answered.

    Order: live RSS, then the yt-dlp uploads playlist when the feed fails or
    returns nothing, then the Dell snapshot. Returns
    (videos, source, note). videos is None only when every source failed
    (source "unavailable"); an empty list means the listings succeeded and
    the channel has nothing to show.
    """
    feed_error = None
    try:
        videos = fetch_feed(channel_id)
    except Exception as e:
        feed_error = e
        videos = None
    if videos:
        print(f"{channel}: {len(videos)} video(s) via live RSS")
        return videos, "live", ""

    if feed_error is not None:
        print(f"{channel}: live feed failed ({feed_error!r}) — "
              f"listing the uploads playlist with yt-dlp")
    else:
        print(f"{channel}: live feed returned nothing — "
              f"listing the uploads playlist with yt-dlp")

    ytdlp_error = None
    try:
        listed = list_via_ytdlp(channel_id)
    except Exception as e:
        ytdlp_error = e
        listed = None
        print(f"{channel}: yt-dlp listing failed ({e!r})")
    if listed:
        print(f"{channel}: {len(listed)} video(s) via yt-dlp")
        return listed, "yt-dlp", ""
    if ytdlp_error is None:
        print(f"{channel}: yt-dlp returned nothing")

    if channel in snapshot:
        note = (snap_meta.get(channel) or {}).get("stale_note", "")
        print(f"{channel}: using the Dell feed snapshot {note}".rstrip())
        return snapshot[channel], "snapshot", note

    if feed_error is not None or ytdlp_error is not None:
        print(f"{channel}: feed error {feed_error!r} (no usable snapshot)")
        return None, "unavailable", ""
    return [], "yt-dlp", ""


def load_feed_snapshot(now=None):
    """Feed snapshot committed daily by the Dell fetcher
    (scripts/fetch_youtube_transcripts.py). Lets the digest keep working when
    YouTube blocks RSS requests from GitHub's runner IPs (observed 2026-07-14:
    404 on every channel feed, two days running).

    Returns (channels, meta):
      channels[name] -> list of video dicts (id/title/published/description)
      meta[name]     -> {"last_ok": datetime|None, "consecutive_errors": int,
                         "last_error": str|None, "stale_note": str}
    Staleness is PER CHANNEL, gated on meta[name].last_ok (the fetcher's
    provenance since d00a9a7), not on the file's top-level fetched_at: a
    channel whose feed last succeeded more than SNAPSHOT_MAX_AGE_H ago is still
    returned, with a non-empty stale_note the caller must surface. A legacy
    file (no "meta" block) treats fetched_at as every channel's last_ok, which
    is what that format meant. Missing/corrupt file -> ({}, {})."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        with open(FEED_SNAPSHOT_PATH) as fh:
            snap = json.load(fh)
        raw_channels = snap.get("channels", {})
        if not isinstance(raw_channels, dict):
            return {}, {}
    except (OSError, ValueError, AttributeError):
        return {}, {}
    try:
        fetched = datetime.datetime.fromisoformat(snap.get("fetched_at"))
    except (ValueError, TypeError):
        fetched = None
    raw_meta = snap.get("meta") if isinstance(snap.get("meta"), dict) else {}

    channels = {}
    for name, vids in raw_channels.items():
        parsed = []
        for v in vids:
            try:
                parsed.append({
                    "id": v["id"],
                    "title": v["title"],
                    "published": datetime.datetime.fromisoformat(v["published"]),
                    "description": v.get("description", ""),
                })
            except (KeyError, TypeError, ValueError):
                continue
        channels[name] = parsed

    meta = {}
    for name in set(channels) | set(raw_meta):
        m = raw_meta.get(name)
        if m is None:
            # legacy snapshot: presence == fetched at fetched_at
            last_ok = fetched if name in channels else None
            errors, last_error = 0, None
        else:
            try:
                last_ok = datetime.datetime.fromisoformat(m.get("last_ok"))
            except (ValueError, TypeError):
                last_ok = None
            errors = int(m.get("consecutive_errors") or 0)
            last_error = m.get("last_error")
        if last_ok is None:
            note = "(feed stale, last ok unknown)"
        else:
            age = now - last_ok
            note = (f"(feed stale {max(age.days, 1)}d)"
                    if age > datetime.timedelta(hours=SNAPSHOT_MAX_AGE_H) else "")
        meta[name] = {"last_ok": last_ok, "consecutive_errors": errors,
                      "last_error": last_error, "stale_note": note}
    return channels, meta


def transcript_path(video_id):
    return os.path.join("transcripts", "youtube", f"{video_id}.txt")


def ask_claude_link(label, title, body):
    """A tappable "ask a question" shortcut. GitHub issues can't host real
    buttons, but a pre-filled new-issue link is one tap away: the @claude
    mention, video context, and links are pre-filled — the reader only types
    the question. The Q&A workflow (claude.yml) triggers on owner-opened
    issues containing @claude, with the full transcript archive available."""
    repo = os.environ.get("GITHUB_REPOSITORY", "rebibomichael-web/trading-suite")
    return (f"*[{label}](https://github.com/{repo}/issues/new"
            f"?title={urllib.parse.quote(title)}"
            f"&body={urllib.parse.quote(body)})*")


def fetch_transcript(video_id):
    """Return the transcript text for a video.

    Prefers a transcript pre-fetched on a residential IP (e.g. the Dell, via
    scripts/fetch_youtube_transcripts.py) and committed to
    transcripts/youtube/<id>.txt — this sidesteps YouTube's block on caption
    requests from cloud IPs like GitHub's runners. Only if no pre-fetched file
    exists does it fetch directly (optionally through a Webshare residential
    proxy when WEBSHARE_PROXY_USERNAME/PASSWORD are set), caching the result in
    the same raw-text file for reuse and audit."""
    cached = transcript_path(video_id)
    if os.path.exists(cached):
        with open(cached) as fh:
            text = fh.read().strip()
        if text:
            return text

    from youtube_transcript_api import YouTubeTranscriptApi

    user = os.environ.get("WEBSHARE_PROXY_USERNAME")
    password = os.environ.get("WEBSHARE_PROXY_PASSWORD")
    if user and password:
        from youtube_transcript_api.proxies import WebshareProxyConfig
        api = YouTubeTranscriptApi(
            proxy_config=WebshareProxyConfig(proxy_username=user,
                                             proxy_password=password))
    else:
        api = YouTubeTranscriptApi()
    snippets = api.fetch(video_id)
    text = " ".join(s.text for s in snippets)

    os.makedirs(os.path.dirname(cached), exist_ok=True)
    with open(cached, "w") as fh:
        fh.write(text)
    return text


def summarize_video(channel, v, now):
    """Summarize one video. Returns (status, section):
      ("ok", section)  — summary produced; caller marks the video seen.
      ("defer", None)  — no transcript yet and the video is younger than
                          GRACE_HOURS; caller keeps it pending so a later run
                          (after the next Dell fetch) can use the real
                          transcript instead of burning a shallow fallback.
      ("retry", None)  — Claude was unreachable; caller keeps it pending.

    Only once the grace period has passed does a missing transcript fall back
    to the title/description summary and count as done.
    """
    url = f"https://www.youtube.com/watch?v={v['id']}"
    date = v["published"].strftime("%b %d")

    transcript = None
    try:
        transcript = fetch_transcript(v["id"])
    except Exception as e:
        print(f"{channel} / {v['title']}: no transcript ({e!r})")
        transcript = None

    if transcript is None:
        age = now - v["published"]
        if age < datetime.timedelta(hours=GRACE_HOURS):
            print(f"{channel} / {v['title']}: no transcript yet "
                  f"({age.total_seconds() / 3600:.0f}h old) — deferring until "
                  f"the next transcript fetch")
            return "defer", None

    try:
        if transcript:
            summary = ask_claude(
                f"{SUMMARY_INSTRUCTIONS}{V2_LEVELS_LINE if _v2_enabled() else ''}"
                f"\nChannel: {channel}\n"
                f"Video title: {v['title']}",
                transcript,
            )
        elif v.get("description"):
            gist = ask_claude(
                f"{FALLBACK_INSTRUCTIONS}\n"
                f"Channel: {channel}\nVideo title: {v['title']}",
                v["description"][:4000],
            )
            summary = f"{gist}\n\n*(based on the video description — captions unavailable)*"
        else:
            summary = ("*No captions or description available — "
                       "watch via the link above.*")
    except Exception as e:
        # Claude itself failed — transient. Leave the video pending to retry.
        print(f"{channel} / {v['title']}: summary generation failed, will retry: {e!r}")
        return "retry", None

    if not summary:
        return "retry", None
    v["summary"], v["transcript"] = summary, transcript      # read by the v2 layout
    ask = ask_claude_link(
        "💬 Ask Claude about this video",
        f"Q: {v['title'][:70]}",
        f"@claude Regarding \"{v['title']}\" by {channel} ({url}):\n\n",
    )
    note = v.get("feed_note") or ""
    return "ok", (
        f"### [{v['title']}]({url})\n"
        f"**{channel}** · {date}" + (f" · *{note}*" if note else "") +
        f"\n\n{summary}\n\n{ask}\n"
    )


ROSTER_START, ROSTER_END = "<!-- roster -->", "<!-- /roster -->"


def roster_footer(feed_status, snap_meta, seen, new_pending, summarized_now,
                  now, day, health=None):
    """Y-6: every CHANNELS entry STATED, so an absent channel reads as
    "unavailable"/"quiet" rather than vanishing. Classification is
    youtube_coverage.classify_channel — the one roster classifier — applied to
    the videos this run already fetched (no second feed walk). Dell provenance
    (feed last OK / consecutive errors / last error) comes from the snapshot's
    meta for every channel, whatever source the digest used. Wrapped in
    ROSTER_START/END so make_audio can drop it from narration.

    health: optional dict, filled with the totals digest_v2.render_health needs."""
    from youtube_coverage import DEFAULT_DAYS, classify_channel, summarized_ids
    digested = summarized_ids()
    digested.update({vid: (day, kind) for vid, kind in summarized_now.items()})
    pending = {p.get("id") for p in new_pending}
    cutoff = now - datetime.timedelta(days=DEFAULT_DAYS)
    rows = []
    h = {"total": len(CHANNELS), "fetched": 0, "errors": 0, "queued": 0,
         "missing": 0, "stale": 0}
    for channel in CHANNELS:
        videos, source, note = feed_status.get(channel, (None, "unavailable", ""))
        m = snap_meta.get(channel, {})
        last_ok = m.get("last_ok")
        errs = m.get("consecutive_errors", 0)
        err_txt = f"{errs} ({m['last_error']})" if errs and m.get("last_error") else str(errs)
        h["errors"] += errs
        h["fetched"] += source in ("live", "yt-dlp")
        h["stale"] += bool(note)
        if not m:
            last_ok_txt, err_txt = "— (not in snapshot)", "—"
        elif last_ok is None:
            last_ok_txt = "unknown"
        else:
            last_ok_txt = last_ok.strftime("%Y-%m-%d %H:%M")
        if videos is None:
            rows.append(f"| {channel} | — | — | — | — | — | unavailable | "
                        f"{last_ok_txt} | {err_txt} |")
            continue
        c = classify_channel(videos, cutoff, now, digested, pending, seen)
        last_up = c["last_upload"].strftime("%Y-%m-%d") if c["last_upload"] else "none"
        h["queued"] += c["queued"]
        h["missing"] += c["missing"]
        feed = f"{source} {note}".strip()
        rows.append(f"| {channel} | {last_up} | {c['published']} | "
                    f"{c['transcript'] + c['fallback']} ({c['transcript']}T/{c['fallback']}D) | "
                    f"{c['queued']} | {c['missing']} | {feed} | {last_ok_txt} | {err_txt} |")
    body = [
        f"**Channel roster** — all {len(CHANNELS)} followed channels, "
        f"{DEFAULT_DAYS}-day window. Feed = what this run read (live RSS, the "
        f"yt-dlp uploads playlist when RSS fails or is empty, or the Dell snapshot); "
        f"Feed last OK / Errors = the Dell fetcher's provenance.",
        "",
        "| Channel | Last upload | Published | Summarized | Queued | Missing | "
        "Feed | Feed last OK | Errors |",
        "|---|---|---|---|---|---|---|---|---|",
        *rows]
    if health is not None:
        health.update(h, table="\n".join(body))
    return "\n".join([ROSTER_START, "", "---", "", *body, ROSTER_END, ""])


def _v2_enabled():
    """D9: the new layout is opt-in. Anything but "v2" keeps the old format."""
    return os.environ.get("DIGEST_FORMAT", "").strip().lower() == "v2"


def _v2_digest(videos, x_result, day, health):
    """The v2 markdown, or None when it cannot be built. The caller then writes
    the old format, so v2 can never cost an issue."""
    try:
        import digest_v2
        items = [{"kind": "video", "id": v["id"], "who": channel, "title": v["title"],
                  "url": f"https://www.youtube.com/watch?v={v['id']}",
                  "date": v["published"].strftime("%b %d"),
                  "published": v["published"].isoformat(), "note": " ".join(filter(None, [
                      v.get("feed_note"), "" if v["transcript"] else "(captions unavailable)"])),
                  "summary": v["summary"], "raw": v["transcript"] or ""}
                 for channel, v in videos]
        for x in x_result.get("items") or []:
            raw = "\n\n".join(p["text"] for p in x["posts"])
            items.append({"kind": "x", "id": x["handle"], "who": x["name"],
                          "title": "X posts", "url": f"https://x.com/{x['handle']}",
                          "date": x["posts"][-1]["date"], "summary": x["summary"] or raw,
                          "raw": raw, "posts": [
                              dict(p, title=digest_v2.post_title(p["text"])) for p in x["posts"]]})
        if _dry_run():     # what this run's summaries said, for comparing two runs
            with open("digest_inputs.json", "w") as fh:
                json.dump([{k: it[k] for k in ("id", "who", "title", "summary")}
                           for it in items], fh, indent=1)
        return digest_v2.build(items, ask_claude, day, health,
                               x_unavailable=x_result.get("status") == "unavailable",
                               trace="digest_levels.json" if _dry_run() else None)
    except Exception as e:
        print(f"::warning::digest v2 failed, posting the old format: {e!r}")
        return None


def _dry_run():
    return os.environ.get("DIGEST_DRY_RUN", "").strip().lower() in ("1", "true", "yes")


def _run_x_dry():
    """workflow_dispatch dry run: exercise the X fetch only.

    No video fetch, no Claude preflight, no state.json write. A missing token
    soft-fails and the process exits 0.
    """
    try:
        result = collect_x_posts({}, ask_claude)
    except Exception as e:
        print(f"X posts unavailable ({type(e).__name__})")
        result = {"status": "unavailable", "section": unavailable_section()}
    if result.get("status") == "empty":
        open("digest.md", "w").write("NOTHING")
    else:
        open("digest.md", "w").write(result.get("section") or "NOTHING")
    print(f"dry run: X status={result.get('status')} "
          f"(no state commit, no issue)")


def main():
    if _dry_run() and not _v2_enabled():
        _run_x_dry()
        return
    preflight_auth()
    state = load_state()
    seen = set(state["seen"])

    # Carry-over backlog from previous runs, grouped by channel. These are
    # summarized regardless of the freshness window (they were already in it).
    pending_by_channel = {}
    for item in state.get("pending", []):
        try:
            item = dict(item)
            item["published"] = datetime.datetime.fromisoformat(item["published"])
        except (KeyError, TypeError, ValueError):
            continue
        if item.get("id") in seen:
            continue
        pending_by_channel.setdefault(item.get("channel"), []).append(item)

    first_run = not seen and not pending_by_channel
    # Y-5: the onboarded roster. Bootstrap = today's CHANNELS, so the channels
    # already followed are not treated as new when this key first appears.
    if not isinstance(state.get("channels"), list):
        state["channels"] = sorted(CHANNELS)
    known_channels = set(state["channels"])
    now = datetime.datetime.now(datetime.timezone.utc)
    # First run stays on the short window. After that, intake is CATCHUP_DAYS
    # rather than WINDOW_DAYS: videos the outage pushed past 4 days are queued
    # (oldest first, still MAX_PER_CHANNEL per night) instead of dropped.
    cutoff = now - (
        datetime.timedelta(hours=FIRST_RUN_WINDOW_H) if first_run
        else datetime.timedelta(days=CATCHUP_DAYS)
    )

    sections = []
    done_videos = []      # (channel, video) summarized this run, for the v2 layout
    new_pending = []
    # The Dell snapshot is read once regardless of live-feed outcome: its
    # per-channel provenance (meta) feeds the roster footer for EVERY channel.
    snapshot, snap_meta = load_feed_snapshot(now)
    channels_unavailable = 0
    feed_status = {}      # channel -> (videos | None, "live"|"snapshot"|"unavailable", note)
    summarized_now = {}   # video id -> "transcript"|"fallback", this run
    for channel, cid in CHANNELS.items():
        carried = pending_by_channel.get(channel, [])
        videos, source, note = resolve_channel_videos(
            channel, cid, snapshot, snap_meta)
        if videos is None:
            channels_unavailable += 1
            feed_status[channel] = (None, "unavailable", "")
            new_pending.extend(carried)  # don't lose the backlog on a listing hiccup
            continue
        feed_status[channel] = (videos, source, note)

        carried_ids = {x["id"] for x in carried}
        if channel not in known_channels and not first_run:
            # Y-5 new channel: its latest NEW_CHANNEL_BACKFILL unseen videos
            fresh = sorted((v for v in videos
                            if v["id"] not in seen and v["id"] not in carried_ids),
                           key=lambda v: v["published"], reverse=True)[:NEW_CHANNEL_BACKFILL]
            print(f"{channel}: new channel — backfilling its latest {len(fresh)} video(s)")
        else:
            fresh = [v for v in videos
                     if v["id"] not in seen
                     and v["id"] not in carried_ids
                     and v["published"] >= cutoff]
        if channel not in known_channels:
            state["channels"].append(channel)   # onboarded once its listing worked
            known_channels.add(channel)
        for v in fresh:
            v["channel"] = channel
            if note:
                v["feed_note"] = note   # stale snapshot list: label, never omit

        # Oldest first: summarize the videos closest to aging out before the
        # newer ones, so a per-run cap never permanently strands the old ones.
        candidates = carried + fresh
        candidates.sort(key=lambda v: v["published"])
        chosen = candidates[:MAX_PER_CHANNEL]
        leftover = candidates[MAX_PER_CHANNEL:]

        for v in chosen:
            status, section = summarize_video(channel, v, now)
            if status != "ok":
                leftover.append(v)          # deferred/transient — retry next run
                continue
            sections.append(section)
            done_videos.append((channel, v))
            seen.add(v["id"])
            state["seen"].append(v["id"])
            summarized_now[v["id"]] = ("fallback" if "captions unavailable" in section
                                       else "transcript")

        if len(leftover) > PENDING_CAP_PER_CHANNEL:
            leftover.sort(key=lambda v: v["published"])
            drop = len(leftover) - PENDING_CAP_PER_CHANNEL
            print(f"{channel}: backlog over cap, dropping {drop} oldest video(s)")
            leftover = leftover[drop:]
        elif leftover:
            print(f"{channel}: {len(leftover)} video(s) deferred to backlog")
        new_pending.extend(leftover)

    state["pending"] = [
        {
            "id": v["id"],
            "channel": v.get("channel", ""),
            "title": v["title"],
            "published": v["published"].isoformat(),
            "description": v.get("description", ""),
        }
        for v in new_pending
    ]

    # X is best-effort and self-contained. A failure here must not skip the
    # video digest or fail the job. since_id lands in this same state dict,
    # which the workflow commits before creating the issue.
    try:
        x_result = collect_x_posts(state, ask_claude)
    except Exception as e:
        print(f"X posts unavailable ({type(e).__name__})")
        x_result = {"status": "unavailable", "section": unavailable_section()}
    x_ok = x_result.get("status") == "ok" and bool(x_result.get("section"))

    day = digest_day()          # Asia/Jerusalem, once per job (PROV-YTDATE-01)
    v2 = None
    if _v2_enabled() and (sections or x_ok):
        health = {}
        try:
            roster_footer(feed_status, snap_meta, seen, new_pending, summarized_now,
                          now, day, health)
        except Exception as e:
            print(f"WARN: channel health failed: {e!r}")
            health = {}
        v2 = _v2_digest(done_videos, x_result, day, health)
    if v2:
        open("digest.md", "w").write(v2)
        print(f"Digest written (v2): {len(sections)} videos for {day}")
    elif sections or x_ok:
        # Editorial lead: one synthesized cross-video paragraph. Best-effort —
        # a failure here must never cost the digest itself. Same threshold as
        # before (two or more videos); X is only folded in when that lead runs.
        overview = None
        if len(sections) >= 2:
            material = "\n\n---\n\n".join(sections)
            if x_ok:
                material += "\n\n---\n\n" + x_result["section"]
            try:
                overview = ask_claude(OVERVIEW_INSTRUCTIONS, material).strip()
            except Exception as e:
                print(f"WARN: overview generation failed: {e!r}")
        digest = ""
        if sections:
            digest = "Daily summaries of new videos from your followed channels.\n\n"
        if overview:
            ask_all = ask_claude_link(
                "💬 Ask Claude about today's digest",
                f"Q: YouTube digest {day}",
                f"@claude Regarding the {day} YouTube digest:\n\n",
            )
            digest += f"**Today's read:** {overview}\n\n{ask_all}\n\n---\n\n"
        if sections:
            digest += "\n---\n\n".join(sections)
        x_section = ""
        if x_ok:
            x_section = x_result["section"]
        elif x_result.get("status") == "unavailable" and sections:
            x_section = x_result.get("section") or unavailable_section()
        if x_section:
            digest += ("\n\n---\n\n" if sections else "") + x_section
        if sections:
            try:
                digest += "\n" + roster_footer(feed_status, snap_meta, seen,
                                               new_pending, summarized_now, now, day)
            except Exception as e:   # best effort — never cost the digest itself
                print(f"WARN: roster footer failed: {e!r}")
        open("digest.md", "w").write(digest)
        print(f"Digest written: {len(sections)} videos for {day}"
              + (" + X posts" if x_ok else "")
              + (" (with editorial lead)" if overview else ""))
    else:
        # Nothing at all — no videos and no X posts. X being down is not a
        # digest; the note was already logged. (Replaces the NO_VIDEOS marker,
        # which the workflow still treats as empty.)
        open("digest.md", "w").write("NOTHING")
        print("No new videos across all channels.")

    # Always persist: even on a NOTHING day the pending backlog, or the X
    # since_id / cached user id, may have changed.
    # A v2 dry run gets this far; it must leave no trace in the state.
    if _dry_run():
        print("dry run: state.json not written")
    else:
        save_state(state)

    # A run that couldn't see ANY channel (live or snapshot) must not look like
    # a quiet success — fail it so the outage is visible.
    if channels_unavailable == len(CHANNELS):
        print("ERROR: every channel listing failed (RSS, yt-dlp, and snapshot) — "
              "failing the run instead of reporting a silent empty digest")
        sys.exit(1)


if __name__ == "__main__":
    main()
