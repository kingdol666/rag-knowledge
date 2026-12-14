#!/usr/bin/env python3
"""Offline code-path self-test of the pipeline stages. No stack, no model, no cost.

Runs the real stage entry points (bm25, retrieval, ext-arms, verifier-order,
upper-bound, summarize) against a fake MCP session built from the frozen
fixture and a deterministic stand-in for the answer model, inside a temporary
run directory outside the repository. The recorded protocol modules are loaded
in place, exactly as in a real run; only the transport and the model call are
replaced. ``stage_common.run_dir`` is redirected first, so nothing can reach a
real run directory or ledger.

Run this before a paid run and after any change to a stage script:

    python -X utf8 -B selftest.py          # kb-mcp environment
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import inspect
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import stage_common as c  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="hmrs-selftest-run-")).resolve()
RUN = "st"
c.run_dir = lambda run: TMP / "runs" / run

BACKEND_PY = c.REPO / "backend/.venv/Scripts/python.exe"
FIXTURE = c.load_json(c.FIXTURE)
QUESTIONS = {q["id"]: q for q in FIXTURE["questions"]}
DOCS = {d["id"]: d for d in FIXTURE["documents"]}
PARENT_OF = {col["id"]: col["parent"] for col in FIXTURE["collections"]}
CARD = {x["id"]: (x["name"], x["description"]) for x in FIXTURE["parents"] + FIXTURE["collections"]}
RECORDED = c.load_json(c.CANON / "retrieval/ingestion.json")
PATH_OF = {key: value["path"] for key, value in RECORDED["documents"].items()}
LIVE_ID = {key: value["id"] for key, value in RECORDED["documents"].items()}
KEY_OF_LIVE = {value["id"]: key for key, value in RECORDED["documents"].items()}
KEY_OF_COLLECTION = {value: key for key, value in RECORDED["collections"].items()}
KEY_OF_PATH = {value: key for key, value in PATH_OF.items()}
LIFECYCLE_RUNS = sorted(path for path in (c.CANON / "management").glob("run-*")
                        if (path / "summary.csv").is_file())


def pseudo(text: str, span: int) -> int:
    return int(hashlib.sha256(text.encode()).hexdigest()[:8], 16) % span


def dense_score(query: str, doc: str) -> float:
    return round(0.35 + pseudo(f"{query}|{doc}", 600) / 1000.0, 6)


class Text:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class Reply:
    def __init__(self, payload: dict) -> None:
        self.isError = False
        self.content = [Text(json.dumps(payload, ensure_ascii=False))]


def fake_tool(name: str, arguments: dict) -> dict:
    """Answer the tools the recorded protocol calls, from the frozen fixture."""
    if name == "kb_list":
        parent = arguments.get("parent_id")
        source = RECORDED["parents"] if parent == RECORDED["root"] else RECORDED["collections"]
        rows = [{"kb_id": live, "name": CARD[key][0], "description": CARD[key][1]}
                for key, live in source.items()
                if parent == RECORDED["root"] or RECORDED["parents"][PARENT_OF[key]] == parent]
        return {"success": True, "catalog": rows}
    if name == "kb_get_documents":
        leaf = KEY_OF_COLLECTION[arguments["kb_id"]]
        page, size = arguments.get("page", 1), arguments.get("page_size", 12)
        docs = [d for d in FIXTURE["documents"] if d["collection"] == leaf]
        window = docs[(page - 1) * size: page * size]
        return {"success": True, "count": len(docs), "has_more": page * size < len(docs),
                "catalog": [{"doc_id": LIVE_ID[d["id"]], "doc_path": PATH_OF[d["id"]],
                             "name": d["title"] + ".md",
                             "description": RECORDED["documents"][d["id"]]["description"]}
                            for d in window]}
    if name == "kb_search_vector":
        leaf = KEY_OF_COLLECTION.get(arguments.get("kb_id"))
        docs = [d for d in FIXTURE["documents"] if leaf is None or d["collection"] == leaf]
        ranked = sorted(docs, key=lambda d: (-dense_score(arguments["query"], d["id"]), d["id"]))
        top = ranked[: int(arguments.get("top_k", 5))]
        return {"success": True, "retrieval": {"status": "completed", "degraded": False},
                "count": len(top),
                "results": [{"doc_path": PATH_OF[d["id"]], "doc_id": LIVE_ID[d["id"]],
                             "score": dense_score(arguments["query"], d["id"]),
                             "content": d["text"][:240], "chunk_index": 0,
                             "kb_id": arguments.get("kb_id", "")} for d in top]}
    if name == "kb_doc_read":
        key = KEY_OF_LIVE[arguments["doc_id"]]
        return {"success": True, "content": DOCS[key]["text"], "path": PATH_OF[key],
                "truncated": False, "has_more": False}
    if name == "kb_laya_judge":
        threshold = arguments.get("threshold", 0.5)
        scores, survivors = [], []
        for item in json.loads(arguments["documents"]):
            key = KEY_OF_PATH[item["doc_path"].replace("\\", "/")]
            value = round(0.3 + pseudo(arguments["query"] + key, 60) / 100.0, 4)
            end = len(item["content"])
            scores.append({"candidate_id": "/" + item["doc_path"] + "/part-0/segment-0000",
                           "score": value, "kept": value >= threshold, "doc_path": item["doc_path"],
                           "doc_id": None, "part_index": 0, "section_path": "",
                           "start_char": 0, "end_char": end, "start_line": 1, "end_line": 5})
            if value >= threshold:
                survivors.append({"doc_path": item["doc_path"], "text": item["content"],
                                  "score": value, "kept": True})
        return {"success": True,
                "jev": {"real_engine": True, "status": "ok", "candidate_count": len(scores),
                        "scored_count": len(scores), "scores": scores, "survivors": survivors},
                "result_list": survivors}
    raise RuntimeError(f"the fake backend does not implement {name}")


class FakeSession:
    calls = 0

    async def initialize(self) -> None:
        return None

    async def call_tool(self, name, arguments):
        FakeSession.calls += 1
        return Reply(fake_tool(name, arguments))


class SessionContext:
    def __init__(self) -> None:
        self.session = FakeSession()

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc) -> bool:
        return False


def fake_sse(url, **kwargs):
    class Pair:
        async def __aenter__(self):
            return (None, None)

        async def __aexit__(self, *exc) -> bool:
            return False
    return Pair()


async def fake_model(self, instruction, cases, label):
    """Deterministic stand-in for OMP with the call shape of the recorded method."""
    out = {}
    for qid, case in cases.items():
        question = QUESTIONS[qid]
        if label == "parent":
            parents = {PARENT_OF[DOCS[g["doc"]]["collection"]] for g in question["expected"]}
            out[qid] = sorted(parents or {"p17"})
        elif label.startswith(("leaf", "facet", "shelf_")):
            out[qid] = [card["id"] for card in (case.get("options") or case.get("documents") or [])[:3]]
        else:
            texts: dict[str, list[str]] = {}
            for passage in case["passages"]:
                texts.setdefault(passage["doc"], []).append(passage["text"])
            expected = question["expected"]
            supported = [g for g in expected
                         if any(g["quote"] in text for text in texts.get(g["doc"], []))]
            status = "complete" if question["expected_status"] == "answered" else question["expected_status"]
            if expected and len(supported) == len(expected):
                out[qid] = {"status": status, "claims": supported}
            elif supported and case.get("restricted"):
                out[qid] = {"status": "partial", "claims": supported}
            else:
                out[qid] = {"status": "not_found", "claims": []}
    self.batch_log.append({"stage": label, "ids": list(cases), "attempt": 1, "seconds": 0.2,
                           "provider": "ustc", "model": "qwen-flash", "stop_reason": "stop",
                           "success": True, "prompt_chars": 500, "error_type": None,
                           "usage": {"input": 400, "output": 20, "cost": {"total": 0.0002}}})
    return out


def run(main, *argv) -> int:
    sys.argv = [Path(main.__code__.co_filename).name, "--run", RUN, *argv]
    code = asyncio.run(main()) if inspect.iscoroutinefunction(main) else main()
    print(f"  -> {Path(main.__code__.co_filename).name} {list(argv)} exit {code}", flush=True)
    return code


def prepare() -> Path:
    folder = c.run_dir(RUN)
    (folder / "logs").mkdir(parents=True)
    record = {"run": RUN, "replicates": 2, "filing_passes": 3,
              "fixture_sha256": c.FIXTURE_SHA,
              "protocol_sha256": {rel: c.sha((c.CANON / rel).read_bytes()) for rel in c.PROTOCOL}}
    c.write_json(folder / "run.json", record)
    c.ledger(RUN, "init", "done", reps=2, passes=3)
    (folder / "filing").mkdir()
    shutil.copy(c.CANON / "retrieval/ingestion.json", folder / "filing/ingestion.json")
    return folder


def check_receipt_adapter() -> None:
    """The filing receipt check: an auto-index task that ended without a result
    (cancelled by the registry) must fall back to an explicit index call."""
    import stage_filing

    state = {"documents": {
        "auto": {"kb_id": "11111111-1111-1111-1111-111111111111", "path": "p/auto.md", "auto_index_task_id": "t1"},
        "cancelled": {"kb_id": "22222222-2222-2222-2222-222222222222", "path": "p/cancelled.md",
                      "auto_index_task_id": "t2"},
        "explicit": {"kb_id": "33333333-3333-3333-3333-333333333333", "path": "p/explicit.md"}}}
    polls = {"t1": [{"status": "running"}, {"status": "done", "result": {"vector_index": {
        "collection": "kb_11111111_1111_1111_1111_111111111111", "total_chunks": 2}}}],
        "t2": [{"status": "error", "error": "cancelled: too many concurrent tasks", "result": None}]}

    async def call(tool, **arguments):
        if tool == "kb_task_status":
            return polls[arguments["task_id"]].pop(0)
        if tool == "kb_index_document":
            return {"vector_index": {"collection": "kb_" + arguments["kb_id"].replace("-", "_"),
                                     "total_chunks": 1}}
        raise RuntimeError(tool)

    class Ing:
        save = staticmethod(lambda payload: None)
        stamp = staticmethod(lambda: "2026-12-13T00:00:00+00:00")

    asyncio.run(stage_filing.verify_vectors(Ing, call, state))
    assert state["status"] == "ready", state
    assert [state["documents"][k]["receipt_path"] for k in ("auto", "cancelled", "explicit")] == [
        "auto_index", "explicit_index", "explicit_index"], state
    assert state["documents"]["cancelled"]["auto_index_task_outcome"]["status"] == "error"
    assert state["receipt_paths"] == {"auto_index": 1, "explicit_index": 2}


def main() -> int:
    keep = "--keep" in sys.argv
    folder = prepare()
    try:
        print("1. bm25 lane (backend environment, real service file)", flush=True)
        subprocess.run([str(BACKEND_PY), "-X", "utf8", "-B", str(c.HERE / "bm25_lane.py"),
                        "--run", RUN, "--runs-root", str(TMP)], check=True)

        print("2. recorded transport replaced by the fake session", flush=True)
        base = c.load_canonical("run", "retrieval/run.py")
        fallback = c.load_canonical("run_fallback", "retrieval/run_fallback.py")
        base.Experiment.model = fake_model
        for module in (base, fallback):
            module.sse_client = fake_sse
            module.ClientSession = lambda read, write, **kwargs: SessionContext()

        import summarize
        import stage_ext_arms
        import stage_retrieval
        import stage_upper_bound
        import stage_verifier_order
        stage_ext_arms.check_routing_text()

        print("3. receipt adapter of the filing stage", flush=True)
        check_receipt_adapter()

        for rep in (1, 2):
            print(f"4. retrieval stages, replicate {rep}", flush=True)
            assert run(stage_retrieval.main, "--rep", str(rep)) == 0
        for rep in (1, 2):
            assert run(stage_ext_arms.main, "--rep", str(rep)) == 0
            assert run(stage_verifier_order.main, "--rep", str(rep)) == 0
            assert run(stage_upper_bound.main, "--rep", str(rep)) == 0

        print("5. re-running a finished stage is a no-op", flush=True)
        assert run(stage_ext_arms.main, "--rep", "1") == 0

        print("6. summary and report", flush=True)
        if LIFECYCLE_RUNS:
            shutil.copytree(LIFECYCLE_RUNS[-1], folder / "lifecycle" / LIFECYCLE_RUNS[-1].name)
        assert run(summarize.main) == 0

        summary = c.load_json(folder / "report/summary.json")
        for label, data in summary["replicates"].items():
            arms = [row["arm"] for row in data["arm_table"]]
            assert arms == list(summarize.ORDER), (label, arms)
            errors = {row["arm"]: row["error_rows"] for row in data["arm_table"] if row["error_rows"]}
            assert not errors, (label, errors)
            assert data["verifier_order"]["questions"] == 18
            assert data["verification_cost"]["global"] is not None
            assert len(data["expectations"]) == 5
            assert data["gate_threshold_sweep"]["rows"][0]["named_gold_total"] > 0
            calls = {row["arm"]: row["mean_logical_tool_calls_modeled_operations"] for row in data["arm_table"]}
            # A policy that commits to one parent lists one parent, never more than the recorded two.
            assert calls["parent_top1"] <= calls["hierarchical"], calls
            print("   ", label, "modeled tool calls:", {arm: round(value, 2) for arm, value in calls.items()})
        text = (folder / "report/REPORT.md").read_text(encoding="utf-8")
        for arm in summarize.ORDER:
            assert arm in text, arm
        rows = list(csv.DictReader((folder / "report/arm_table.csv").open(encoding="utf-8", newline="")))
        assert len(rows) == 2 * len(summarize.ORDER), len(rows)
        assert summary["pipeline_scripts"]["identical_across_stages"] is True, summary["pipeline_scripts"]
        assert summary["pipeline_scripts"]["stages"], "no stage recorded its script hashes"
        print(f"SELFTEST OK  fake tool calls={FakeSession.calls}")
        return 0
    finally:
        if keep:
            print(f"artifacts kept: {folder}")
        else:
            shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
