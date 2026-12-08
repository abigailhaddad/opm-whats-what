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


def results(*headlines, summary="s", silent=()):
    return {URL: {"findings": {"items": [{"headline": h, "what_changes": "d", "quote": "q", "page": 1} for h in headlines],
                               "plain_summary": summary, "could_not_determine": list(silent)},
                  "verification": [{"status": "ok"}] * len(headlines)}}


def test_failed_finding_is_rewritten_and_quote_kept(monkeypatch):
    fake(monkeypatch)
    res, left = results("fine", "WRONG"), []
    log, _ = claims.check_documents(None, res, [], TEXTS, ITEMS, left)
    items = res[URL]["findings"]["items"]
    assert [x["headline"] for x in items] == ["fine", "right"] and items[1]["quote"] == "q"
    assert left == [] and log[0]["problem"] == "no"


def test_still_unsupported_after_rewrite_is_removed_and_counted(monkeypatch):
    fake(monkeypatch, fixed="WRONG again")
    res, left = results("fine", "WRONG"), []
    claims.check_documents(None, res, [], TEXTS, ITEMS, left)
    assert [x["headline"] for x in res[URL]["findings"]["items"]] == ["fine"]
    assert len(res[URL]["verification"]) == 1 and len(left[0]["findings"]) == 1


def test_doesnt_say_lines_are_removed_not_rewritten(monkeypatch):
    fake(monkeypatch)
    res = results("fine", silent=["a cost", "WRONG thing"])
    claims.check_documents(None, res, [], TEXTS, ITEMS, [])
    assert res[URL]["findings"]["could_not_determine"] == ["a cost"]


def test_story_that_stays_wrong_falls_back_to_the_title(monkeypatch):
    fake(monkeypatch, fixed="WRONG")
    stories = [{"headline": "WRONG", "takeaway": "t", "doc_ids": ["D0"]}]
    claims.check_stories(None, stories, {"D0": ITEMS[URL]}, TEXTS)
    assert (stories[0]["headline"], stories[0]["takeaway"]) == ("Memo", "")


def test_most_findings_removed_holds(monkeypatch):
    fake(monkeypatch, fixed="WRONG")
    with pytest.raises(Held):
        claims.check_documents(None, results("WRONG", "WRONG", "fine"), [], TEXTS, ITEMS, [])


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
