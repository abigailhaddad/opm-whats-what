"""Does each story headline follow from its documents? The only model-written sentences the digest prints.

A different model from the writer checks it. One that fails gets one rewrite and one re-check, then is replaced by the
document's own title. A checker or rewrite call that breaks, or gives no verdict, stops the run (confirm.Held).
"""
from __future__ import annotations

import json

from pydantic import BaseModel

from confirm import Held
from read import parse_message

CHECK_MODEL, CHECK_EFFORT = "claude-opus-5-5", "medium"
WRITE_MODEL, WRITE_EFFORT = "claude-sonnet-5-5", "high"


class Verdict(BaseModel):
    id: str
    supported: bool
    problem: str


class Verdicts(BaseModel):
    verdicts: list[Verdict]


class Rewrite(BaseModel):
    id: str
    text: str
    detail: str


class Rewrites(BaseModel):
    rewrites: list[Rewrite]


def _schema(key: str, fields: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": [key], "properties": {key: {
        "type": "array", "items": {"type": "object", "additionalProperties": False, "required": list(fields),
                                   "properties": {k: {"type": t} for k, t in fields.items()}}}}}


VERDICT_SCHEMA = _schema("verdicts", {"id": "string", "supported": "boolean", "problem": "string"})
REWRITE_SCHEMA = _schema("rewrites", {"id": "string", "text": "string", "detail": "string"})

CHECK = """You are fact-checking sentences before they are published. Check each entry only against the documents below.

An entry is unsupported if a careful reader of the documents would call any part of it wrong or overstated:
- force changed: "may" or "encourages" written as "must", "requires", "only" or "now"; one permitted route written as the
  only route;
- a fact, number, date, actor, scope or condition that the documents don't state, or state differently, including a
  shortened name that changes which thing is meant;
- the writer's own conclusion presented as fact (that something is inconsistent, softer, new, missing or sweeping)
  unless the text plainly shows it;
- a claim that two provisions or documents are inconsistent, conflict or are left unreconciled, unless a document says so
  itself: two rules that deal with different moments or conditions are not inconsistent;
- any remark about what a summary, lead-in, preamble, text or document does not mention, say, name or explain;
- a change that takes effect on a later date, described as done or in effect, where neither the entry's text nor its
  detail gives that date (check the headline and detail together, not separately);
Plain paraphrase, shortening and plain-English wording are fine when the meaning is unchanged. Do not flag style, or
what an entry leaves out unless leaving it out makes the sentence false.

Return one verdict for every id. problem: empty when supported, otherwise one sentence naming the unsupported words
and what the document actually says.

<entries>
{entries}
</entries>

{documents}"""

REWRITE = """A fact-checker rejected these sentences. Rewrite each so that every part is supported by the documents below,
fixing the stated problem and changing nothing else. Delete a claim that can't be supported instead of softening it.
Keep the id. text is the main sentence or headline; detail is the longer part (empty if the entry had none).

<entries>
{entries}
</entries>

{documents}"""


def _call(client, model: str, effort: str, prompt: str, schema: dict, parsed) -> tuple[dict, float]:
    with client.messages.stream(
        model=model, max_tokens=32000,
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        messages=[{"role": "user", "content": prompt}],
    ) as s:
        msg = s.get_final_message()
    out = parse_message(msg, model, schema=parsed)
    return out["findings"], out["cost_usd"]


def _documents(docs: list[tuple[str, str]]) -> str:
    return "\n\n".join(f"<document title={json.dumps(t)}>\n{x}\n</document>" for t, x in docs)


def judge(client, entries: list[dict], docs: list[tuple[str, str]]) -> tuple[dict[str, str], float]:
    """-> ({id of each unsupported entry: problem}, cost). Every id must get a verdict."""
    out, cost = _call(client, CHECK_MODEL, CHECK_EFFORT,
                      CHECK.format(entries=json.dumps(entries, indent=1), documents=_documents(docs)),
                      VERDICT_SCHEMA, Verdicts)
    verdicts = {v["id"]: v for v in out["verdicts"]}
    missing = [e["id"] for e in entries if e["id"] not in verdicts]
    if missing:
        raise Held(f"the checker gave no verdict for {missing}")
    return {e["id"]: verdicts[e["id"]]["problem"] for e in entries if not verdicts[e["id"]]["supported"]}, cost


def rewrite(client, entries: list[dict], docs: list[tuple[str, str]]) -> tuple[dict[str, dict], float]:
    out, cost = _call(client, WRITE_MODEL, WRITE_EFFORT,
                      REWRITE.format(entries=json.dumps(entries, indent=1), documents=_documents(docs)),
                      REWRITE_SCHEMA, Rewrites)
    return {r["id"]: r for r in out["rewrites"]}, cost


def check_entries(client, entries: list[dict], docs, no_rewrite=()) -> tuple[dict[str, dict | None], list[dict], float]:
    """Judge, rewrite once, re-judge.
    entries: [{"id", "text", "detail"}]. -> ({id: new entry, or None to remove}, [log of every flag], cost)."""
    try:
        bad, cost = judge(client, entries, docs)
        changes = {i: None for i in bad}
        log = [{**e, "problem": bad[e["id"]]} for e in entries if e["id"] in bad]
        retry = [x for x in log if x["id"] not in no_rewrite]
        if retry:
            new, c = rewrite(client, retry, docs)
            cost += c
            again = [{"id": x["id"], "text": new[x["id"]]["text"], "detail": new[x["id"]]["detail"]}
                     for x in retry if x["id"] in new and new[x["id"]]["text"].strip()]
            if again:
                still, c = judge(client, again, docs)
                cost += c
                for e in again:
                    entry = next(x for x in log if x["id"] == e["id"])
                    entry["rewrite"] = {"text": e["text"], "detail": e["detail"], "problem": still.get(e["id"], "")}
                    if e["id"] not in still:
                        changes[e["id"]] = e
    except Held:
        raise
    except Exception as e:
        raise Held(f"claim check failed: {type(e).__name__}: {e}") from e
    return changes, log, cost


def check_stories(client, stories: list[dict], docs: dict, texts: dict) -> tuple[list[dict], float]:
    """Each story headline against its documents; edits stories in place. -> (log, cost).
    Takeaways are not printed, so they are cleared and never saved unchecked."""
    log, cost = [], 0.0
    for n, story in enumerate(stories):
        story["takeaway"] = ""
        its = [docs[d] for d in story["doc_ids"]]
        if not its or story["headline"] == its[0]["title"]:
            continue
        entries = [{"id": "T", "text": story["headline"], "detail": ""}]
        changes, flags, c = check_entries(client, entries, [(it["title"], texts[it["url"]]) for it in its])
        cost += c
        log += [{**x, "id": f"story {n + 1}", "url": its[0]["url"]} for x in flags]
        if "T" in changes:
            story["headline"] = changes["T"]["text"] if changes["T"] else its[0]["title"]
    return log, cost
