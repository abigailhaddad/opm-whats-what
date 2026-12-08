"""The weekly run: new items -> triage -> one batch of reads -> verify -> grouping -> digest.

Steps
  1. New items = in data/items.json, not baseline, not yet digested.
     (--start/--end instead selects by publication date, for tests/backfill.)
     Items that triage.not_new_reason says are old (linked only from an archive page,
     or dated / naming a year well before we first saw them) are set aside: recorded,
     listed at the bottom of the digest, never sent to the model.
  2. Triage: read in full vs one line.
  3. Fetch full text; pair each news release / CHCO memo with the Federal
     Register rule it describes (recent rule with the most title words in common).
  4. Count input tokens (free) and refuse to submit if the estimated batch cost
     exceeds --cap. The digest still goes out, listing everything as unread.
  5. One Message Batch (50% price): a read per document + a cross-check per pair,
     on READ_MODEL. The grouping into stories is one small call on SYNTH_MODEL.
  6. Verify every quote against its document and page, twice (confirm.py): a failed one
     is retried once, then left out and counted in the digest.
     A quote that stops mid-sentence is grown to the whole sentence.
     The digest prints story headlines, links and quotes only; a second model checks each
     headline against its documents (claims.py).
  7. Write digests/<date>.md; mark items digested. <date> is today (UTC on the
     runner) or $DIGEST_DATE, which the workflow sets once per run.

The site workflow publishes the digest file (and its RSS entry) once this commits it.
Usage: python src/weekly.py [--start 2026-10-19 --end 2026-10-25] [--cap 3] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HELD_EXIT = 3   # topic-mail's code for a held run: nothing published, the run fails
sys.path.insert(0, str(ROOT / "src"))

from anthropic.types.message_create_params import MessageCreateParamsNonStreaming  # noqa: E402
from anthropic.types.messages.batch_create_params import Request  # noqa: E402

from claims import check_stories  # noqa: E402
from confirm import Held, confirm, note  # noqa: E402
from fetch_text import document_text, own_summary  # noqa: E402
from synthesize import synthesize  # noqa: E402
from read import (PRICES, CrossCheck, build_crosscheck_request, build_request,  # noqa: E402
                  count_input_tokens, make_client, parse_message)
from triage import not_new_reason, triage  # noqa: E402
from verify import check  # noqa: E402

STORE = ROOT / "data" / "items.json"
DIGESTS = ROOT / "digests"
# Per-document reads and cross-checks are the bulk of the tokens (full document texts), so they
# run on Sonnet 5.5 (half Opus 5.5's price). Every quote they return is still checked against the
# document by verify.py and audit.py. The grouping call only sees summaries and finding headlines,
# is small, and writes the digest's headlines and takeaways, so it stays on Opus 5.5.
READ_MODEL, READ_EFFORT = "claude-sonnet-5-5", "high"
SYNTH_MODEL, SYNTH_EFFORT = "claude-opus-5-5", "medium"
EST_OUTPUT_PER_REQUEST = 12000
STATUS_RANK = {"opposite": 0, "absent": 1, "vague": 2, "in": 3}   # internal ranking only; never shown to the reader
STOP = set("the a an and of for to in on with by under from its is are opm rule final proposed office "
           "personnel management federal".split())


def anchor(title: str) -> str:
    """GitHub's heading anchor for '### [title](url)': lowercase, drop punctuation, spaces to hyphens."""
    return re.sub(r"[^a-z0-9 \-]", "", title.lower()).replace(" ", "-")


def words(title: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z\-]{2,}", title.lower()) if w not in STOP}


def pick_items(store: dict, start: str | None, end: str | None) -> list[dict]:
    if start:
        return [v for v in store.values() if start <= (v.get("date") or "") <= end
                and v["source"] in ("fr", "chco", "news")]
    return [v for v in store.values() if not v.get("baseline") and not v.get("digested_at")]


