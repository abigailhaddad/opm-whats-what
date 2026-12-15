import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import pytest

import newsletter

topic_mail = pytest.importorskip("topic_mail")

MD = """# OPM what's what — 2026-12-08

2 new documents this week.

## 1. First headline

[A memo (draft)](https://x.gov/a.pdf) (CHCO memo, 2026-12-01)

> “A quote.” (p. 1)

## 2. Second headline

[A rule](https://x.gov/b) (Rule, 2026-12-03)

## Also new

- [A release](https://x.gov/c) (News release, 2026-12-02)

## Comment periods closing soon

- [Notice](https://x.gov/d) (2026-12-09)
"""


def test_email_has_headlines_and_links_and_no_quotes():
    e = newsletter.build("2026-12-08", MD)
    assert e["subject"] == "OPM what's what: First headline"
    assert e["body"].count("First headline") == 1
    assert "[CHCO memo, Dec 1](https://x.gov/a.pdf)" in e["body"] and "- A release (" in e["body"]
    assert "A quote" not in e["body"] and "x.gov/d" not in e["body"]
    assert not topic_mail.checks.list_problems(e["body"])


def test_quiet_week_builds_nothing():
    assert newsletter.build("2026-12-08", "NOTHING NEW\n\n# x\n") is None


def test_problems_hold_the_send():
    assert newsletter.problems(MD, {}) == []
    assert newsletter.problems(MD, {"failures": ["x failed"]}) == ["x failed"]
    assert newsletter.problems("# fallback list\n\n## [T](https://x) \n", {})


def test_undated_document_keeps_its_link():
    md = MD.replace("[A rule](https://x.gov/b) (Rule, 2026-12-03)", "[A report](https://x.gov/e.pdf) (document, None)")
    stories, _ = newsletter.parse(md)
    assert [len(x["docs"]) for x in stories] == [1, 1]
    assert newsletter.problems(md, {}) == []
    assert "[document](https://x.gov/e.pdf)" in newsletter.build("2026-12-08", md)["body"]


def test_resend_wording_is_plain_and_apologizes_first():
    assert newsletter.T["resend_prefix"] == "Updated: "
    assert newsletter.T["resend_note"].startswith("Sorry")
