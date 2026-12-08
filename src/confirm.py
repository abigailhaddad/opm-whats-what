"""Nothing unconfirmed gets into a digest, and one bad quote doesn't stop it.

The same rule as the other newsletters (2026-12-07; before this, one unconfirmed quote failed the whole run): a finding
must pass both quote checks, verify.py on the text the model read and audit.py on a second extraction. A finding that
fails gets one retry that asks the model for the exact passage. If it still fails it is removed, before grouping, and
the digest says how many were left out and from which document. audit.py still runs afterwards as a backstop.

What does stop the run (Held): the retry call or the second extraction breaking, or more than half of all findings
failing, which points to our code or a source's layout and not to the model's copying.
"""
from __future__ import annotations

import json

from pydantic import BaseModel

import audit
from read import parse_message
from verify import check, extend


class Held(RuntimeError):
    pass


class Requoted(BaseModel):
    id: int
    headline: str
    what_changes: str
    quote: str
    page: int


class Requote(BaseModel):
    items: list[Requoted]


SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["items"],
    "properties": {"items": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["id", "headline", "what_changes", "quote", "page"],
        "properties": {"id": {"type": "integer"}, "headline": {"type": "string"}, "what_changes": {"type": "string"},
                       "quote": {"type": "string"}, "page": {"type": "integer"}}}}},
}

RETRY = """The quotes in these findings could not be found, word for word and on the cited page, in the document below.

For each finding, copy the passage that supports it again, character for character: every word, in order, nothing
left out, nothing joined from two places. Do not cross a [[Page N]] marker. page is the number in the last [[Page N]]
marker before the quote. Change headline or what_changes only where the exact passage doesn't support them. Keep the id.

<findings>
{findings}
</findings>

<document>
{text}
</document>"""


def second_check(source, item: dict) -> bool:
    return source.find(item["quote"], item["page"])[0] in ("ok", "too_short")


def retry(client, model: str, effort: str, text: str, failed: dict[int, dict]) -> tuple[dict[int, dict], float]:
    """One call for one document's failed findings -> ({id: new fields}, cost)."""
    findings = [{"id": i, **{k: f[k] for k in ("headline", "what_changes", "quote", "page")}} for i, f in failed.items()]
    with client.messages.stream(
        model=model, max_tokens=32000,
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": RETRY.format(findings=json.dumps(findings, indent=1), text=text)}],
    ) as s:
        msg = s.get_final_message()
    out = parse_message(msg, model, schema=Requote)
    new = {x["id"]: {k: v for k, v in x.items() if k != "id"} for x in out["findings"]["items"] if x["id"] in failed}
    return new, out["cost_usd"]


def confirm(client, model: str, effort: str, results: dict, crosses: list, texts: dict, items_by_url: dict,
            source_for=None) -> tuple[list[dict], float]:
    """Edits results and crosses in place so that only confirmed quotes remain.
    -> ([{"url", "title", "findings": [removed findings]}], cost of the retries)."""
    source_for = source_for or audit.Source
    sources = {}

    def source(url: str):
        if url not in sources:
            try:
                sources[url] = source_for(items_by_url[url])
            except Exception as e:
                raise Held(f"second extraction of {url} failed: {type(e).__name__}: {e}") from e
        return sources[url]

    left_out, cost, total, n_out = [], 0.0, 0, 0

    def removed(url: str, finding: dict):
        nonlocal n_out
        n_out += 1
        entry = next((x for x in left_out if x["url"] == url), None)
        if not entry:
            entry = {"url": url, "title": items_by_url[url]["title"], "findings": []}
            left_out.append(entry)
        entry["findings"].append(finding)

    for url, r in results.items():
        items, verification = r["findings"]["items"], r["verification"]
        total += len(items)
        failed = {i: f for i, (f, v) in enumerate(zip(items, verification))
                  if v["status"] != "ok" or not second_check(source(url), f)}
        if failed:
            try:
                new, c = retry(client, model, effort, texts[url], failed)
            except Exception as e:
                raise Held(f"quote retry for {url} failed: {type(e).__name__}: {e}") from e
            cost += c
            for i, fields in new.items():
                candidate = {**items[i], **fields}
                v = check(texts[url], [candidate])[0]   # may correct candidate["page"]
                if v["status"] == "ok" and second_check(source(url), candidate):
                    items[i], verification[i] = candidate, v
                    del failed[i]
        for i in failed:
            removed(url, items[i])
        r["findings"]["items"] = [f for i, f in enumerate(items) if i not in failed]
        r["verification"] = [v for i, v in enumerate(verification) if i not in failed]

    # whole sentences: a quote that stops mid-sentence is grown, if the longer one still passes both checks
    for url, r in results.items():
        for i, f in enumerate(r["findings"]["items"]):
            longer = extend(texts[url], f["quote"])
            if longer != f["quote"]:
                candidate = {**f, "quote": longer}
                v = check(texts[url], [candidate])[0]
                if v["status"] == "ok" and second_check(source(url), candidate):
                    r["findings"]["items"][i], r["verification"][i] = candidate, v

    # cross-check conflicts carry two quotes; no retry, an unconfirmed one is removed
    for c_item, rule_item, x in crosses:
        keep, keep_v = [], []
        for d, (vc, vr) in zip(x["findings"]["discrepancies"], x["verification"]):
            total += 1
            if (vc, vr) == ("ok", "ok") and all(
                    second_check(source(u), {"quote": d[f"{side}_quote"], "page": d[f"{side}_page"]})
                    for u, side in ((c_item["url"], "companion"), (rule_item["url"], "rule"))):
                keep.append(d)
                keep_v.append((vc, vr))
            else:
                removed(c_item["url"], d)
        x["findings"]["discrepancies"], x["verification"] = keep, keep_v

    if n_out * 2 > total:
        raise Held(f"{n_out} of {total} findings failed the quote checks")
    return left_out, cost


def note(left_out: list[dict]) -> str:
    """The line the digest prints when something was removed; empty when nothing was."""
    n = sum(len(x["findings"]) for x in left_out)
    if not n:
        return ""
    where = "; ".join(f"[{x['title']}]({x['url']}) ({len(x['findings'])})" for x in left_out)
    return (f"{n} finding{'s' if n != 1 else ''} left out because the automated checks couldn't confirm "
            f"{'it' if n == 1 else 'them'} against the document: {where}.")