def pair_companions(reads: list[dict], store: dict) -> list[tuple[dict, dict]]:
    """Pair each news release / CHCO memo with the FR rule it most likely describes:
    a Rule or Proposed Rule published in the 21 days before it (or up to 3 days after), sharing >= 2
    significant title words, or whose title appears in the companion's title."""
    rules = [v for v in store.values() if v["source"] == "fr" and v.get("kind") in ("Rule", "Proposed Rule")]
    rules += [r for r in reads if r["source"] == "fr" and r.get("kind") in ("Rule", "Proposed Rule") and r not in rules]
    pairs = []
    for c in reads:
        if c["source"] not in ("news", "chco") or not c.get("date"):
            continue
        cd = date.fromisoformat(c["date"])
        best, best_score = None, 1
        for r in rules:
            # OPM often issues the release a day or two before the rule's Federal Register date
            if not r.get("date") or not (cd - timedelta(days=21) <= date.fromisoformat(r["date"]) <= cd + timedelta(days=3)):
                continue
            shared = words(c["title"]) & words(r["title"])
            # one shared word is enough if it's distinctive ("time-in-grade"); a wrong
            # pairing only costs one request, since the model checks describes_this_rule
            score = len(shared) + sum(1 for w in shared if "-" in w or len(w) >= 9)
            rule_title = re.sub(r"[^a-z0-9]+", " ", r["title"].lower()).strip()
            if len(rule_title) >= 20 and rule_title in re.sub(r"[^a-z0-9]+", " ", c["title"].lower()):
                score = max(score, 99)   # the rule's whole title appears in the companion's title
            if score > best_score:
                best, best_score = r, score
        if best:
            pairs.append((c, best))
    return pairs


def poll(client, batch_id: str, max_hours: float = 5.0):
    deadline = time.time() + max_hours * 3600
    while True:
        b = client.messages.batches.retrieve(batch_id)
        if b.processing_status == "ended":
            return b
        if time.time() > deadline:
            raise TimeoutError(f"batch {batch_id} not finished after {max_hours} h")
        print(f"  batch {b.processing_status}: {b.request_counts.processing} processing", flush=True)
        time.sleep(60)


def render(today: str, reads: list[dict], one_lines: list[dict], results: dict, crosses: list,
           failures: list[str], cost: float, store: dict, capped: str | None, left_out=()) -> str:
    """The plain list, used when the grouping call fails: each document's title and its quotes."""
    L = [f"# OPM what's what — {today}", "", f"{len(reads)} new documents. {QUOTES_LINE}"]
    if note(left_out):
        L += ["", note(left_out)]
    if capped:
        L += ["", f"**Not read this week:** {capped}"]
    for it in reads:
        L += ["", f"## [{it['title']}]({it['url']})", "*" + f"{it.get('kind') or it['source']}, {it.get('date')}" + "*", ""]
        r = results.get(it["url"])
        if not r:
            L.append("_Not read (see notes at the end)._")
            continue
        for f in r["findings"]["items"][:3]:
            L += [_quote_md(f), ""]
    if one_lines:
        L += ["", "## Also new (not read)", ""]
        L += [f"- [{it['title']}]({it['url']}) — {it.get('kind') or it['source']}, "
              f"{it.get('date') or 'first seen ' + it['first_seen'][:10]}" for it in one_lines]
    L += _closing_soon(today, store)
    L += ["", "---", f"{MODELS_LINE} Cost this run: ${cost:.2f}."]
    if failures:
        L += ["", "**Problems this run:**"] + [f"- {x}" for x in failures]
    return "\n".join(L) + "\n"


QUOTES_LINE = "Headlines are written by Claude; everything indented is quoted from the document."


def _quote_md(f: dict) -> str:
    q = _flat_quote(f["quote"]).replace("``", "“").replace("''", "”")
    start = "…" if q[:1].islower() else ""
    end = "" if re.search(r"""[.!?]["”')\]]*$""", q) else "…"
    return f"> “{start}{q}{end}” (p. {f['page']})"


def _closing_soon(today: str, store: dict) -> list[str]:
    last = (date.fromisoformat(today) + timedelta(days=45)).isoformat()
    soon = sorted([v for v in store.values() if v["source"] == "fr" and v.get("comments_close")
                   and today <= v["comments_close"] <= last], key=lambda v: v["comments_close"])
    if not soon:
        return []
    return ["", "## Comment periods closing soon", ""] + [f"- [{v['title']}]({v['url']}) ({v['comments_close']})" for v in soon]


MODELS_LINE = (f"Reading: {READ_MODEL} (batch, effort {READ_EFFORT}); "
               f"grouping into stories: {SYNTH_MODEL} (effort {SYNTH_EFFORT}); "
               f"headlines checked against the documents by {SYNTH_MODEL}.")


def render_not_new(old: list[tuple[dict, str]]) -> str:
    """Collapsed list of items set aside as old, so a wrong call is visible to the reader."""
    if not old:
        return ""
    L = ["", f"<details><summary>Not treated as new ({len(old)}): first seen this week, but archived or old</summary>", ""]
    L += [f"- [{it['title'] or it['url']}]({it['url']}) — {why}" for it, why in
          sorted(old, key=lambda o: (o[0].get("title") or "", o[0]["url"]))]
    L += ["", "Recorded in data/items.json; not read. Rule: triage.not_new_reason.", "</details>"]
    return "\n".join(L) + "\n"


