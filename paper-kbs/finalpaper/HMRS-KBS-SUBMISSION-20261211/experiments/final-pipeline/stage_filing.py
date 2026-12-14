#!/usr/bin/env python3
"""S1 — filing (RQ1): the recorded ingest.py protocol with blind repeat passes.

The live content pass decides where each document is stored. The title-only
control and the later passes of both lanes make no writes: they show how much
the assignment moves between independent model calls. Reference labels and
questions never enter a prompt (the recorded prompt builder is used as is).

Run with the kb-mcp Python environment:  stage_filing.py --run <name>
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

NEW_STATE = {"schema_version": 1, "status": "assigning", "root": None, "parents": {},
             "collections": {}, "documents": {}, "model_runs": {}, "catalog": {}}


def assign_repeat(ing, fixture, state, lane, base_lane, size):
    """One blind pass of ``base_lane`` over the whole fixture, checkpointed.

    Uses the recorded prompt builder, response parser, OMP invocation and model
    check. The lane name only keys the ledger, so a repeat never overwrites the
    live assignment.
    """
    docs = fixture["documents"]
    leaves = {item["id"] for item in fixture["collections"]}
    ledger = state["model_runs"].setdefault(lane, {"assignments": {}, "calls": []})
    calls = ledger["calls"]
    for index, start in enumerate(range(0, len(docs), size)):
        batch = docs[start:start + size]
        text = ing.model_prompt(fixture, batch, base_lane)
        ids = [doc["id"] for doc in batch]
        if index < len(calls):
            event = calls[index]
            c.require(event["prompt_sha256"] == ing.sha(text.encode()) and event["document_ids"] == ids,
                      f"{lane}: checkpoint prompt changed")
            ing.verify_model(event["message_end"])
            continue
        for attempt in range(3):
            event = {"captured_at": ing.stamp(), "lane": lane, "prompt_sha256": ing.sha(text.encode()),
                     "document_ids": ids, "message_end": ing.omp(text)}
            try:
                rows = ing.parse_rows(event["message_end"]["text"], batch, leaves, base_lane)
            except RuntimeError as exc:
                state.setdefault("rejected_model_responses", []).append({**event, "reason": str(exc)})
                ing.save(state)
                if attempt == 2:
                    raise
            else:
                break
        calls.append(event)
        ledger["assignments"].update(rows)
        ing.save(state)
        print(f"{lane}: {len(ledger['assignments'])}/{len(docs)} assigned by {ing.PROVIDER}/{ing.MODEL}",
              flush=True)
    c.require(len(ledger["assignments"]) == len(docs), f"{lane}: incomplete model output")
    return ledger["assignments"]


async def verify_vectors(ing, call, state):
    """The recorded receipt check, readable for a task that ended without a result.

    The recorded function reads ``result.vector_index`` of the auto-index task
    and falls back to an explicit index call when no chunk count is confirmed.
    On the current system a task cancelled by the registry reports
    ``status: error`` with ``result: null``, which the recorded line cannot
    read. This function takes the same steps with the same acceptance check
    (owning collection, at least one chunk), treats any task without a
    confirmed chunk count as not indexed, and records which of the two paths
    confirmed each document.
    """
    deadline = asyncio.get_running_loop().time() + 300
    pending = dict(state["documents"])
    paths = {}
    while pending:
        for did, doc in list(pending.items()):
            done = None
            if doc.get("auto_index_task_id"):
                try:
                    done = await call("kb_task_status", task_id=doc["auto_index_task_id"])
                except RuntimeError as exc:
                    if "unknown task_id" not in str(exc):
                        raise
                if done and done.get("status") in {"running", "pending", "queued"}:
                    continue
            result = done.get("result") if isinstance(done, dict) and isinstance(done.get("result"), dict) else {}
            vector = result.get("vector_index") or {}
            if vector.get("total_chunks"):
                paths[did] = "auto_index"
            else:
                explicit = await call("kb_index_document", kb_id=doc["kb_id"], doc_path=doc["path"])
                vector = explicit.get("vector_index") or {}
                paths[did] = "explicit_index"
            expected = "kb_" + doc["kb_id"].replace("-", "_")
            actual = str(vector.get("collection", "")).replace("-", "_")
            c.require(actual == expected and vector.get("total_chunks", 0) >= 1,
                      f"{did}: MCP did not confirm vector chunks in owning collection: {vector}")
            doc["vector_index"] = vector
            doc["receipt_path"] = paths[did]
            doc["auto_index_task_outcome"] = ({"status": done.get("status"), "error": done.get("error")}
                                              if isinstance(done, dict) else None)
            del pending[did]
            ing.save(state)
            print(f"{len(state['documents']) - len(pending)}/24 vector receipts confirmed: {did} via {paths[did]}",
                  flush=True)
        if pending:
            c.require(asyncio.get_running_loop().time() < deadline, f"indexing timed out: {sorted(pending)}")
            await asyncio.sleep(2)
    state["status"] = "ready"
    state["verified_at"] = ing.stamp()
    state["receipt_paths"] = {path: sum(1 for value in paths.values() if value == path)
                              for path in sorted(set(paths.values()))}
    ing.save(state)
    print(f"Ready: all 24 bodies and vector index receipts verified ({state['receipt_paths']})", flush=True)


def usage_totals(state):
    totals = {"calls": 0, "input": 0, "output": 0, "cost": 0.0}
    for run in state["model_runs"].values():
        for call in run["calls"]:
            usage = call["message_end"].get("usage") or {}
            totals["calls"] += 1
            totals["input"] += int(usage.get("input") or 0)
            totals["output"] += int(usage.get("output") or 0)
            totals["cost"] += float((usage.get("cost") or {}).get("total") or 0.0)
    totals["cost"] = round(totals["cost"], 4)
    return totals


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--passes", type=int, default=None)
    args = parser.parse_args()
    c.check_frozen(args.run)
    if c.done(args.run, "filing"):
        print("filing: already done")
        return 0
    record = c.manifest(args.run)
    passes = args.passes or int(record["filing_passes"])
    ing = c.load_canonical("ingest_canon", "retrieval/ingest.py")
    out = c.run_dir(args.run) / "filing"
    out.mkdir(parents=True, exist_ok=True)
    ing.FIXTURE = c.FIXTURE
    ing.OUTPUT = out / "ingestion.json"
    ing.PREFIX = record["prefix"]

    raw = c.FIXTURE.read_bytes()
    fixture = json.loads(raw)
    c.require(tuple(len(fixture[k]) for k in ("parents", "collections", "documents")) == (2, 6, 24),
              "unexpected fixture shape")
    state = c.load_json(ing.OUTPUT) if ing.OUTPUT.exists() else dict(NEW_STATE, fixture_sha256=c.sha(raw))
    if not ing.OUTPUT.exists():
        state.update(prefix=ing.PREFIX, transport=ing.SSE, engine="OMP",
                     requested_model=f"{ing.PROVIDER}/{ing.MODEL}", omp_flags=ing.FLAGS)
        ing.save(state)
    c.require((state["fixture_sha256"], state["prefix"], state["transport"]) ==
              (c.sha(raw), ing.PREFIX, ing.SSE), "checkpoint does not match fixture, prefix or transport")
    c.require(state["omp_flags"] == ing.FLAGS, "OMP flags differ from the recorded protocol")
    c.ledger(args.run, "filing", "start", passes=passes, scripts=c.script_hashes())
    interrupted = state.pop("pending_model_response", None)
    if interrupted:
        state.setdefault("rejected_model_responses", []).append(
            {**interrupted, "reason": state.get("last_error", {}).get("detail", "interrupted")})
        ing.save(state)
    try:
        live = ing.assign(fixture, state, "content")
        ing.assign(fixture, state, "title_only")
        for k in range(2, passes + 1):
            assign_repeat(ing, fixture, state, f"content_r{k}", "content", 6)
            assign_repeat(ing, fixture, state, f"title_only_r{k}", "title_only", len(fixture["documents"]))
        if state["status"] == "assigning":
            state["status"] = "assignments_ready"
        ing.save(state)
        ing.verify_vectors = lambda call, ledger: verify_vectors(ing, call, ledger)
        asyncio.run(ing.ingest(fixture, state, live))
    except Exception as exc:
        state["last_error"] = {"at": ing.stamp(), "detail": str(exc)}
        ing.save(state)
        c.ledger(args.run, "filing", "fail", error=f"{type(exc).__name__}: {exc}"[:300])
        raise
    lanes = {lane: {"correct": value["correct"], "total": value["total"]}
             for lane, value in state["assignment_comparison"].items()}
    c.ledger(args.run, "filing", "done", passes=passes, status=state["status"], lanes=lanes,
             documents_verified=len(state["documents"]), usage=usage_totals(state),
             receipt_paths=state.get("receipt_paths"),
             rejected_responses=len(state.get("rejected_model_responses", [])))
    print("filing done:", json.dumps(lanes), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
