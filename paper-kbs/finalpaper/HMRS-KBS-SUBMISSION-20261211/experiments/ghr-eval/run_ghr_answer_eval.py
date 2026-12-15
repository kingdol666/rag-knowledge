#!/usr/bin/env python3
"""Answer-level comparison: optimized GHR vs traditional vector on the frozen 13-question long-doc set.

Reuses the S6 frozen inputs (dimension/docs/graphql-spec-section3.md and
dimension/questions.json) and the S6 ingest path (real web API A2.5 plan).
Each cell is one OMP `ustc/qwen-flash` session restricted to its arm's tools:

  ghr     kb_hier_search + kb_doc_read
  vector  kb_search_vector + kb_doc_read

Scored by the same external judge prompt/model as S6 (correct 0/1, quality 0-5),
with the L1 deterministic signals recorded. Artifacts are written under
ghr-eval/answer/. The temporary KB is deleted at the end.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXP = HERE.parent
FP = EXP / "final-pipeline"
REPO = next(p for p in EXP.parents if (p / "scripts/mcp_call.py").is_file())
sys.path.insert(0, str(FP))
sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402
import stage_dimension as sd  # noqa: E402

ARMS = ("ghr", "vector")
PROVIDER = "ustc"
OUT = HERE / "answer"


def _web_token() -> str:
    try:
        for line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("MCP_AUTH_TOKEN=") and line.split("=", 1)[1].strip():
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    loop = REPO / "storage" / "loop-auth.json"
    if loop.exists():
        try:
            tok = json.loads(loop.read_text(encoding="utf-8")).get("token")
            if tok:
                return tok
        except Exception:
            pass
    return ""


def _mcp_tool(tool: str, arguments: dict, timeout: float = 180.0) -> dict:
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(REPO / "scripts/mcp_call.py"), tool,
         json.dumps(arguments, ensure_ascii=False), "--raw"],
        cwd=str(REPO), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
    out = proc.stdout or ""
    i, j = out.find("{"), out.rfind("}")
    if i < 0 or j <= i:
        raise RuntimeError(f"{tool}: no JSON: {out[:200]!r}")
    return json.loads(out[i:j + 1])


def _overlay(arm: str, out: Path) -> Path:
    allowed = {
        "ghr": {"kb_hier_search", "kb_doc_read"},
        "vector": {"kb_search_vector", "kb_doc_read"},
    }[arm]
    approval = dict(sd.BUILTIN_DENY)
    # Deny every kb-mcp tool outside the arm allowlist (the server tool list at
    # this revision; the OMP overlay must be exhaustive — see PIPELINE.md §16.1).
    all_tools = (
        "kb_list", "kb_create", "kb_update", "kb_delete", "kb_search",
        "kb_get_documents", "kb_doc_read", "kb_doc_create", "kb_doc_update_meta",
        "kb_doc_update_content", "kb_doc_delete", "kb_doc_batch_delete", "kb_doc_move",
        "fs_get_tree", "fs_get_children", "fs_upload_file", "parse_doc",
        "parse_doc_batch", "parse_task_status", "kb_task_status",
        "kb_doc_save_parsed", "kb_tags_list", "kb_doc_update_tags", "kb_tags_cleanup",
        "kb_doc_get_by_tag", "kb_find_duplicates", "experience_create", "experience_read",
        "experience_list", "experience_update", "experience_delete", "experience_apply",
        "experience_review", "experience_summary", "experience_search_global",
        "experience_search_smart", "experience_rerank", "experience_extract",
        "experience_drafts_list", "experience_draft_read", "experience_draft_approve",
        "experience_draft_reject", "experience_check_stale", "experience_sync_kb",
        "experience_dashboard", "experience_apply_decay", "experience_meditation_status",
        "experience_meditation_run", "experience_meditation_task_status",
        "experience_meditation_config_get", "experience_meditation_config_update",
        "experience_meditation_history", "backend_status", "kb_project_status",
        "kb_project_start", "kb_project_update", "kb_search_vector",
        "kb_search_two_stage", "kb_admin_set_state", "kb_hybrid_search",
        "kb_hier_search", "kb_reindex", "kb_index_document", "kb_batch_index",
        "kb_search_stats", "kb_cleanup_orphan_collections", "kb_graph_search",
        "kb_graph_stats", "kb_graph_document", "kb_graph_document_related",
        "kb_graph_kb_overview", "kb_graph_build", "kb_graph_cross_kb_documents",
        "kb_graph_document_paths", "kb_graph_central_documents",
        "kb_graph_delete_document", "kb_graph_delete_kb", "soul_ask", "soul_hmrs_ask",
        "soul_qdcvr_ask", "soul_status", "soul_list", "soul_router", "soul_init",
        "soul_config_update", "soul_delete", "soul_learn", "soul_eval", "soul_checkpoint",
        "soul_review_drafts", "soul_calibrate", "soul_learn_all", "soul_reflect",
        "soul_train_rl", "soul_evaluate", "soul_gen_cognition_drafts", "soul_rollback",
        "soul_export",
    )
    for tool in all_tools:
        if tool not in allowed:
            approval[f"mcp__kb_mcp_{tool}"] = "deny"
    approval.update({"ask": "deny", "debug": "deny", "checkpoint": "deny",
                     "github": "deny", "gitlab": "deny"})
    path = out / f"overlay-{arm}.yml"
    lines = ["tools:", "  commands: false", "  approval:"]
    lines += [f"    {k}: {v}" for k, v in approval.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _prompt(arm: str, question: str, kb_id: str, kb_name: str) -> str:
    if arm == "ghr":
        affordance = (
            "Use kb_hier_search with kb_scope=the knowledge base id below, candidate_cap=12, "
            "top_k=12 first. It resolves the KB hierarchy, applies catalogue routing, "
            "retrieves chunk-level evidence from two-stage + vector + catalogue-route lanes, "
            "escalates to parent/global when weak, and returns full chunk text with doc_path / "
            "doc_name / chunk_index / sources. Then optionally kb_doc_read a chunk to verify a "
            "quote."
        )
    else:
        affordance = (
            "Use kb_search_vector with kb_id set to the knowledge base id below, top_k=10, "
            "score_threshold=0.35, slim=true. Read the best matching documents with kb_doc_read "
            "(kb_id + doc_path, max_chars up to 4000; use offset to read deeper) to verify quotes."
        )
    return (
        "You are a retrieval-and-answer system in a controlled experiment.\n"
        "Answer the QUESTION using ONLY evidence you retrieve in THIS session from the knowledge "
        "base below. Retrieve first; never answer from prior knowledge.\n\n"
        f"KNOWLEDGE BASE: name={kb_name} id={kb_id}\n"
        f"YOUR RETRIEVAL AFFORDANCE: {affordance}\n\n"
        "OUTPUT CONTRACT:\n"
        "- Answer in ENGLISH, at most 8 sentences or one short paragraph.\n"
        "- Quote exact wording from the document and name the document path (+ chunk_index if available) you used.\n"
        "- If the retrieved evidence does not answer the question, say explicitly that the "
        "knowledge base does not contain the answer and stop — do NOT fall back on prior "
        "knowledge.\n"
        "- The target knowledge base id is given above; never answer with catalogue counts or metadata.\n\n"
        f"QUESTION: {question}\n"
    )


def _run_omp(arm: str, question: str, kb_id: str, kb_name: str, out: Path,
             timeout_s: int = 420) -> dict:
    import subprocess as sp
    overlay = _overlay(arm, out)
    prompt = _prompt(arm, question, kb_id, kb_name)
    flags = [
        "--model", c.MODEL, "--thinking", "off", "--no-skills", "--no-rules",
        "--no-context-files", "--no-extensions", "--only-mcp=kb-mcp", "--no-session",
        "--mode=json", "--auto-approve", "--cwd", str(sd.MCP_PROJECT),
        "--config", str(overlay), f"--max-time={int(timeout_s) - 20}s", "-p",
    ]
    started = time.perf_counter()
    try:
        proc = sp.run([sd.OMP_EXE, *flags, prompt], cwd=str(sd.MCP_PROJECT),
                      capture_output=True, encoding="utf-8", errors="replace",
                      timeout=timeout_s, stdin=sp.DEVNULL)
        stdout, code, error = proc.stdout, proc.returncode, None
        if code:
            error = (proc.stderr or "")[:600]
    except sp.TimeoutExpired as exc:
        stdout = ((exc.stdout or b"").decode("utf-8", "replace")
                  if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
        code, error = None, "timeout"
    seconds = round(time.perf_counter() - started, 1)
    events = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    tool_calls, texts, tool_results = [], [], []
    model_seen = {"provider": None, "model": None}
    usage = {}
    for ev in events:
        if ev.get("type") != "message_end":
            continue
        msg = ev.get("message") or {}
        role = msg.get("role")
        if role == "assistant":
            model_seen["provider"] = msg.get("provider") or model_seen["provider"]
            model_seen["model"] = msg.get("model") or model_seen["model"]
            if isinstance(msg.get("usage"), dict):
                usage = msg["usage"]
            for block in msg.get("content") or []:
                if block.get("type") in ("toolCall", "tool_use"):
                    tool_calls.append({"name": block.get("name"),
                                       "arguments": sd._short_args(block.get("arguments")
                                                                  or block.get("input"))})
                elif block.get("type") == "text" and (block.get("text") or "").strip():
                    texts.append(block["text"])
        elif role == "toolResult":
            raw = msg.get("content")
            if isinstance(raw, list):
                raw = "".join(str(x.get("text", "")) if isinstance(x, dict) else str(x)
                              for x in raw)
            tool_results.append(str(raw or "")[:6000])
    return {"arm": arm, "question": question, "seconds": seconds, "exit_code": code,
            "error": error, "provider": model_seen["provider"],
            "model": model_seen["model"], "usage": usage, "tool_calls": tool_calls,
            "tool_call_count": len(tool_calls),
            "answer": texts[-1] if texts else "", "texts_full": texts,
            "tool_results_count": len(tool_results),
            "tool_results_sample": tool_results[:3]}


def summarize(questions_doc: dict, results: dict, judge: dict, ingest: dict) -> dict:
    questions = questions_doc["questions"]
    per_arm = {}
    for arm in ARMS:
        rows = []
        for q in questions:
            qid = q["id"]
            cell = (judge["scores"].get(qid) or {}).get(arm)
            if cell is None:
                continue
            r = (results.get(qid) or {}).get(arm) or {}
            l1 = cell["l1"]
            v = (judge["verdicts"].get(qid) or {}).get(arm) or {}
            rows.append({"qid": qid, "dimension": q["dimension"],
                         "correct": v.get("correct"), "quality": v.get("quality"),
                         "keyword_rate": l1.get("keyword_rate"),
                         "abstained": l1.get("abstained"), "empty": l1.get("empty"),
                         "tool_calls": cell.get("tool_calls"),
                         "seconds": r.get("seconds")})
        in_doc = [x for x in rows if x["dimension"] != "off_topic_abstention"]
        off = [x for x in rows if x["dimension"] == "off_topic_abstention"]
        per_arm[arm] = {
            "n": len(rows),
            "correct": sum(1 for x in rows if x["correct"] == 1),
            "correct_in_doc": sum(1 for x in in_doc if x["correct"] == 1),
            "abstention_correct": sum(1 for x in off if x["correct"] == 1),
            "mean_quality": round(sum(x["quality"] or 0 for x in rows) / len(rows), 2),
            "mean_quality_in_doc": round(sum(x["quality"] or 0 for x in in_doc) / len(in_doc), 2),
            "mean_seconds": round(sum((x["seconds"] or 0) for x in rows) / len(rows), 1),
            "mean_tool_calls": round(sum(len(x["tool_calls"] or []) for x in rows) / len(rows), 2),
            "none_verdicts": sum(1 for x in rows if x["correct"] is None),
            "rows": rows,
        }
    by_dim = {}
    for dim in sorted({q["dimension"] for q in questions}):
        by_dim[dim] = {}
        for arm in ARMS:
            ds = [x for x in per_arm[arm]["rows"] if x["dimension"] == dim]
            if ds:
                by_dim[dim][arm] = {
                    "correct": sum(1 for x in ds if x["correct"] == 1), "n": len(ds),
                    "quality": round(sum(x["quality"] or 0 for x in ds) / len(ds), 2)}
    left = [((judge["verdicts"].get(q["id"]) or {}).get("ghr") or {}).get("correct") for q in questions]
    right = [((judge["verdicts"].get(q["id"]) or {}).get("vector") or {}).get("correct") for q in questions]
    pairs = [(a, b) for a, b in zip(left, right) if a is not None and b is not None]
    paired = c.mcnemar_exact([a == 1 for a, _ in pairs], [b == 1 for _, b in pairs]) if pairs else None
    summary = {
        "utc": c.now(), "model": c.MODEL, "policy": "ghr-v2",
        "document": {k: ingest.get(k) for k in
                     ("source_chars", "kb_id", "kb_name", "split", "part_count",
                      "strategy", "planner")},
        "questions": len(questions), "arms": list(ARMS),
        "per_arm": {a: {k: v for k, v in per_arm[a].items() if k != "rows"} for a in ARMS},
        "by_dimension": by_dim, "paired_ghr_vs_vector": paired,
    }
    (OUT / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                       encoding="utf-8")
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-tag", default="hmrs-ghr-eval-answer-20261216")
    ap.add_argument("--qids", default="")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    sd.MCP_PROJECT = c.REPO / ".run" / "omp-kb-project"
    c.require(sd.MCP_PROJECT.is_dir(), f"OMP project dir missing: {sd.MCP_PROJECT}")
    questions_doc = sd.dim_questions()
    questions = questions_doc["questions"]
    if args.qids:
        want = {x.strip() for x in args.qids.split(",")}
        questions = [q for q in questions if q["id"] in want]
    sd._web_token = _web_token
    ingest = sd.ingest_document("ghr-eval", {"prefix": args.run_tag}, OUT)
    results_path = OUT / "results.json"
    results = c.load_json(results_path) if results_path.exists() else {}
    for q in questions:
        qid = q["id"]
        results.setdefault(qid, {})
        for arm in ARMS:
            prior = results[qid].get(arm)
            if prior and sd._valid_answer(prior.get("answer")):
                print(f"{qid}/{arm}: cached", flush=True)
                continue
            attempts, row = [], None
            for attempt in range(1, 4):
                cand = _run_omp(arm, q["question"], ingest["kb_id"], ingest["kb_name"] or "", OUT)
                c.require(cand.get("provider") == PROVIDER and cand.get("model") == "qwen-flash",
                          f"{qid}/{arm}: unexpected model {cand.get('provider')}/{cand.get('model')}")
                ok = sd._valid_answer(cand.get("answer"))
                attempts.append({"attempt": attempt, "ok": ok,
                                 "tool_call_count": cand.get("tool_call_count"),
                                 "seconds": cand.get("seconds")})
                if ok:
                    row = cand
                    break
                print(f"{qid}/{arm}: malformed answer, retry {attempt}", flush=True)
            if row is None:
                row = cand
                row["answer_malformed_after_retries"] = True
            row["attempts"] = attempts
            results[qid][arm] = row
            results_path.write_text(json.dumps(results, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
            print(f"{qid}/{arm}: {row['seconds']}s tools={row['tool_call_count']} "
                  f"answer={len(row.get('answer') or '')} chars", flush=True)
    sd.ARMS = ARMS
    judge = sd.judge_answers(questions, results, OUT)
    summary = summarize(questions_doc, results, judge, ingest)
    (OUT / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    (OUT / "judge.json").write_text(json.dumps(judge, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    print(json.dumps(summary["per_arm"], ensure_ascii=False, indent=1), flush=True)
    print("paired:", summary["paired_ghr_vs_vector"], flush=True)
    # Remove the temporary dimension KB created for this evaluation.
    try:
        rows = _mcp_tool("kb_list", {"lightweight": True}).get("catalog") or []
        for row in rows:
            if row.get("name") == ingest.get("kb_name"):
                _mcp_tool("kb_delete", {"kb_id": row.get("kb_id")}, timeout=180)
                print("deleted temporary KB", row.get("kb_id"), flush=True)
    except Exception as exc:
        print("cleanup warning:", exc, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
