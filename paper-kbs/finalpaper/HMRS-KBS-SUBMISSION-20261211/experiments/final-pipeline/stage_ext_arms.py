#!/usr/bin/env python3
"""S4 and S5 — arms the recorded run does not contain, under the recorded instructions.

parent_top1      The leaf stage sees only the first-ranked parent. Isolates the
                 cost of committing to one parent (the recorded policy allows two).
bm25_flat        BM25 candidates; selection, reads, packing and answer model are
                 those of the recorded global arm.
rrf_flat         Reciprocal-rank fusion of the dense and BM25 candidate lists.
fallback_global  Scope verification that widens to every eligible leaf instead of
                 the recorded union with the facet selection.

Every trial row has the fields of a recorded row, so the recorded evaluator
scores these arms without change. Selection and answer instructions are the
recorded text; each arm is written once, whole, and skipped on resume.

Run with the kb-mcp Python environment:  stage_ext_arms.py --run <name> --rep N
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import timedelta
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

base = c.load_canonical("run", "retrieval/run.py")
fb = c.load_canonical("run_fallback", "retrieval/run_fallback.py")
fb.check_instructions()  # while HERE still points at the recorded directory
SHELF_INSTRUCTION = fb.SHELF_INSTRUCTION
ANSWER_INSTRUCTION = fb.ANSWER_INSTRUCTION
ROUTE = ("Select the collections you would search for each question. Return "
         "an array of valid collection IDs as each value, best first. "
         "Keep every plausible collection needed to answer multi-part "
         "questions. Pick at least one if unsure. ")
LEAF_INSTRUCTION = ROUTE + "Choose at most three leaf IDs."
RRF_K = 60
ARM = "fallback_global"


def check_routing_text() -> None:
    source = (c.CANON / "retrieval/run.py").read_text(encoding="utf-8")
    source = "".join(source.split()).replace("'", "").replace('"', "")
    for text in (ROUTE, "Choose at most three leaf IDs."):
        c.require("".join(text.split()).replace("'", "").replace('"', "") in source,
                  "routing instruction text drifted from the recorded run")


def fusion(dense: dict, lexical: dict) -> dict:
    """Reciprocal-rank fusion over the union of two scored lists (k = 60)."""
    dense_rank = sorted(dense, key=lambda doc: (-dense[doc], doc))
    lexical_rank = sorted(lexical, key=lambda doc: (-lexical[doc], doc))
    score = {}
    for doc in set(dense) | set(lexical):
        value = 0.0
        if doc in dense_rank:
            value += 1 / (RRF_K + dense_rank.index(doc) + 1)
        if doc in lexical_rank:
            value += 1 / (RRF_K + lexical_rank.index(doc) + 1)
        score[doc] = value
    return score


class Ext(base.Experiment):
    def prepare(self) -> None:
        self.routes = base.load("routes.json")
        self.searches = base.load("searches.json")
        self.recorded = {(row["arm"], row["question_id"]): row
                         for row in base.load("trials.json")["trials"]}
        self.parent_of = {leaf["id"]: leaf["parent"] for leaf in self.fixture["collections"]}
        self.home = {doc["id"]: doc["collection"] for doc in self.fixture["documents"]}
        self.read_cache: dict[str, dict] = {}
        self.saved_calls = 0

    async def cached_read(self, doc: str) -> dict:
        if doc not in self.read_cache:
            try:
                self.read_cache[doc] = await self.read(doc)
            except Exception as error:  # a failed read is recorded, never hidden
                self.read_cache[doc] = {"doc": doc, "error": str(error)}
        return self.read_cache[doc]

    def save_calls(self) -> None:
        path = base.HERE / "model_calls.json"
        previous = base.load("model_calls.json") if path.exists() else []
        base.save("model_calls.json", previous + self.batch_log[self.saved_calls:])
        self.saved_calls = len(self.batch_log)

    def pages(self, leaves) -> int:
        return sum(self.tally[leaf] for leaf in leaves)

    async def parent_top1_scope(self) -> dict:
        """Leaf choice restricted to the first-ranked parent of the recorded parent pass."""
        first = {}
        for q in self.fixture["questions"]:
            qid = q["id"]
            if not q.get("requested_collections"):
                first[qid] = self.routes[qid]["parents"][:1]
        cases = {q["id"]: {"question": q["query"],
                           "options": [self.catalog[leaf] for leaf in self.collections
                                       if self.parent_of[leaf] in first[q["id"]]]}
                 for q in self.fixture["questions"] if q["id"] in first}
        cases = {qid: value for qid, value in cases.items() if value["options"]}
        choice = await self.batches(LEAF_INSTRUCTION, cases, "leaf_parent_top1")
        scope = {}
        for q in self.fixture["questions"]:
            qid = q["id"]
            if q.get("requested_collections"):
                scope[qid] = list(self.routes[qid]["allowed"])
            else:
                options = [leaf for leaf in self.collections if self.parent_of[leaf] in first[qid]]
                scope[qid] = self.valid_ids(choice.get(qid), options, 3)
        base.save("routes-parent_top1.json", {qid: {"scope": leaves, "first_parent": first.get(qid, [])}
                                              for qid, leaves in scope.items()})
        return scope

    def flat_ranks(self, lexical: dict, fused: bool) -> dict:
        ranks = {}
        for q in self.fixture["questions"]:
            qid = q["id"]
            allowed = set(self.routes[qid]["allowed"])
            score = {doc: value for doc, value in lexical["scores"].get(qid, {}).items()
                     if self.home[doc] in allowed}
            if fused:
                dense = {doc: value for leaf in self.routes[qid]["allowed"]
                         for doc, value in self.searches[qid][leaf].get("hits", {}).items()}
                score = fusion(dense, score)
            ranks[qid] = sorted(score.items(), key=lambda row: (-row[1], row[0]))[:8]
        return ranks

    def top1_calls(self, qid, leaves, picks) -> int:
        """Tool operations of the top-1 policy, counted as the recorded run counts.

        The recorded reconstruction charges one catalogue call for the parent
        view and one listing per parent the leaf stage uses. A policy that
        commits to the first parent lists only that one, and a restricted
        question needs no catalogue call.
        """
        question = next(q for q in self.fixture["questions"] if q["id"] == qid)
        visited = self.routes[qid]["parents"]
        catalogs = 0 if question.get("requested_collections") else 1 + min(1, len(visited))
        return catalogs + len(leaves) + self.pages(leaves) + len(picks)

    async def arm(self, name, ranks, scope, calls_for, dense_errors: bool) -> None:
        questions = self.fixture["questions"]
        existing = base.load("trials.json")["trials"] if (base.HERE / "trials.json").exists() else []
        if sum(row["arm"] == name for row in existing) == len(questions):
            print(f"{name}: already recorded", flush=True)
            return
        stages, cases = {}, {}
        for q in questions:
            qid = q["id"]
            cards = {card["id"]: card for leaf in scope[qid] for card in self.shelves[leaf]}
            c.require(all(doc in cards for doc, _ in ranks[qid]),
                      f"{name}/{qid}: a candidate lies outside the selected scope")
            stages[qid] = {"rank": ranks[qid], "scope": scope[qid]}
            if ranks[qid]:
                cases[qid] = {"question": q["query"],
                              "documents": [cards[doc] for doc, _ in ranks[qid]]}
        picked = await self.batches(SHELF_INSTRUCTION, cases, "shelf_" + name)
        for qid, value in stages.items():
            valid = [doc for doc, _ in value["rank"]]
            value["picks"] = self.valid_ids(picked.get(qid), valid, base.READ_LIMIT)
            value["model_error"] = bool(valid and not value["picks"])
        base.save(f"candidates-{name}.json", stages)
        for doc in sorted({doc for value in stages.values() for doc in value["picks"]}):
            await self.cached_read(doc)
        trials, answer_cases = {}, {}
        for q in questions:
            qid = q["id"]
            value = stages[qid]
            source = [self.read_cache[doc] for doc in value["picks"] if "error" not in self.read_cache[doc]]
            evidence = self.pack(source, False)
            denied = q.get("denied_collections", [])
            errors = [self.searches[qid][leaf]["error"] for leaf in value["scope"]
                      if dense_errors and "error" in self.searches[qid].get(leaf, {})]
            errors += [self.read_cache[doc]["error"] for doc in value["picks"]
                       if "error" in self.read_cache[doc]]
            if value["model_error"] or (not value["scope"] and not q.get("requested_collections")):
                errors.append("No usable routing or shelf selection")
            trials[qid] = {
                "arm": name, "question_id": qid, "question_class": q["question_class"],
                "expected": q["expected"],
                "allowed_scope": [d["id"] for d in self.fixture["documents"]
                                  if d["collection"] in self.routes[qid]["allowed"]],
                "expected_status": "complete" if q["expected_status"] == "answered" else q["expected_status"],
                "selected_collections": value["scope"], "denied_collections": denied,
                "read_sources": source, "evidence": evidence, "errors": errors,
                "metrics": {"logical_tool_calls": calls_for(qid, value["scope"], value["picks"]),
                            "seen_source_bytes": sum(len(x["text"].encode("utf-8")) for x in source),
                            "total_source_chars": sum(len(x["text"]) for x in source),
                            "returned_evidence_chars": sum(len(x["text"]) for x in evidence)}}
            if not errors:
                answer_cases[qid] = {"question": q["query"], "restricted": bool(denied),
                                     "passages": evidence}
        answers = await self.batches(ANSWER_INSTRUCTION, answer_cases, "answer_" + name, 4)
        for qid, trial in trials.items():
            answer = answers.get(qid)
            valid = (isinstance(answer, dict) and answer.get("status") in ("complete", "partial", "not_found")
                     and isinstance(answer.get("claims"), list) and all(
                         isinstance(x, dict) and all(isinstance(x.get(k), str) and x[k]
                                                     for k in ("doc", "quote")) for x in answer["claims"]))
            if not valid:
                if not trial["errors"]:
                    trial["errors"].append("OMP did not return a valid answer object")
                answer = {"status": "error", "claims": []}
            trial["status"] = answer["status"]
            trial["answer"] = answer
        rows = [row for row in existing if row["arm"] != name] + list(trials.values())
        base.save("trials.json", {"model": base.MODEL, "fixture_sha256": base.sha("fixture.json"),
                                  "trials": rows})
        self.save_calls()
        print(f"{name}: completed {len(trials)} rows", flush=True)

    async def fallback_global(self) -> None:
        """The recorded verification pass with one change: the second scope is every leaf."""
        questions = self.fixture["questions"]
        if (base.HERE / "trials-fallback-global.json").exists():
            print(f"{ARM}: already recorded", flush=True)
            return
        started = time.perf_counter()
        expanded, cases = {}, {}
        for q in questions:
            qid = q["id"]
            row = self.recorded[("hierarchical", qid)]
            if q.get("denied_collections") or row["status"] == "complete":
                continue
            first = self.routes[qid]["hierarchical"]
            union = list(self.routes[qid]["allowed"])
            added = [leaf for leaf in union if leaf not in first]
            rank = self.ranked(union, self.searches[qid])
            cards = {card["id"]: card for leaf in union for card in self.shelves[leaf]}
            expanded[qid] = {"scope": first, "added": added, "union": union,
                             "rank": [doc for doc, _ in rank]}
            if rank:
                cases[qid] = {"question": q["query"], "documents": [cards[doc] for doc, _ in rank]}
        picked = await self.batches(SHELF_INSTRUCTION, cases, "shelf_" + ARM)
        selections, packs = {}, {}
        for qid, value in expanded.items():
            picks = self.valid_ids(picked.get(qid), value["rank"], base.READ_LIMIT)
            abstained = not picks and bool(value["rank"])
            if abstained:
                picks = value["rank"][:base.READ_LIMIT]
            await asyncio.gather(*(self.cached_read(doc) for doc in picks))
            read = {doc: self.read_cache[doc] for doc in picks if "error" not in self.read_cache[doc]}
            errors = [self.read_cache[doc]["error"] for doc in picks if "error" in self.read_cache[doc]]
            selections[qid] = {"picks": picks, "abstained": abstained, "errors": errors}
            packs[qid] = self.pack([read[doc] for doc in picks if doc in read], False)
        answer_cases = {qid: {"question": next(q["query"] for q in questions if q["id"] == qid),
                              "restricted": False, "passages": packs[qid]}
                        for qid in expanded if not selections[qid]["errors"] and packs[qid]}
        answers = await self.batches(ANSWER_INSTRUCTION, answer_cases, "answer_" + ARM, 4)
        trials, trace = [], {}
        for q in questions:
            qid = q["id"]
            row = self.recorded[("hierarchical", qid)]
            trial = {key: row[key] for key in (
                "question_id", "question_class", "expected", "allowed_scope",
                "expected_status", "denied_collections")}
            trial.update(arm=ARM, selected_collections=row["selected_collections"],
                         read_sources=row["read_sources"], evidence=row["evidence"],
                         errors=list(row["errors"]), status=row["status"], answer=row["answer"])
            first_chars = sum(len(source["text"]) for source in row["read_sources"])
            first_calls = row["metrics"]["logical_tool_calls"]
            trial["metrics"] = {
                "logical_tool_calls": first_calls,
                "seen_source_bytes": sum(len(source["text"].encode("utf-8")) for source in row["read_sources"]),
                "total_source_chars": first_chars,
                "returned_evidence_chars": sum(len(item["text"]) for item in row["evidence"])}
            detail = {"first_pass_status": row["status"],
                      "first_pass_scope": row["selected_collections"],
                      "expanded": qid in expanded}
            if qid in expanded:
                value = expanded[qid]
                answer = answers.get(qid)
                valid = (isinstance(answer, dict) and answer.get("status") in ("complete", "partial", "not_found")
                         and isinstance(answer.get("claims"), list) and all(
                             isinstance(x, dict) and all(isinstance(x.get(k), str) and x[k]
                                                         for k in ("doc", "quote")) for x in answer["claims"]))
                usable = valid and not selections[qid]["errors"] and bool(packs[qid])
                if usable:
                    read = [self.read_cache[doc] for doc in selections[qid]["picks"]
                            if "error" not in self.read_cache[doc]]
                    new_docs = [source for source in read if source["doc"] not in
                                {item["doc"] for item in row["read_sources"]}]
                    added_chars = sum(len(source["text"]) for source in new_docs)
                    added_calls = (len(value["added"]) + len(new_docs) + self.pages(value["added"]))
                    trial.update(selected_collections=value["union"], read_sources=read,
                                 evidence=packs[qid], errors=[], status=answer["status"], answer=answer)
                    trial["metrics"] = {
                        "logical_tool_calls": first_calls + added_calls,
                        "seen_source_bytes": trial["metrics"]["seen_source_bytes"] + sum(
                            len(source["text"].encode("utf-8")) for source in new_docs),
                        "total_source_chars": first_chars + added_chars,
                        "returned_evidence_chars": sum(len(item["text"]) for item in packs[qid])}
                    detail.update(second_pass_status=answer["status"], second_pass_scope=value["union"],
                                  added_leaves=value["added"], second_pass_picks=selections[qid]["picks"],
                                  second_pass_abstained=selections[qid]["abstained"],
                                  new_documents=[source["doc"] for source in new_docs],
                                  added_source_chars=added_chars, added_tool_calls=added_calls)
                else:
                    detail.update(second_pass_status="unusable",
                                  second_pass_errors=selections[qid]["errors"], kept_first_pass=True)
            trials.append(trial)
            trace[qid] = detail
        base.save(f"trials-{ARM}.json", {"model": base.MODEL, "fixture_sha256": base.sha("fixture.json"),
                                         "trials": trials})
        base.save(f"{ARM}-trace.json", {"model": base.MODEL,
                                        "seconds": round(time.perf_counter() - started, 1),
                                        "model_invocations": len(self.batch_log) - self.saved_calls,
                                        "questions": trace})
        self.save_calls()
        print(f"{ARM}: expanded {sorted(expanded)}", flush=True)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--rep", type=int, required=True)
    args = parser.parse_args()
    c.check_frozen(args.run)
    if c.done(args.run, "ext-arms", rep=args.rep):
        print(f"ext-arms rep{args.rep}: already done")
        return 0
    check_routing_text()
    record = c.manifest(args.run)
    c.require(1 <= args.rep <= int(record["replicates"]), "replicate outside the registered range")
    rep_dir = c.run_dir(args.run) / "retrieval" / f"rep{args.rep}"
    c.require((rep_dir / "trials-fallback.json").is_file(), "run stage_retrieval for this replicate first")
    lexical = c.load_json(c.run_dir(args.run) / "bm25" / "bm25_candidates.json")
    base.HERE = rep_dir
    fb.HERE = rep_dir
    c.require(lexical["fixture_sha256"] == base.sha("fixture.json"), "BM25 candidates used another fixture")
    c.ledger(args.run, "ext-arms", "start", rep=args.rep, scripts=c.script_hashes())
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    try:
        with TemporaryDirectory(prefix="hmrs-omp-ext-") as scratch:
            async with base.sse_client("http://127.0.0.1:8000/sse", sse_read_timeout=900) as (read, write):
                async with base.ClientSession(read, write, read_timeout_seconds=timedelta(seconds=150)) as session:
                    await session.initialize()
                    runner = Ext(session, scratch)
                    await runner.catalog_cards()
                    runner.prepare()
                    scope = await runner.parent_top1_scope()
                    ranks = {qid: runner.ranked(leaves, runner.searches[qid]) for qid, leaves in scope.items()}
                    await runner.arm("parent_top1", ranks, scope, runner.top1_calls, True)
                    allowed = {qid: list(runner.routes[qid]["allowed"]) for qid in runner.question_ids}
                    await runner.arm("bm25_flat", runner.flat_ranks(lexical, False), allowed,
                                     lambda qid, leaves, picks: 1 + runner.pages(leaves) + len(picks), False)
                    await runner.arm("rrf_flat", runner.flat_ranks(lexical, True), allowed,
                                     lambda qid, leaves, picks: 1 + len(leaves) + runner.pages(leaves) + len(picks),
                                     True)
                    await runner.fallback_global()
    except Exception as exc:
        c.ledger(args.run, "ext-arms", "fail", rep=args.rep, error=f"{type(exc).__name__}: {exc}"[:300])
        raise
    c.ledger(args.run, "ext-arms", "done", rep=args.rep, model_calls=len(runner.batch_log))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
