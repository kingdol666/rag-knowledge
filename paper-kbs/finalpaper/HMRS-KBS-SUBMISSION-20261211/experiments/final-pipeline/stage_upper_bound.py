#!/usr/bin/env python3
"""Upper-bound control: the answer model sees every eligible document, no retrieval.

The recorded arms can lose a question at the scope stage or at the answer stage.
This arm removes retrieval altogether: each question is answered from all the
documents its access mask allows (all six shelves, or the requested shelves of a
restricted item), read with the recorded read budget and hash-checked. Whatever
it gets wrong is therefore the answer model's own error, and whatever it gets
right sets the ceiling that any scope policy is compared against.

It deliberately exceeds the 2,600-character evidence cap, so it is an upper
bound and not a budget-matched competitor. The answer instruction, the access
mask and the rubric are the recorded ones; one question is sent per call.

Run with the kb-mcp Python environment:  stage_upper_bound.py --run <name> --rep N
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import timedelta
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

base = c.load_canonical("run", "retrieval/run.py")
fb = c.load_canonical("run_fallback", "retrieval/run_fallback.py")
fb.check_instructions()  # while HERE still points at the recorded directory
ARM = "full_context"


async def collect() -> dict:
    fixture = json.loads(c.FIXTURE.read_bytes())
    cache: dict[str, dict] = {}
    with TemporaryDirectory(prefix="hmrs-omp-upper-") as scratch:
        async with base.sse_client("http://127.0.0.1:8000/sse", sse_read_timeout=900) as (read_, write):
            async with base.ClientSession(read_, write, read_timeout_seconds=timedelta(seconds=150)) as session:
                await session.initialize()
                runner = base.Experiment(session, scratch)
                home = {doc: info["collection"] for doc, info in runner.documents.items()}
                allowed_of = {}
                for q in fixture["questions"]:
                    leaves = [leaf for leaf in runner.collections
                              if leaf not in (q.get("denied_collections") or [])]
                    if q.get("requested_collections"):
                        leaves = [leaf for leaf in q["requested_collections"]
                                  if leaf not in (q.get("denied_collections") or [])]
                    allowed_of[q["id"]] = leaves
                for doc in sorted(runner.documents):
                    cache[doc] = await runner.read(doc)
                trials, cases = {}, {}
                for q in fixture["questions"]:
                    qid = q["id"]
                    leaves = allowed_of[qid]
                    evidence = [cache[doc] for doc in sorted(cache) if home[doc] in leaves]
                    # The answer prompt carries the same passage shape as the recorded arms.
                    passages = [{"doc": item["doc"], "text": item["text"]} for item in evidence]
                    trials[qid] = {
                        "arm": ARM, "question_id": qid, "question_class": q["question_class"],
                        "expected": q["expected"],
                        "allowed_scope": [doc for doc in sorted(home) if home[doc] in leaves],
                        "expected_status": "complete" if q["expected_status"] == "answered" else q["expected_status"],
                        "selected_collections": leaves,
                        "denied_collections": q.get("denied_collections", []),
                        "read_sources": evidence, "evidence": passages, "errors": [],
                        "metrics": {"logical_tool_calls": len(leaves) + len(evidence),
                                    "seen_source_bytes": sum(len(x["text"].encode("utf-8")) for x in evidence),
                                    "total_source_chars": sum(len(x["text"]) for x in evidence),
                                    "returned_evidence_chars": sum(len(x["text"]) for x in evidence)}}
                    cases[qid] = {"question": q["query"],
                                  "restricted": bool(q.get("denied_collections")), "passages": passages}
                answers = await runner.batches(fb.ANSWER_INSTRUCTION, cases, "answer_" + ARM, 1)
                for qid, trial in trials.items():
                    answer = answers.get(qid)
                    valid = (isinstance(answer, dict) and answer.get("status") in ("complete", "partial", "not_found")
                             and isinstance(answer.get("claims"), list) and all(
                                 isinstance(x, dict) and all(isinstance(x.get(k), str) and x[k]
                                                             for k in ("doc", "quote")) for x in answer["claims"]))
                    if not valid:
                        trial["errors"].append("OMP did not return a valid answer object")
                        answer = {"status": "error", "claims": []}
                    trial["status"] = answer["status"]
                    trial["answer"] = answer
                base.save(f"trials-{ARM}.json", {"model": base.MODEL,
                                                 "fixture_sha256": base.sha("fixture.json"),
                                                 "trials": list(trials.values())})
                path = base.HERE / "model_calls.json"
                previous = base.load("model_calls.json") if path.exists() else []
                base.save("model_calls.json", previous + runner.batch_log)
                return {"trials": len(trials), "model_calls": len(runner.batch_log),
                        "errors": sum(trial["status"] == "error" for trial in trials.values())}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--rep", type=int, required=True)
    args = parser.parse_args()
    c.check_frozen(args.run)
    if c.done(args.run, "upper-bound", rep=args.rep):
        print(f"upper-bound rep{args.rep}: already done")
        return 0
    record = c.manifest(args.run)
    c.require(1 <= args.rep <= int(record["replicates"]), "replicate outside the registered range")
    rep_dir = c.run_dir(args.run) / "retrieval" / f"rep{args.rep}"
    c.require((rep_dir / "trials-fallback.json").is_file(), "run stage_retrieval for this replicate first")
    base.HERE = rep_dir
    c.ledger(args.run, "upper-bound", "start", rep=args.rep, scripts=c.script_hashes())
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    try:
        summary = asyncio.run(collect())
    except Exception as exc:
        c.ledger(args.run, "upper-bound", "fail", rep=args.rep, error=f"{type(exc).__name__}: {exc}"[:300])
        raise
    c.ledger(args.run, "upper-bound", "done", rep=args.rep, **summary)
    print(f"{ARM}: {summary}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
