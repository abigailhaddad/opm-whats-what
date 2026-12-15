"""One sentence under each story's headline in the email, written from the documents' full text and accepted only if
code can check it.

Claude reads the full text of the story's document(s) (the same text the weekly digest was built from, fetched again
here) and returns a structured answer: ONE sentence (`summary`) and the passages it rests on (`quotes`). The code
then checks the answer against the text (check()):

- every quote is in a document word for word (page markers, whitespace, quote marks and a hyphen at a line break are
  ignored, as are hyphens when a word was split across lines; no ellipses);
- every number in the sentence is in the documents;
- every capitalized word (other than the first word) is in the documents, or is in the allowed list;
- every word that makes a claim stronger (must, requires, bans, all, every, only, will, veto, oppose, support,
  recommend, cap, new, never, a negation ...) has a word of the same kind in the QUOTES the sentence rests on. This
  is the check aimed at the overstating that got model-written summaries removed from the digest on 2026-12-07;
- no he/she/him/her, no judgment words (important, significant ...), no email formatting, one sentence, at most
  MAX_WORDS words.

A sentence that fails gets one retry that lists what failed. A sentence that fails twice, or an empty answer (Claude
is told to return nothing when the documents add nothing to the headline), leaves the story as headline and links:
nothing unchecked is printed. A document whose text can't be fetched is an item failure on the LLMCheck (it holds
the send only past half of the stories); an API error that survives its retries holds the send. The returned record
has every story's status, sentence, quotes and tries for the run's JSON, so a reader can audit them.
"""
from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from typing import Callable

MODEL = "claude-sonnet-5-5"
MAX_WORDS = 45          # the prompt asks for 25; a few words over is fine, this only stops runaway sentences
MAX_STORIES = 15        # stories summarized per email; the rest stay headline and links
MAX_DOCS = 3            # documents read per story
MAX_TEXT_CHARS = 120000  # of document text sent per story, shared among its documents
MAX_TOKENS = 4000

SYSTEM = """You write the line under a headline in a weekly email about documents a federal agency published. The \
reader is a federal policy analyst skimming. You are given the headline and the full text of the document(s) behind \
it.

Return:
- summary: ONE sentence, at most 25 words, that says what the document does or decides in concrete terms: who it \
covers, what changes or what they are told to do, and the date or deadline if the document gives one. It must add \
something the headline does not. If the documents add nothing to the headline, return an empty string.
- quotes: 1 to 3 passages copied EXACTLY, character for character, from the documents (each 10 to 60 words) that your \
sentence rests on. Copy; do not fix typos, do not join passages, do not use ellipses. If your sentence says must, \
requires, bans, all, every, only, will, veto, oppose, support, recommend, cap, new or never, or uses a negation, one \
of your quotes must say it in those words or close to them.

Rules: use only what the documents say; do not add a number, date, name or place that is not in them. State it \
directly: do not write "the document says". Never use he, she, him, her, his or hers. No adjectives of your own \
judgment (important, significant, notable, major). No markdown, brackets or quotation marks in the sentence."""

SCHEMA = {"type": "object",
          "properties": {"summary": {"type": "string"}, "quotes": {"type": "array", "items": {"type": "string"}}},
          "required": ["summary", "quotes"], "additionalProperties": False}

PRONOUN = re.compile(r"\b(he|she|him|her|his|hers|himself|herself)\b", re.I)
FORMATTING = re.compile(r"[*_\[\]<>`|\\\n\r\"“”]")
JUDGMENT = re.compile(r"\b(important|importantly|significant|significantly|notable|notably|major|sweeping|landmark|"
                      r"dramatic\w*|huge|crucial\w*|key|critical\w*|unprecedented|historic\w*)\b", re.I)

