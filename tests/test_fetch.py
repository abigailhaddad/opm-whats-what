import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import pytest

import claims
import fetch_text

CAPTCHA = ("<html><body><h2>Request Access</h2><p>Your request has been flagged as potentially automated. Please "
           "complete the CAPTCHA to continue.</p></body></html>")
DOC = "<html><body><pre>[[Page 7]]\nAll requests must be submitted by email.\n" + "More text of the rule follows here. " * 12 + "\n[FR Doc. 2026-1 Filed]</pre></body></html>"
ITEM = {"source": "fr", "url": "https://www.federalregister.gov/documents/2026/12/03/2026-1/x",
        "raw_text_url": "https://www.federalregister.gov/documents/full_text/text/2026/12/03/2026-1.txt"}


class R:
    def __init__(self, text):
        self.text, self.headers = text, {}


def serve(monkeypatch, tmp_path, pages):
    seen = []

    def get(url):
        seen.append(url)
        return R(pages["govinfo" if "govinfo" in url else "fr"])

    monkeypatch.setattr(fetch_text, "_get", get)
    monkeypatch.setattr(fetch_text, "CACHE", tmp_path)
    return seen


def test_captcha_falls_back_to_govinfo(monkeypatch, tmp_path):
    seen = serve(monkeypatch, tmp_path, {"fr": CAPTCHA, "govinfo": DOC})
    assert "submitted by email" in fetch_text.document_text(ITEM)
    assert seen[1] == "https://www.govinfo.gov/content/pkg/FR-2026-12-03/html/2026-1.htm"


def test_captcha_from_both_is_an_error_never_a_document(monkeypatch, tmp_path):
    serve(monkeypatch, tmp_path, {"fr": CAPTCHA, "govinfo": CAPTCHA})
    with pytest.raises(fetch_text.BlockedPage):
        fetch_text.document_text(ITEM)
    assert not list(tmp_path.iterdir())


def test_captcha_on_a_web_page_is_an_error(monkeypatch, tmp_path):
    serve(monkeypatch, tmp_path, {"fr": CAPTCHA})
    with pytest.raises(fetch_text.BlockedPage):
        fetch_text.document_text({"source": "news", "url": "https://www.opm.gov/news/x/"})


def test_omission_remarks_are_caught():
    def hit(detail):
        return bool(claims.omission_remarks([{"id": "a", "text": "h", "detail": detail}]))
    assert hit("The release points readers to a link to apply, and gives no number of positions or pay.")
    assert hit("The memo's lead-in does not mention appeals.")
    assert not hit("OPM encourages, but does not require, agencies to name a coordinator.")
    assert not hit("The rule does not apply to category rating.")