def mark_not_new(store: dict, old: list[tuple[dict, str]], now: str) -> None:
    for it, why in old:
        store[it["url"]]["not_new"] = why
        store[it["url"]]["digested_at"] = now   # listed once, then never again


def _flat(s: str) -> str:
    """Model text sometimes contains its own markdown list; keep each finding to one bullet."""
    s = re.sub(r"\s*\n\s*[-*]\s+", "; ", s)
    s = re.sub(r"[;,]\s*;", ";", re.sub(r"\s+", " ", s))
    return s.replace(":;", ":").strip()


def _flat_quote(s: str) -> str:
    """Quotes keep their literal newlines (and sometimes a stray [[Page N]] marker the
    model copied across a page break) for exact verification against the source. Collapse
    both before display, or a blank line inside the quote ends the markdown blockquote early
    and spills the rest of the quote out as a loose paragraph after the bullet."""
    s = re.sub(r"\[\[Page \d+\]\]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def render_stories(today, syn, results, crosses, one_lines, failures, cost, store, capped, left_out=()) -> str:
    """Headlines, document links and quotes. No model-written summaries (2026-12-07: they kept overstating)."""
    docs, fmap = syn["docs"], syn["fmap"]
    n_docs = len(docs)
    if not docs and not one_lines and not failures and not capped:
        # first line is a marker the workflow checks to skip opening an issue
        return f"NOTHING NEW\n\n# OPM what's what — {today}\n\nNothing new from OPM this week.\n"
    L = [f"# OPM what's what — {today}", "",
         f"{n_docs} new document{'s' if n_docs != 1 else ''} this week. {QUOTES_LINE}"]
    if note(left_out):
        L += ["", note(left_out)]
    if capped:
        L += ["", f"**Not read this week:** {capped}"]
    for n, story in enumerate(syn["stories"], 1):
        L += ["", f"## {n}. {story['headline']}", ""]
        for d in story["doc_ids"]:
            it = docs[d]
            L += [f"[{it['title']}]({it['url']}) ({it.get('kind')}, {it.get('date')})", ""]
        for fid in story["key_findings"]:
            if not fid.startswith("X"):
                L += [_quote_md(fmap[fid][1]), ""]
    routine = [docs[d] for d in syn["routine"]]
    if routine or one_lines:
        L += ["", "## Also new", ""]
        L += [f"- [{it['title']}]({it['url']}) ({it.get('kind') or it['source']}, "
              f"{it.get('date') or 'first seen ' + it['first_seen'][:10]})" for it in routine + one_lines]
    L += _closing_soon(today, store)
    L += ["", "---", f"{MODELS_LINE} Cost this run: ${cost:.2f}."]
    probs = failures + syn.get("problems", [])
    if probs:
        L += ["", "**Problems this run:**"] + [f"- {x}" for x in probs]
    return "\n".join(L) + "\n"


def synthesis(raw: dict, reads: list[dict], crosses: list) -> dict:
    """Run the grouping call once per week and cache it in raw["synthesis"]; later
    re-renders reuse it. Read items with no result are not part of any story."""
    from synthesize import build_payload
    read_items = [it for it in reads if it["url"] in raw["results"]]
    _, docs, fmap = build_payload(read_items, raw["results"], crosses)
    if "synthesis" not in raw:
        if not read_items:
            raw["synthesis"] = {"stories": [], "routine": [], "problems": [], "cost_usd": 0.0}
        else:
            s = synthesize(make_client(), read_items, raw["results"], crosses, model=SYNTH_MODEL, effort=SYNTH_EFFORT)
            raw["synthesis"] = {k: s[k] for k in ("stories", "routine", "problems", "cost_usd")}
        raw["synthesis"]["doc_urls"] = {d: it["url"] for d, it in docs.items()}
    elif raw["synthesis"].get("doc_urls") != {d: it["url"] for d, it in docs.items()}:
        raise SystemExit("saved grouping refers to documents in a different order; delete raw['synthesis'] and rerun")
    return {**raw["synthesis"], "docs": docs, "fmap": fmap}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--cap", type=float, default=3.0, help="max estimated $ (batch prices) per run")
    ap.add_argument("--dry-run", action="store_true", help="count tokens and stop before the batch")
    ap.add_argument("--from-json", help="re-render a digest from a saved <digest>.json (no model calls)")
    args = ap.parse_args()
    today = os.environ.get("DIGEST_DATE") or date.today().isoformat()
    date.fromisoformat(today)   # a malformed DIGEST_DATE fails here, before anything is written

    store = json.loads(STORE.read_text())
    items = pick_items(store, args.start, args.end)
    old = [] if args.start else [(it, why) for it in items if (why := not_new_reason(it))]
    items = [it for it in items if it["url"] not in {o["url"] for o, _ in old}]
    if old:
        print(f"{len(old)} item(s) first seen recently but archived or old; recorded, not read:")
        for it, why in old:
            print(f"  {it['title'][:70]} ({why})")
    DIGESTS.mkdir(exist_ok=True)
    out = DIGESTS / (f"{today}.md" if not args.start else f"test-{args.start}.md")
    errors_file = ROOT / "data" / "collect_errors.json"
    collect_errors = json.loads(errors_file.read_text()) if errors_file.exists() and not args.start else []
    if collect_errors and not args.from_json:
        # a source we couldn't read means the week may be incomplete, and a quiet week would look the same (collect.py
        # fails the run first; this is for a weekly.py run on its own): nothing is written, items stay new
        print("HELD: sources could not be collected: " + "; ".join(f"{e['source']}: {e['error']}" for e in collect_errors),
              file=sys.stderr)
        return HELD_EXIT
    if not items and not args.start and not args.from_json:
        if out.exists():   # a rerun the same day must not replace that day's real digest
            # (old items stay unmarked, so next week's digest lists them)
            print(f"{out.name} already exists and nothing is new; leaving it")
            return 0
    reads = [it for it in items if triage(it)[0] == "read"]
    one_lines = [it for it in items if triage(it)[0] == "one_line"]
    print(f"{len(items)} new items: {len(reads)} to read, {len(one_lines)} one line")

    failures, texts = [], {}
    for it in reads:
        try:
            texts[it["url"]] = document_text(it)
        except Exception as e:  # listed in the digest, never silently dropped
            failures.append(f"Couldn't fetch [{it['title']}]({it['url']}): {e}")
    pairs = []   # the release-vs-rule comparison is off (2026-12-07): the digest prints headlines and quotes only

    if args.from_json:
        raw = json.loads(Path(args.from_json).read_text())
        by_url = {**{it["url"]: it for it in reads}, **{v["url"]: v for v in store.values()}}
        crosses = [(by_url[c], by_url[r], x) for c, r, x in raw["crosses"]]
        syn = synthesis(raw, reads, crosses)
        Path(args.from_json).write_text(json.dumps(raw, indent=1, ensure_ascii=False))
        md = render_stories(today, syn, raw["results"], crosses, one_lines, raw["failures"],
                            raw["cost_usd"] + raw["synthesis"]["cost_usd"], store, None, raw.get("left_out", []))
        Path(args.from_json).with_suffix(".md").write_text(md, encoding="utf-8")
        print("re-rendered", args.from_json)
        return 0

    client = make_client()
    reqs = {}
    for i, it in enumerate([it for it in reads if it["url"] in texts]):
        reqs[f"read-{i}"] = ("read", it, build_request(it, texts[it["url"]], own_summary(it, texts[it["url"]]), READ_MODEL, READ_EFFORT))
    for j, (c, r) in enumerate(pairs):
        reqs[f"cross-{j}"] = ("cross", (c, r), build_crosscheck_request(c, texts[c["url"]], r, texts[r["url"]], READ_MODEL, READ_EFFORT))

    n_in = sum(count_input_tokens(client, q) for _, _, q in reqs.values())
    pin, pout = PRICES[READ_MODEL]
    est = (n_in * pin + len(reqs) * EST_OUTPUT_PER_REQUEST * pout) / 1e6 * 0.5
    print(f"{len(reqs)} requests, {n_in:,} input tokens; estimated batch cost ${est:.2f} (cap ${args.cap:.2f})")
    capped = None
    if est > args.cap:
        capped = (f"the estimated cost (${est:.2f} for {n_in:,} input tokens) exceeded this run's ${args.cap:.2f} cap, "
                  f"so nothing was sent to the model. Raise the cap and rerun to read these.")
    if args.dry_run:
        return 0

    results, crosses, cost = {}, [], 0.0
    if reqs and not capped:
        batch = client.messages.batches.create(requests=[
            Request(custom_id=cid, params=MessageCreateParamsNonStreaming(**q)) for cid, (_, _, q) in reqs.items()])
        print("batch", batch.id, flush=True)
        poll(client, batch.id)
        for res in client.messages.batches.results(batch.id):
            kind, obj, q = reqs[res.custom_id]
            title = obj["title"] if kind == "read" else f"cross-check {obj[0]['title']}"
            if res.result.type != "succeeded":
                failures.append(f"Model request for {title!r} {res.result.type}")
                continue
            try:
                r = parse_message(res.result.message, READ_MODEL, schema=None if kind == "read" else CrossCheck, batch=True)
            except Exception as e:
                failures.append(f"Model output for {title!r} unusable: {e}")
                continue
            cost += r["cost_usd"]   # the batch is paid for whatever happens next
            try:
                if kind == "read":
                    r["verification"] = check(texts[obj["url"]], r["findings"]["items"])
                    results[obj["url"]] = r
                else:
                    c, rule = obj
                    ds = r["findings"]["discrepancies"]
                    vc = check(texts[c["url"]], [{"quote": d["companion_quote"], "page": d["companion_page"]} for d in ds])
                    vr = check(texts[rule["url"]], [{"quote": d["rule_quote"], "page": d["rule_page"]} for d in ds])
                    r["verification"] = [(a["status"], b["status"]) for a, b in zip(vc, vr)]
                    crosses.append((c, rule, r))
            except Exception as e:
                failures.append(f"Quote check failed for {title!r}: {type(e).__name__}: {e}")

    unread = [it for it in reads if it["url"] not in results]
    for it in unread:
        why = "cost cap exceeded" if capped else "no result"
        if capped or not any(it["url"] in f for f in failures):
            failures.append(f"Not read ({why}): [{it['title']}]({it['url']})")
    if unread:
        failures.append(f"{len(unread)} item(s) were not read and stay new; the next run will try them again.")
    raw = {"results": results, "crosses": [(c["url"], r["url"], x) for c, r, x in crosses],
           "failures": failures, "cost_usd": round(cost, 4)}
    out.with_suffix(".json").write_text(json.dumps(raw, indent=1, ensure_ascii=False))   # paid reads are on disk first
    by_url = {**{v["url"]: v for v in store.values()}, **{it["url"]: it for it in reads}}
    try:
        left_out, retry_cost = confirm(client, READ_MODEL, READ_EFFORT, results, crosses, texts, by_url)
    except Held as e:   # nothing is published or marked read; the next run reads the same items again
        print(f"HELD: {e}", file=sys.stderr)
        return HELD_EXIT
    cost += retry_cost
    raw.update(left_out=left_out, claim_flags=[], cost_usd=round(cost, 4),
               crosses=[(c["url"], r["url"], x) for c, r, x in crosses])
    if note(left_out):
        print(note(left_out))
    out.with_suffix(".json").write_text(json.dumps(raw, indent=1, ensure_ascii=False))   # paid results are on disk before grouping
    try:
        syn = synthesis(raw, reads, crosses)
        story_log, story_cost = check_stories(client, syn["stories"], syn["docs"], texts)
        raw["claim_flags"] += story_log
        raw["synthesis"]["stories"] = syn["stories"]
        raw["synthesis"]["cost_usd"] = round(raw["synthesis"]["cost_usd"] + story_cost, 4)
        md = render_stories(today, syn, results, crosses, one_lines, failures,
                            cost + raw["synthesis"]["cost_usd"], store, capped, left_out)
    except Held as e:
        print(f"HELD: {e}", file=sys.stderr)
        return HELD_EXIT
    except Exception as e:   # the reading is paid for: still publish it, as the plain list
        failures.append(f"The grouping step failed ({type(e).__name__}: {e}); this is the plain list instead.")
        raw["failures"] = failures
        md = render(today, reads, one_lines, results, crosses, failures, cost, store, capped, left_out)
    out.write_text(md + render_not_new(old), encoding="utf-8")
    out.with_suffix(".json").write_text(json.dumps(raw, indent=1, ensure_ascii=False))
    unread_urls = {it["url"] for it in unread}
    if not args.start:  # tests never mark items digested
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for it in items:
            if it["url"] not in unread_urls:   # an item that was never read must not disappear from the next run
                store[it["url"]]["digested_at"] = now
        mark_not_new(store, old, now)
        STORE.write_text(json.dumps(store, indent=1, ensure_ascii=False, sort_keys=True))
    print(f"wrote {out.relative_to(ROOT)}; cost ${cost:.2f}; problems: {len(failures)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