# (word in the sentence, words that must be in the quotes for it): a sentence may not claim more than its quotes do
CLAIMS = [
    (r"must|shall|requir\w*|mandat\w*|obligat\w*|compel\w*", r"must|shall|requir\w*|mandat\w*|obligat\w*|compel\w*|need\w*"),
    (r"ban|bans|banned|banning|prohibit\w*|forbid\w*|bar|bars|barred|outlaw\w*|block\w*",
     r"ban|bans|banned|prohibit\w*|forbid\w*|bar|bars|barred|block\w*|may not|shall not|must not|cannot|unlawful"),
    (r"all|every|each|always|entire\w*|any|everyone|everything", r"all|every|each|always|entire\w*|any|everyone|everything"),
    (r"only|solely|exclusive\w*|sole", r"only|solely|exclusive\w*|sole"),
    (r"veto\w*", r"veto\w*"),
    (r"oppos\w*", r"oppos\w*"),
    (r"support\w*|back|backs|backed|endors\w*", r"support\w*|back|backs|backed|endors\w*"),
    (r"recommend\w*", r"recommend\w*"),
    (r"strong|strongly", r"strong|strongly"),
    (r"will", r"will|shall"),
    (r"would", r"would"),
    (r"eliminat\w*|end|ends|ended|abolish\w*|repeal\w*|rescind\w*|withdraw\w*|cancel\w*|terminat\w*",
     r"eliminat\w*|end|ends|ended|abolish\w*|repeal\w*|rescind\w*|withdraw\w*|cancel\w*|terminat\w*"),
    (r"cap|caps|capped|limit\w*|restrict\w*", r"cap|caps|capped|limit\w*|restrict\w*|no more than|not exceed|at most"),
    (r"new|first", r"new|first"),
    (r"immediate\w*|now", r"immediate\w*|now"),
    (r"no|not|never|none|without|cannot", r"no|not|never|none|without|cannot|n't"),
]
CLAIMS = [(re.compile(rf"\b(?:{a})\b", re.I), re.compile(rf"\b(?:{b})\b", re.I)) for a, b in CLAIMS]


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"\[\[Page \d+\]\]", " ", s)
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.replace("‑", "-").replace("‐", "-").replace("­", "")
    s = re.sub(r"-\s*\n\s*", "-", s)        # a word hyphenated at a line break
    return re.sub(r"\s+", " ", s).strip().lower()


def forms(text: str) -> tuple[str, str]:
    """The text as it reads, and again without footnote numbers sitting inside a sentence."""
    t = norm(text)
    return t, re.sub(r"(?<=[a-z,;]) \d{1,2} (?=[a-z])", " ", t)


ABBREV = {"res", "con", "sen", "rep", "no", "st", "inc", "vs", "v", "jr", "sr", "dr", "mr", "mrs", "ms", "gov", "dept",
          "cong", "sec", "stat", "pub", "l", "u.s", "h.r", "s.j", "h.j", "s.con", "h.con", "e.o", "d.c"}


def sentences(text: str) -> int:
    """How many sentences: a period, ? or ! followed by a space and a capital, but not after an abbreviation or an
    initial ("S.J. Res. 213", "H.R. 3495", "Sen. Schiff", "U.S.")."""
    n = 1
    for m in re.finditer(r"(\S+?)[.!?]\s+(?=[A-Z])", text):
        tok = m.group(1).lower().strip("()\"'")
        if tok in ABBREV or len(tok) == 1 or re.fullmatch(r"(?:[a-z]\.)+[a-z]?", tok):
            continue
        n += 1
    return n


def check(r: dict, text: str, allow: set[str] = frozenset()) -> list[str]:
    """Problems with an answer {summary, quotes} against the documents' text (empty list: every check passed)."""
    summary, quotes = (r.get("summary") or "").strip(), [q for q in (r.get("quotes") or []) if q.strip()]
    t, t2 = forms(text)
    probs = []
    words = summary.split()
    if len(words) > MAX_WORDS:
        probs.append(f"{len(words)} words; write at most 25 (hard limit {MAX_WORDS})")
    if sentences(summary) > 1:
        probs.append("more than one sentence")
    if not quotes:
        probs.append("no quotes")
    for q in quotes:
        nq = norm(q)
        if "..." in q or "…" in q:
            probs.append(f"quote has an ellipsis: {q[:60]!r}")
        elif not nq or (nq not in t and nq not in t2 and nq.replace("-", "") not in t.replace("-", "")):
            probs.append(f"quote not in the documents: {q[:70]!r}")
    for n in re.findall(r"\d[\d,.]*\d|\d", summary):
        if n.rstrip(".,") not in t:
            probs.append(f"number not in the documents: {n}")
    for i, w in enumerate(re.findall(r"[A-Za-z][A-Za-z'’\-]*[A-Za-z]|[A-Za-z]", summary)):
        if not w[0].isupper():
            continue
        if i == 0 and not (w.isupper() and len(w) > 1):   # the sentence's own first word, unless it is an acronym
            continue
        base = re.sub(r"['’]s$", "", w).lower()
        if base not in allow and base not in t:
            probs.append(f"word not in the documents: {w}")
    if m := PRONOUN.search(summary):
        probs.append(f"gendered pronoun: {m.group(0)}")
    if m := JUDGMENT.search(summary):
        probs.append(f"judgment word: {m.group(0)}")
    if FORMATTING.search(summary):
        probs.append("formatting or quotation characters in the sentence")
    qtext = norm(" ".join(quotes))
    for in_sentence, in_quotes in CLAIMS:
        if m := in_sentence.search(summary):
            if not in_quotes.search(qtext):
                probs.append(f"says '{m.group(0)}' but none of your quotes does")
    return probs


