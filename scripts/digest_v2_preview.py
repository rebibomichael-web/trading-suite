#!/usr/bin/env python3
"""Replay one archived day through the v2 layout. Writes local files only: no
issue, no state, no commit; the raw calls go to DIR, not to the ledger.

    python scripts/digest_v2_preview.py 2026-12-20 --out DIR [--llm module:func]

Summaries come from summaries/youtube/<day>.md, raw text from transcripts/youtube/.
X posts are only archived as excerpts (180 chars), so that is their raw text here.
--llm takes a func(prompt) -> str; the default is halftime_pipeline.ask_claude.
"""
import argparse
import importlib
import os
import re

import digest_v2 as V


def load_day(day):
    md = open(f"summaries/youtube/{day}.md").read()
    items = []
    for m in re.finditer(r"### \[([^\n]+)\]\((https://www\.youtube\.com/watch\?v=([\w-]+))\)\n"
                         r"\*\*(.+?)\*\* · (\w+ \d+)[^\n]*\n\n(.*?)\n\n\*\[💬", md, re.S):
        path = f"transcripts/youtube/{m[3]}.txt"
        items.append({"kind": "video", "id": m[3], "who": m[4], "title": m[1], "url": m[2],
                      "date": m[5], "summary": m[6],
                      "raw": open(path).read() if os.path.exists(path) else ""})
    x = re.search(r"<!-- x-posts -->(.*?)<!-- /x-posts -->", md, re.S)
    for b in re.finditer(r"\*\*([^*]+)\*\* · [^\n]*\[(\w+)\]\((https://x\.com/\w+)\)\n\n"
                         r"(.*?)\n\n((?:- \[.*\n?)+)", x[1] if x else "", re.S):
        posts = [{"date": p[0], "url": p[1], "text": p[2].replace("\u200b", ""),
                  "title": V.post_title(p[2].replace("\u200b", ""))}
                 for p in re.findall(r"- \[([^\]]+)\]\(([^)]+)\) — (.*)", b[5])]
        items.append({"kind": "x", "id": b[2], "who": b[1], "title": "X posts", "url": b[3],
                      "date": posts[-1]["date"], "summary": b[4].replace("\u200b", ""),
                      "raw": "\n\n".join(p["text"] for p in posts), "posts": posts})
    roster = re.search(r"<!-- roster -->(.*?)<!-- /roster -->", md, re.S)
    rows = [[c.strip() for c in l.strip("| \n").split("|")]
            for l in roster[1].splitlines() if l.startswith("| ")][1:] if roster else []
    health = {"total": len(rows), "fetched": sum(r[6] in ("live", "yt-dlp") for r in rows),
              "errors": sum(int(r[8].split()[0]) for r in rows if r[8][:1].isdigit()),
              "queued": sum(int(r[4]) for r in rows if r[4].isdigit()),
              "missing": sum(int(r[5]) for r in rows if r[5].isdigit()),
              "stale": sum("stale" in r[6] for r in rows),
              "table": roster[1].replace("---", "", 1).strip() if roster else ""}
    return items, health


def load_ask(spec):
    if not spec:
        from halftime_pipeline import ask_claude
        return ask_claude
    mod, fn = spec.split(":")
    one = getattr(importlib.import_module(mod), fn)
    return lambda instructions, content: one(f"{instructions}\n\n{content}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("day")
    ap.add_argument("--out", required=True)
    ap.add_argument("--llm")
    a = ap.parse_args()
    items, health = load_day(a.day)
    print(f"{len(items)} items: " + ", ".join(it["id"] for it in items))
    os.makedirs(a.out, exist_ok=True)
    md = V.build(items, load_ask(a.llm), a.day, health,
                 store=os.path.join(a.out, "rec_calls_preview.jsonl"), root=a.out,
                 trace=os.path.join(a.out, "digest_levels.json"))
    dest = os.path.join(a.out, f"digest_v2_{a.day}.md")
    with open(dest, "w") as fh:
        fh.write(md)
    print(dest)


if __name__ == "__main__":
    main()
