import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from bs4 import BeautifulSoup
from audit import Source, loose, strip_page_number
from fetch_text import decode_emails


def test_section_sign_matches_sec():
    fr_text = "complies with the requirements of Sec.  875.110(d), which requires OPM"
    fr_pdf = "complies with the requirements of § 875.110(d), which requires OPM"
    assert loose(fr_text)[0] == loose(fr_pdf)[0]


def test_double_section_sign_matches_secs():
    assert loose("under Secs. 875.110 and 875.111")[0] == loose("under §§ 875.110 and 875.111")[0]


def test_indexes_point_into_original():
    s = "see § 1.2"
    text, idx = loose(s)
    assert text == "seesec12"
    assert [s[i] for i in idx] == list("see§§§12")


# 2026-12-03 FOIA rule: a sentence split across pp. 77767-8, with the printer's slug and running header between
PAGE_END = "(b) When a request is considered \nreceived. For purposes of applying the \ntime limits in 5 U.S.C. 552, OPM will \n\nVerDate Sep<11>2014  15:09 Dec 02, 2026 Jkt 271001 PO 00000 Frm 00001 Fmt 4700 Sfmt 4700 E:\\FR\\FM\\03DER1.SGM 03DER1\n\n1\nS\nE\nL\nU\nR\n\n \n\x0c"
PAGE_START = "77768 \n\nFederal  Register / Vol.  91,  No.  231 / Thursday,  December  3,  2026 / Rules  and  Regulations \n\nnot consider a FOIA request to be \n\u2018\u2018received\u2019\u2019 as provided for in \n\u00a7 294.108(f) until the record has been \n"
QUOTE = "OPM will not consider a FOIA request to be ``received'' as provided for in Sec.  294.108(f) until the record"


def _source(pages):
    s = Source.__new__(Source)
    s.pages = pages
    s.loose = {p: loose(t) for p, t in pages.items()}
    s.loose_join = {p: loose(strip_page_number(t))[0] for p, t in pages.items()}
    return s


def test_quote_across_fr_footer_and_header():
    assert _source({77767: PAGE_END, 77768: PAGE_START}).find(QUOTE, 77768)[0] == "ok"


def test_changed_word_across_page_break_still_fails():
    assert _source({77767: PAGE_END, 77768: PAGE_START}).find(QUOTE.replace("not consider", "now consider"), 77768)[0] == "not_found"


def test_masked_email_is_decoded():
    addr, key = "FOIA@opm.gov", 0x2b
    hexed = bytes([key] + [b ^ key for b in addr.encode()]).hex()
    html = f'<pre>by email to <a href="/cdn-cgi/l/email-protection#x"><span class="__cf_email__" data-cfemail="{hexed}">[email&#160;protected]</span></a>.</pre>'
    assert decode_emails(BeautifulSoup(html, "html.parser")).get_text() == "by email to FOIA@opm.gov."
