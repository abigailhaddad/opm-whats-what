import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import summarize

TEXT = """[[Page 5]]
Promoting Employee Accountability. A reasonable opportunity to demonstrate acceptable performance may last no more
than 30 calendar days. Once an employee has been afforded that oppor-
tunity, an agency must propose a removal action if performance remains unacceptable.
[[Page 6]]
The rule is effective January 9, 2027. Agencies may not extend the period beyond what the rule allows."""
Q1 = "A reasonable opportunity to demonstrate acceptable performance may last no more than 30 calendar days."
Q2 = "an agency must propose a removal action if performance remains unacceptable"


def ans(summary, *quotes):
    return {"summary": summary, "quotes": list(quotes)}


def test_good_answer_passes_including_a_hyphenated_line_break_and_page_marker():
    r = ans("Agencies must propose removal when performance stays unacceptable, with a 30 day cap effective January 9.", Q1, Q2)
    assert summarize.check(r, TEXT) == []
    # a quote that spans the hyphenated break and a page marker still matches
    r = ans("Agencies must propose removal.", "Once an employee has been afforded that opportunity, an agency must propose a removal action")
    assert summarize.check(r, TEXT) == []


def test_quote_not_in_documents_fails():
    assert any("quote not in" in p for p in summarize.check(ans("Agencies must act.", "Agencies must act within ten days."), TEXT))
    assert any("ellipsis" in p for p in summarize.check(ans("Agencies must act.", "A reasonable opportunity ... 30 calendar days"), TEXT))
    assert any("no quotes" in p for p in summarize.check(ans("Agencies act."), TEXT))


def test_number_and_name_must_be_in_documents():
    assert any("45" in p for p in summarize.check(ans("Agencies get 45 days.", Q1), TEXT))
    assert any("Congress" in p for p in summarize.check(ans("The rule tells Congress to act.", Q1), TEXT))
    assert summarize.check(ans("OPM says agencies may not extend it.", "Agencies may not extend the period beyond what the rule allows."), TEXT, allow={"opm"}) == []


def test_strength_words_need_the_sentences_own_quotes():
    # 'must' is in the document, but not in the quote this sentence rests on
    assert any("must" in p for p in summarize.check(ans("Agencies must act within 30 days.", Q1), TEXT))
    assert summarize.check(ans("Agencies must propose a removal action.", Q2), TEXT) == []
    for bad in ("Every agency has 30 days.", "Only agencies have 30 days.", "The rule bans longer periods."):
        assert summarize.check(ans(bad, Q1), TEXT), bad


def test_pronoun_judgment_formatting_length_and_two_sentences():
    assert any("pronoun" in p for p in summarize.check(ans("The employee kept her job.", Q1), TEXT))
    assert any("judgment" in p for p in summarize.check(ans("A significant change for agencies.", Q1), TEXT))
    assert any("formatting" in p for p in summarize.check(ans("Agencies get 30 days [now].", Q1), TEXT))
    assert any("words" in p for p in summarize.check(ans(" ".join(["agency"] * 50), Q1), TEXT))
    # 36 words is fine
    assert not any("words" in p for p in summarize.check(ans("Agencies " + " ".join(["agency"] * 35) + ".", Q1), TEXT))
    assert any("sentence" in p for p in summarize.check(ans("Agencies get 30 days. Agencies get 30 days.", Q1), TEXT))


class FakeLLM:
    available = True

    def __init__(self):
        self.failures, self.item_fails, self.n = [], [], 0

    def failed(self, what, exc=None):
        self.failures.append(what)

    def item_failed(self, what, why=None):
        self.item_fails.append(what)

    def items(self, n):
        pass

    def ok(self, n=1):
        self.n += n


STORY = {"headline": "Rule caps plans at 30 days", "docs": [{"title": "Promoting Employee Accountability", "url": "https://x/a"}]}
GOOD = ans("Agencies must propose a removal action when performance stays unacceptable.", Q2)
BAD = ans("Every agency must act.", Q2)


def run(answers, monkeypatch, get_text=lambda url: TEXT):
    it = iter(answers)

    def ask(client, headline, texts, problems=None):
        a = next(it)
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(summarize, "ask", ask)
    llm = FakeLLM()
    out, rec = summarize.summarize([STORY], llm, get_text, client=object())
    return out, rec, llm


def test_failed_check_gets_one_retry_then_passes(monkeypatch):
    out, rec, llm = run([BAD, GOOD], monkeypatch)
    assert out and rec[0]["status"] == "shown" and len(rec[0]["tries"]) == 2 and rec[0]["quotes"] == [Q2] and not llm.failures


def test_two_failures_leave_the_headline_alone_and_do_not_hold(monkeypatch):
    out, rec, llm = run([BAD, BAD], monkeypatch)
    assert out == {} and rec[0]["status"] == "failed_checks" and not llm.failures


def test_empty_answer_is_not_a_failure(monkeypatch):
    out, rec, llm = run([ans("")], monkeypatch)
    assert out == {} and rec[0]["status"] == "empty" and not llm.failures


def test_api_error_holds_the_send(monkeypatch):
    out, rec, llm = run([RuntimeError("boom")], monkeypatch)
    assert out == {} and rec[0]["status"] == "api_error" and len(llm.failures) == 1


def test_unfetchable_document_is_an_item_failure_not_a_hold(monkeypatch):
    def boom(url):
        raise OSError("blocked")
    out, rec, llm = run([], monkeypatch, get_text=boom)
    assert out == {} and rec[0]["status"] == "no_text" and llm.item_fails and not llm.failures


def test_no_key_summarizes_nothing():
    llm = FakeLLM()
    llm.available = False
    out, rec = summarize.summarize([STORY], llm, lambda u: TEXT)
    assert out == {} and rec[0]["status"] == "no_key"


def test_bill_numbers_and_abbreviations_are_not_sentence_ends():
    for ok in ("The Administration opposes S.J. Res. 213, which would overturn the rule.",
               "Sen. Schiff's H.R. 3495 and S. 3321 would change the U.S. rule.",
               "The H. Con. Res. 126 vote is set for December 10."):
        assert summarize.sentences(ok) == 1, ok
    assert summarize.sentences("Agencies get 30 days. Agencies get 30 days.") == 2
