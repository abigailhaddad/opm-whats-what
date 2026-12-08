import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import pytest

import confirm

TEXT = "[[Page 1]] An appellant may submit an appeal by email to the office. Reports are due with the FY27 annual DE audit."
URL = "u"
ITEMS = {URL: {"url": URL, "title": "Memo"}}
GOOD = "An appellant may submit an appeal by email to the office."
BAD = "Reports are due with the FY27 audit."          # words dropped
FIXED = "Reports are due with the FY27 annual DE audit."


class Source:
    def __init__(self, item, reject=()):
        self.reject = reject

    def find(self, quote, page):
        return ("ok" if quote in TEXT and quote not in self.reject else "not_found"), page, ""


def results(*quotes):
    items = [{"headline": q, "what_changes": q, "quote": q, "page": 1} for q in quotes]
    return {URL: {"findings": {"items": items}, "verification": confirm.check(TEXT, items)}}


def run(monkeypatch, res, answer, crosses=(), source=Source):
    calls = []

    def fake(client, model, effort, text, failed):
        calls.append(dict(failed))
        return {i: {"headline": "h", "what_changes": "w", "quote": answer, "page": 1} for i in failed}, 0.01

    monkeypatch.setattr(confirm, "retry", fake)
    out = confirm.confirm(None, "m", "e", res, list(crosses), {URL: TEXT}, ITEMS, source_for=source)
    return out, calls


def test_confirmed_findings_make_no_model_call(monkeypatch):
    (left_out, cost), calls = run(monkeypatch, results(GOOD), "unused")
    assert (left_out, cost, calls) == ([], 0.0, [])
    assert confirm.note(left_out) == ""


def test_misquote_is_retried_and_kept_when_fixed(monkeypatch):
    res = results(GOOD, BAD)
    (left_out, cost), calls = run(monkeypatch, res, FIXED)
    assert list(calls[0]) == [1] and left_out == [] and cost == 0.01
    assert [f["quote"] for f in res[URL]["findings"]["items"]] == [GOOD, FIXED]


def test_still_wrong_after_retry_is_removed_and_counted(monkeypatch):
    res = results(GOOD, BAD)
    (left_out, _), calls = run(monkeypatch, res, BAD)
    assert len(calls) == 1
    assert [f["quote"] for f in res[URL]["findings"]["items"]] == [GOOD]
    assert len(res[URL]["verification"]) == 1
    assert confirm.note(left_out).startswith("1 finding left out") and "[Memo](u) (1)" in confirm.note(left_out)


def test_second_extraction_can_remove_what_the_first_check_passed(monkeypatch):
    res = results(GOOD, FIXED)
    (left_out, _), _ = run(monkeypatch, res, FIXED, source=lambda it: Source(it, reject=(FIXED,)))
    assert [f["quote"] for f in res[URL]["findings"]["items"]] == [GOOD] and len(left_out[0]["findings"]) == 1


def test_unconfirmed_conflict_is_removed(monkeypatch):
    x = {"findings": {"discrepancies": [{"companion_quote": BAD, "companion_page": 1, "rule_quote": GOOD, "rule_page": 1}]},
         "verification": [("not_found", "ok")]}
    (left_out, _), _ = run(monkeypatch, results(GOOD), "unused", crosses=[(ITEMS[URL], ITEMS[URL], x)])
    assert x["findings"]["discrepancies"] == [] and x["verification"] == [] and len(left_out) == 1


def test_more_than_half_failing_holds(monkeypatch):
    with pytest.raises(confirm.Held):
        run(monkeypatch, results(BAD), BAD)


def test_broken_retry_call_holds(monkeypatch):
    def boom(*a):
        raise TimeoutError("api")
    monkeypatch.setattr(confirm, "retry", boom)
    with pytest.raises(confirm.Held):
        confirm.confirm(None, "m", "e", results(GOOD, BAD), [], {URL: TEXT}, ITEMS, source_for=Source)


def test_broken_second_extraction_holds(monkeypatch):
    def boom(item):
        raise OSError("fetch")
    with pytest.raises(confirm.Held):
        run(monkeypatch, results(GOOD), "unused", source=boom)
