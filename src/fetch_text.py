"""Get a document's full text with page markers, so quotes can be checked by page.

Federal Register: the raw-text endpoint already has `[[Page N]]` markers (FR
page numbers). PDFs (CHCO memos, reports): one `[[Page N]]` per PDF page.
HTML (news): a single `[[Page 1]]`.

Text is cached under data/raw/ (gitignored) so reruns and model comparisons
read the identical text.
"""
from __future__ import annotations

import hashlib
import io
import logging
import re
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "raw"
UA = {"User-Agent": "opm-whats-what/0.1 (weekly OPM publications tracker; github.com/abigailhaddad)"}


def _get(url: str) -> requests.Response:
    r = requests.get(url, headers=UA, timeout=120)
    r.raise_for_status()
    time.sleep(0.7)
    return r


def decode_emails(soup: BeautifulSoup) -> BeautifulSoup:
    """Cloudflare masks addresses as "[email protected]" (FederalRegister.gov's text files do); put them back.
    data-cfemail is hex: the first byte is an XOR key for the rest."""
    for tag in soup.select("[data-cfemail]"):
        b = bytes.fromhex(tag["data-cfemail"])
        tag.replace_with(bytes(c ^ b[0] for c in b[1:]).decode("utf-8"))
    soup.smooth()
    return soup


class BlockedPage(RuntimeError):
    pass


def is_blocked(text: str) -> bool:
    """A bot-check page served with status 200 in place of the document (2026-12-07: FederalRegister.gov gave the
    GitHub runner its "Request Access" CAPTCHA page, and it was read and summarized as the FOIA rule)."""
    t = " ".join(text.split()).lower()
    return len(t) < 6000 and (("request access" in t and ("captcha" in t or "automated" in t))
                              or "just a moment..." in t or "verify you are a human" in t)


def govinfo_url(url: str) -> str:
    """The Government Publishing Office's copy of a Federal Register document: same text and [[Page N]] markers."""
    y, m, d, num = re.search(r"/documents/(\d{4})/(\d{2})/(\d{2})/([^/]+)/", url).groups()
    return f"https://www.govinfo.gov/content/pkg/FR-{y}-{m}-{d}/html/{num}.htm"


def _fr_text(url: str) -> str:
    text = _get(url).text
    if text.lstrip().lower().startswith("<html"):   # raw text comes wrapped in <html><pre>
        soup = decode_emails(BeautifulSoup(text, "html.parser"))
        text = (soup.find("pre") or soup).get_text()
    if is_blocked(text) or "[FR Doc" not in text:
        raise BlockedPage(f"{url} did not return the document")
    return text


def _pdf_text(content: bytes) -> str:
    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    pages = PdfReader(io.BytesIO(content)).pages
    return "\n".join(f"[[Page {i}]]\n{(p.extract_text() or '').strip()}" for i, p in enumerate(pages, 1))


def document_text(item: dict) -> str:
    """Full text of an item, with [[Page N]] markers. Raises on failure (no silent skips)."""
    key = hashlib.sha1(item["url"].encode()).hexdigest()[:16]
    path = CACHE / f"{key}.txt"
    if path.exists():
        return path.read_text(encoding="utf-8")
    if item["source"] == "fr":
        try:
            text = _fr_text(item["raw_text_url"])
        except (BlockedPage, requests.RequestException):
            text = _fr_text(govinfo_url(item["url"]))   # if this fails too, the item is listed as not read
    else:
        r = _get(item["url"])
        if item["url"].lower().endswith(".pdf") or "pdf" in r.headers.get("content-type", ""):
            text = _pdf_text(r.content)
        else:
            soup = decode_emails(BeautifulSoup(r.text, "html.parser"))
            main = soup.find("main") or soup
            for tag in main(["script", "style", "nav"]):
                tag.decompose()
            body = main.get_text("\n", strip=True)
            h1 = main.find("h1")
            if h1 and h1.get_text(strip=True) in body:   # drop breadcrumb / skip-link boilerplate
                body = body[body.find(h1.get_text(strip=True)):]
            text = "[[Page 1]]\n" + body
    if is_blocked(text):
        raise BlockedPage(f"{item['url']} returned a bot-check page, not the document")
    text = text.replace("\x00", "")  # FR raw text contains NUL bytes
    if item["source"] == "fr" and "[[Page " not in text:
        # one-page FR documents come without a page marker; add the FR start page
        num = re.search(r"/documents/\d{4}/\d{2}/\d{2}/([^/]+)/", item["url"]).group(1)
        start = _get(f"https://www.federalregister.gov/api/v1/documents/{num}.json?fields[]=start_page").json()["start_page"]
        text = f"[[Page {start}]]\n" + text
    if len(text.split()) < 50:
        raise ValueError(f"suspiciously short text ({len(text.split())} words) for {item['url']}")
    CACHE.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text


def own_summary(item: dict, text: str) -> str:
    """The document's own summary, which findings are ranked against.
    FR: the SUMMARY section. Others: title plus the opening ~120 words."""
    if item["source"] == "fr":
        flat = re.sub(r"\s+", " ", re.sub(r"\[\[Page \d+\]\]", "", text))
        m = re.search(r"SUMMARY:(.*?)(?:DATES:|ADDRESSES:|FOR FURTHER INFORMATION)", flat)
        if m:
            return m.group(1).strip()
        return item.get("abstract") or item["title"]
    body = re.sub(r"\s+", " ", re.sub(r"\[\[Page \d+\]\]", "", text))
    return f"{item['title']}. " + " ".join(body.split()[:120])
