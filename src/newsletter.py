#!/usr/bin/env python3
"""The week's digest as an email: headlines and document links, no quotes, no model calls.

    python src/newsletter.py 2026-12-08 --mode dry-run|draft|send [--example] [--preview-to a@b] [--out out]

Built from the published digests/<date>.md. A send is held (draft saved, exit 3) when the digest run had problems.
"""
import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
C = yaml.safe_load((ROOT / "config" / "newsletter.yaml").read_text(encoding="utf-8"))
T = C["text"]
DOC = re.compile(r"^(?:- )?\[(?P<title>.+)\]\((?P<url>https?://\S+)\) \((?P<kind>[^()]+), (?P<date>(?:first seen )?\d{4}-\d{2}-\d{2}|None)\)$")


def parse(md: str) -> tuple[list[dict], list[dict]]:
    """-> (stories [{headline, docs}], also-new docs) from a digest's markdown."""
    stories, also, section = [], [], None
    for line in md.split("\n"):
        if line.startswith("## "):
            m = re.match(r"## \d+\. (.+)", line)
            section = "story" if m else "also" if line == "## Also new" else None
            if m:
                stories.append({"headline": m[1].strip(), "docs": []})
        elif section and (d := DOC.match(line)):
            (stories[-1]["docs"] if section == "story" else also).append(d.groupdict())
    return stories, also


def label(d: dict) -> str:
    when = d["date"].removeprefix("first seen ")
    if when == "None":  # the digest prints None for a document with no date; keep the link, show no date
        return f"[{d['kind']}]({d['url']})"
    day = date.fromisoformat(when)
    return f"[{d['kind']}, {day:%b} {day.day}]({d['url']})"


def build(week: str, md: str) -> dict | None:
    """-> {subject, body}, or None for a week with nothing new."""
    import topic_mail

    if md.startswith("NOTHING NEW"):
        return None
    stories, also = parse(md)
    entry = lambda s: f"**{s['headline']}** " + " · ".join(label(d) for d in s["docs"])
    L = []
    if stories:
        L += [T["top"], "", entry(stories[0]), ""]
    if stories[1:]:
        L += [T["rest"], ""] + [f"- {entry(s)}" for s in stories[1:]] + [""]
    if also:
        L += [T["also"], ""] + [f"- {d['title']} ({label(d)})" for d in also] + [""]
    L += [T["full"].format(url=C["site"] + week), "", topic_mail.footer(C["how"], C["repo"], claude=True)]
    headline = stories[0]["headline"] if stories else also[0]["title"]
    return {"subject": T["subject"].format(headline=headline), "body": "\n".join(L) + "\n"}


def problems(md: str, raw: dict) -> list[str]:
    """Why this digest must not be emailed."""
    out = list(raw.get("failures") or []) + list((raw.get("synthesis") or {}).get("problems") or [])
    if "**Not read this week:**" in md:
        out.append("some documents were not read")
    stories, also = parse(md)
    if not md.startswith("NOTHING NEW"):
        if not stories and not also:
            out.append("no stories could be read from the digest")
        if any(not s["docs"] for s in stories):
            out.append("a story has no document link")
    return out


def main(argv=None) -> int:
    import topic_mail

    ap = argparse.ArgumentParser()
    ap.add_argument("week")
    ap.add_argument("--mode", choices=["dry-run", "draft", "send"], default="dry-run")
    ap.add_argument("--example", action="store_true")
    ap.add_argument("--preview-to", action="append")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    if a.example and a.mode == "send":
        ap.error("--example never sends")
    md = (ROOT / "digests" / f"{a.week}.md").read_text(encoding="utf-8")
    raw_path = ROOT / "digests" / f"{a.week}.json"
    llm = topic_mail.LLMCheck()
    for p in problems(md, json.loads(raw_path.read_text(encoding="utf-8")) if raw_path.exists() else {}):
        llm.failed("digest", RuntimeError(p))
    email = build(a.week, md)
    if email is None or not (parse(md)[0] or parse(md)[1]):
        return topic_mail.quiet_exit(llm.problems if a.mode == "send" else [], "opm-whats-what")
    subject = (T["example_prefix"] if a.example else "") + email["subject"]
    if a.out:
        Path(a.out).mkdir(parents=True, exist_ok=True)
        (Path(a.out) / "email.md").write_text(f"Subject: {subject}\n\n{email['body']}", encoding="utf-8")
    try:
        r = topic_mail.send(C["topic"], subject, email["body"], edition=a.week + ("-example" if a.example else ""),
                            mode=a.mode, preview_to=a.preview_to, llm=llm)
    except topic_mail.HeldSend as held:
        print(f"HELD: {held}", file=sys.stderr)
        return topic_mail.HELD_EXIT
    print(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