def make_client():
    import anthropic

    ws = os.environ.get("ANTHROPIC_WORKSPACE_ID")
    return anthropic.Anthropic(default_headers={"anthropic-workspace-id": ws} if ws else None)


def ask(client, headline: str, texts: list[tuple[str, str]], problems: list[str] | None = None) -> dict:
    """Claude's answer {summary, quotes} for one story; summary '' when the documents add nothing."""
    share = MAX_TEXT_CHARS // max(len(texts), 1)
    body = f"Headline: {headline}\n\n" + "\n\n".join(
        f"<document title=\"{title}\">\n{text[:share]}\n</document>" for title, text in texts)
    if problems:
        body += "\n\nYour last answer failed these checks: " + "; ".join(problems) + \
                ". Fix them and answer again. Quotes must be copied exactly from the documents."
    msg = client.messages.create(model=MODEL, max_tokens=MAX_TOKENS, system=SYSTEM,
                                 output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
                                 messages=[{"role": "user", "content": body}])
    if msg.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"summary call ended with {msg.stop_reason}")
    out = json.loads("".join(b.text for b in msg.content if b.type == "text"))
    return {"summary": (out.get("summary") or "").strip(), "quotes": list(out.get("quotes") or [])}


def summarize(stories: list[dict], llm, get_text: Callable[[str], str], allow: set[str] = frozenset(),
              client=None) -> tuple[dict, list[dict]]:
    """-> ({headline: sentence} for the stories whose sentence passed, a record of every story).

    Each story: {headline, docs: [{title, url}]}. get_text(url) -> the document's full text (raises on failure).
    With no key, or after an API error, the email goes out without that summary and `llm` holds the send."""
    out, rec = {}, []
    if not llm.available:
        return out, [{"headline": s["headline"], "status": "no_key"} for s in stories]
    client = client or make_client()
    llm.items(min(len(stories), MAX_STORIES))
    for s in stories[:MAX_STORIES]:
        r = {"headline": s["headline"], "status": None, "tries": [], "summary": "", "quotes": []}
        texts, why = [], []
        for d in s["docs"][:MAX_DOCS]:
            try:
                texts.append((d["title"], get_text(d["url"])))
            except Exception as exc:
                why.append(f"{d['url']}: {type(exc).__name__}")
        if not texts:
            r["status"] = "no_text"
            llm.item_failed(f"summary: {s['headline'][:60]}", "no document text: " + "; ".join(why))
            rec.append(r)
            continue
        alltext = "\n".join(t for _, t in texts)
        problems = None
        for attempt in (1, 2):
            try:
                ans = ask(client, s["headline"], texts, problems)
            except Exception as exc:   # recorded: it holds the send
                llm.failed(f"summary: {s['headline'][:60]}", exc)
                r["status"] = "api_error"
                break
            llm.ok()
            probs = check(ans, alltext, allow) if ans["summary"] else []
            r["tries"].append({**ans, "problems": probs})
            if not ans["summary"]:
                r["status"] = "empty"
                break
            if not probs:
                r["status"], r["summary"], r["quotes"] = "shown", ans["summary"], ans["quotes"]
                out[s["headline"]] = ans["summary"]
                break
            problems = probs
        else:
            r["status"] = "failed_checks"
            print(f"summary dropped after two tries: {s['headline'][:70]}: {r['tries'][-1]['problems']}", file=sys.stderr)
        rec.append(r)
    for s in stories[MAX_STORIES:]:
        rec.append({"headline": s["headline"], "status": "over_cap"})
    return out, rec
