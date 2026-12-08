import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import pytest

import claims
from confirm import Held

URL = "u"
ITEMS = {URL: {"url": URL, "title": "Memo"}}
TEXTS = {URL: "text"}


def fake(monkeypatch, bad_words=("WRONG",), fixed="right"):
    """Checker rejects any entry containing a bad word; the rewrite returns `fixed`."""
    def judge(client, entries, docs):
        return {e["id"]: "no" for e in entries if any(w in e["text"] + e["detail"] for w in bad_words)}, 0.01

    def rewrite(client, entries, docs):
        return {e["id"]: {"id": e["id"], "text": fixed, "detail": fixed} for e in entries}, 0.01

    monkeypatch.setattr(claims, "judge", judge)
    monkeypatch.setattr(claims, "rewrite", rewrite)


def story(headline):
    return [{"headline": headline, "takeaway": "unchecked prose", "doc_ids": ["D0"]}]


def run(stories):
    claims.check_stories(None, stories, {"D0": ITEMS[URL]}, TEXTS)
    return stories[0]["headline"], stories[0]["takeaway"]


def test_good_headline_kept_and_takeaway_cleared(monkeypatch):
    fake(monkeypatch)
    assert run(story("fine")) == ("fine", "")


def test_failed_headline_is_rewritten(monkeypatch):
    fake(monkeypatch)
    assert run(story("WRONG")) == ("right", "")


def test_headline_that_stays_wrong_becomes_the_title(monkeypatch):
    fake(monkeypatch, fixed="WRONG")
    assert run(story("WRONG")) == ("Memo", "")


def test_missing_verdict_holds(monkeypatch):
    monkeypatch.setattr(claims, "_call", lambda *a: ({"verdicts": []}, 0.0))
    with pytest.raises(Held):
        claims.check_entries(None, [{"id": "T", "text": "x", "detail": ""}], [("t", "x")])


def test_broken_checker_holds(monkeypatch):
    def boom(*a):
        raise TimeoutError("api")
    monkeypatch.setattr(claims, "_call", boom)
    with pytest.raises(Held):
        claims.check_entries(None, [{"id": "T", "text": "x", "detail": ""}], [("t", "x")])
