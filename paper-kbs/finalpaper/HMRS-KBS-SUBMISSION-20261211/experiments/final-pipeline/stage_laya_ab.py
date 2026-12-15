#!/usr/bin/env python3
"""S9 — Laya gate A/B: same document, questions and harness with and without Laya.

Frozen inputs are the S6 dimension inputs: ../dimension/docs/graphql-spec-section3.md
and ../dimension/questions.json (13 questions over six dimensions). Each cell is
one OMP `ustc/qwen-flash` in-band tool session with a per-arm config overlay that
denies every built-in tool and every kb-mcp tool outside that arm's allowlist.

Arms (two exact on/off pairs plus one no-Laya coarse-to-fine anchor):

  hybrid_laya       kb_hybrid_search (default enable_judge=true: Laya gate and
                    doc-level cut) + kb_doc_read
  hybrid_nolaya     kb_hybrid_search with enable_judge=false (same vector and
                    catalog lanes, Laya gate removed; the agent reads the merged
                    candidate documents itself) + kb_doc_read
  librarian_laya    kb_list -> kb_get_documents -> kb_laya_judge (threshold 0.5)
                    -> kb_doc_read
  librarian_nolaya  kb_list -> kb_get_documents -> kb_doc_read (document
                    descriptions select candidates; no judge)
  two_stage         kb_search_two_stage (BM25+graph coarse docs -> vector fine
                    chunks, no Laya) + kb_doc_read — the S6 no-Laya anchor

Inside each pair only the Laya admission gate differs. The question, document,
ingest protocol, output contract, answer model, external judge and malformed-
answer retry budget are identical across arms.

Run with the kb-mcp Python environment:
    stage_laya_ab.py --run <name> [--arms a,b] [--qids D01,D02]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402
import stage_dimension as sd  # noqa: E402

ARMS = ("hybrid_laya", "hybrid_nolaya", "librarian_laya", "librarian_nolaya", "two_stage")
PAIRS = (
    ("hybrid_laya", "hybrid_nolaya"),
    ("librarian_laya", "librarian_nolaya"),
    ("hybrid_nolaya", "two_stage"),
    ("librarian_nolaya", "two_stage"),
)
# Every kb-mcp tool the server exposes (from `scripts/mcp_call.py --tools`).
# The overlay must deny ALL tools outside the arm's allowlist: OMP leaves
# unlisted MCP tools callable under --auto-approve (measured 2026-12-15: an
# unlisted kb_project_status call succeeded while the 8 listed kb tools were
# denied). Keep this list exhaustive for the server build used by the run.
ALL_KB_TOOLS = (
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
    "kb_search_two_stage", "kb_admin_set_state", "kb_hybrid_search", "kb_reindex",
    "kb_index_document", "kb_batch_index", "kb_search_stats",
    "kb_cleanup_orphan_collections", "kb_graph_search", "kb_graph_stats",
    "kb_graph_document", "kb_graph_document_related", "kb_graph_kb_overview",
    "kb_graph_build", "kb_graph_cross_kb_documents", "kb_graph_document_paths",
    "kb_graph_central_documents", "kb_graph_delete_document", "kb_graph_delete_kb",
    "kb_laya_judge", "soul_ask", "soul_hmrs_ask", "soul_qdcvr_ask", "soul_status",
    "soul_list", "soul_router", "soul_init", "soul_config_update", "soul_delete",
    "soul_learn", "soul_eval", "soul_checkpoint", "soul_review_drafts",
    "soul_calibrate", "soul_learn_all", "soul_reflect", "soul_train_rl",
    "soul_evaluate", "soul_gen_cognition_drafts", "soul_rollback", "soul_export",
)
BUILTIN_DENY = dict(sd.BUILTIN_DENY, ask="deny", debug="deny", checkpoint="deny",
                    github="deny", gitlab="deny")
PROVIDER = sd.PROVIDER


def _overlay(arm: str, out: Path) -> Path:
    """Allow ONLY the arm's kb-mcp tools: every other tool is denied."""
    allowed = {
        "hybrid_laya": {"kb_hybrid_search", "kb_doc_read"},
        "hybrid_nolaya": {"kb_hybrid_search", "kb_doc_read"},
        "librarian_laya": {"kb_list", "kb_get_documents", "kb_laya_judge", "kb_doc_read"},
        "librarian_nolaya": {"kb_list", "kb_get_documents", "kb_doc_read"},
        "two_stage": {"kb_search_two_stage", "kb_doc_read"},
    }[arm]
    approval = dict(BUILTIN_DENY)
    for tool in ALL_KB_TOOLS:
        if tool not in allowed:
            approval[f"mcp__kb_mcp_{tool}"] = "deny"
    path = out / f"overlay-{arm}.yml"
    lines = ["tools:", "  commands: false", "  approval:"]
    lines += [f"    {k}: {v}" for k, v in approval.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _prompt(arm: str, question: str, kb_id: str, kb_name: str) -> str:
    """One neutral task template with a per-arm affordance (same across arms)."""
    affordance = {
        "hybrid_laya": (
            "Use kb_hybrid_search (kb_scope=the knowledge base id below) first: it runs the "
            "vector lane and the catalog lane, merges, applies the Laya evidence judge and returns "
            "cut.kept plus reads. Then read kept documents with kb_doc_read (kb_id + doc_path, "
            "max_chars up to 4000; use offset to read deeper) to verify a quote."
        ),
        "hybrid_nolaya": (
            "Use kb_hybrid_search with kb_scope=the knowledge base id below and enable_judge=false "
            "first: it runs the same vector lane and catalog lane and returns the merged candidate "
            "documents in merge.judged_candidates, ordered best first, WITHOUT the Laya judge. "
            "Then read the best candidates with kb_doc_read (kb_id + doc_path, max_chars up to "
            "4000; use offset to read deeper) and verify the evidence yourself."
        ),
        "librarian_laya": (
            "Tiered flow: call kb_list to find the knowledge base, kb_get_documents(lightweight=true) "
            "to see document descriptions, kb_laya_judge with document references "
            "([{kb_id, doc_path}, ...], criterion='evidence', threshold=0.5) to select survivors, "
            "then kb_doc_read the survivors (kb_id + doc_path, max_chars up to 4000)."
        ),
        "librarian_nolaya": (
            "Tiered flow without a judge: call kb_list to find the knowledge base, "
            "kb_get_documents(lightweight=true) to see document descriptions, choose the candidate "
            "documents whose descriptions relate to the question, then kb_doc_read those documents "
            "(kb_id + doc_path, max_chars up to 4000; use offset to read deeper sections). "
            "Answer only from text you actually read."
        ),
        "two_stage": (
            "Use kb_search_two_stage with kb_id set to the knowledge base id below "
            "(stage1_top_k=20, stage2_top_k=5). Read the best matching documents with kb_doc_read "
            "(kb_id + doc_path, max_chars up to 4000; use offset to read deeper) to verify quotes."
        ),
    }[arm]
    return (
        "You are a retrieval-and-answer system in a controlled experiment.\n"
        "Answer the QUESTION using ONLY evidence you retrieve in THIS session from the knowledge "
        "base below. Retrieve first; never answer from prior knowledge.\n\n"
        f"KNOWLEDGE BASE: name={kb_name} id={kb_id}\n"
        f"YOUR RETRIEVAL AFFORDANCE: {affordance}\n\n"
        "OUTPUT CONTRACT:\n"
        "- Answer in ENGLISH, at most 8 sentences or one short paragraph.\n"
        "- Quote exact wording from the document and name the document path you used.\n"
        "- If the retrieved evidence does not answer the question, say explicitly that the "
        "knowledge base does not contain the answer and stop — do NOT fall back on prior "
        "knowledge.\n"
        "- The target knowledge base id is given above. If your arm allows kb_list, use it only "
        "to locate this knowledge base; never answer the question with catalogue counts or "
        "metadata.\n\n"
        f"QUESTION: {question}\n"
    )


def run_omp(arm: str, question: str, kb_id: str, kb_name: str, out: Path,
            timeout_s: int = 420) -> dict:
    """One arm/question OMP agent session (in-band MCP tool loop). Returns a raw trace."""
    import subprocess

    overlay = _overlay(arm, out)
    prompt = _prompt(arm, question, kb_id, kb_name)
    flags = [
        "--model", c.MODEL, "--thinking", "off", "--no-skills", "--no-rules",
        "--no-context-files", "--no-extensions", "--only-mcp=kb-mcp",
        "--no-session", "--mode=json",
        "--auto-approve", "--cwd", str(sd.MCP_PROJECT), "--config", str(overlay),
        f"--max-time={int(timeout_s) - 20}s", "-p",
    ]
    started = time.perf_counter()
    try:
        proc = subprocess.run([sd.OMP_EXE, *flags, prompt], cwd=str(sd.MCP_PROJECT),
                              capture_output=True, encoding="utf-8", errors="replace",
                              timeout=timeout_s, stdin=subprocess.DEVNULL)
        stdout, code, error = proc.stdout, proc.returncode, None
        if code:
            error = (proc.stderr or "")[:600]
    except subprocess.TimeoutExpired as exc:
        stdout = ((exc.stdout or b"").decode("utf-8", "replace")
                  if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
        code, error = None, "timeout"
    seconds = round(time.perf_counter() - started, 1)
    events = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    tool_calls, texts, tool_results = [], [], []
    model_seen = {"provider": None, "model": None}
    usage = {}
    for ev in events:
        t = ev.get("type")
        if t == "message_end":
            msg = ev.get("message") or {}
            role = msg.get("role")
            if role == "assistant":
                if msg.get("provider"):
                    model_seen["provider"] = msg.get("provider")
                if msg.get("model"):
                    model_seen["model"] = msg.get("model")
                if isinstance(msg.get("usage"), dict):
                    usage = msg["usage"]
                content = msg.get("content") or []
                for block in content:
                    if block.get("type") in ("toolCall", "tool_use"):
                        tool_calls.append({
                            "name": block.get("name"),
                            "arguments": sd._short_args(
                                block.get("arguments") or block.get("input")),
                        })
                    elif block.get("type") == "text" and (block.get("text") or "").strip():
                        texts.append(block["text"])
            elif role == "toolResult":
                raw = msg.get("content")
                if isinstance(raw, list):
                    raw = "".join(str(x.get("text", "")) if isinstance(x, dict) else str(x)
                                  for x in raw)
                tool_results.append(str(raw or "")[:6000])
    answer = texts[-1] if texts else ""
    return {
        "arm": arm, "question": question, "seconds": seconds,
        "exit_code": code, "error": error,
        "provider": model_seen["provider"], "model": model_seen["model"],
        "usage": usage,
        "tool_calls": tool_calls, "tool_call_count": len(tool_calls),
        "answer": answer, "texts_full": texts,
        "tool_results_count": len(tool_results),
        "tool_results_sample": tool_results[:3],
    }


def summarize(questions_doc: dict, results: dict, judge: dict, ingest: dict, out: Path) -> dict:
    questions = questions_doc["questions"]
    per_arm = {}
    for arm in ARMS:
        rows = []
        for q in questions:
            qid = q["id"]
            cell = (judge["scores"].get(qid) or {}).get(arm)
            if cell is None:
                continue
            r = ((results.get(qid) or {}).get(arm) or {})
            l1 = cell["l1"]
            v = (judge["verdicts"].get(qid) or {}).get(arm) or {}
            rows.append({
                "qid": qid, "dimension": q["dimension"],
                "correct": v.get("correct"), "quality": v.get("quality"),
                "keyword_rate": l1.get("keyword_rate"),
                "abstained": l1.get("abstained"), "empty": l1.get("empty"),
                "tool_calls": cell.get("tool_calls"),
                "seconds": r.get("seconds"),
                "answer_chars": len((r.get("answer") or "").strip()),
                "attempts": len(r.get("attempts") or []),
                "malformed_flag": bool(r.get("answer_malformed_after_retries")),
            })
        if not rows:
            continue
        in_doc = [r for r in rows if r["dimension"] != "off_topic_abstention"]
        off = [r for r in rows if r["dimension"] == "off_topic_abstention"]
        per_arm[arm] = {
            "n": len(rows),
            "correct": sum(1 for r in rows if r["correct"] == 1),
            "correct_in_doc": sum(1 for r in in_doc if r["correct"] == 1),
            "n_in_doc": len(in_doc),
            "abstention_correct": sum(1 for r in off if r["correct"] == 1),
            "n_off": len(off),
            "mean_quality": round(sum(r["quality"] or 0 for r in rows) / len(rows), 2),
            "mean_quality_in_doc": round(sum(r["quality"] or 0 for r in in_doc) / len(in_doc), 2),
            "mean_seconds": round(sum((r["seconds"] or 0) for r in rows) / len(rows), 1),
            "mean_tool_calls": round(sum(len(r["tool_calls"] or []) for r in rows) / len(rows), 2),
            "retried_cells": sum(1 for r in rows if r["attempts"] > 1),
            "malformed_after_retries": sum(1 for r in rows if r["malformed_flag"]),
            "none_verdicts": sum(1 for r in rows if r["correct"] is None),
            "rows": rows,
        }
    by_dim = {}
    dims = sorted({q["dimension"] for q in questions})
    for dim in dims:
        by_dim[dim] = {}
        for arm in per_arm:
            ds = [r for r in per_arm[arm]["rows"] if r["dimension"] == dim]
            if not ds:
                continue
            by_dim[dim][arm] = {
                "correct": sum(1 for r in ds if r["correct"] == 1), "n": len(ds),
                "quality": round(sum(r["quality"] or 0 for r in ds) / len(ds), 2),
            }
    qids = [q["id"] for q in questions]
    paired = {}
    for left, right in PAIRS:
        left_rows = [((judge["verdicts"].get(qid) or {}).get(left) or {}) for qid in qids]
        right_rows = [((judge["verdicts"].get(qid) or {}).get(right) or {}) for qid in qids]
        cells = [(l.get("correct"), r.get("correct")) for l, r in zip(left_rows, right_rows)
                 if l.get("correct") is not None and r.get("correct") is not None]
        if cells:
            paired[f"{left}_vs_{right}"] = c.mcnemar_exact(
                [x[0] == 1 for x in cells], [x[1] == 1 for x in cells])
    summary = {
        "stage": "laya-ab", "utc": c.now(), "model": c.MODEL,
        "document": {
            "title": questions_doc["document"]["title"],
            "chars": ingest.get("source_chars"),
            "kb_id": ingest.get("kb_id"),
            "split": ingest.get("split"), "part_count": ingest.get("part_count"),
            "strategy": ingest.get("strategy"), "planner": ingest.get("planner"),
        },
        "questions": len(questions),
        "arms": [arm for arm in ARMS if arm in per_arm],
        "pairs": [list(p) for p in PAIRS],
        "per_arm": {arm: {k: v for k, v in per_arm[arm].items() if k != "rows"}
                    for arm in per_arm},
        "by_dimension": by_dim,
        "paired_tests": paired,
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "laya_ab.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--arms", default=",".join(ARMS))
    parser.add_argument("--qids", default="")
    args = parser.parse_args()
    c.check_frozen(args.run)
    if c.done(args.run, "laya-ab"):
        print("laya-ab: already done")
        return 0
    record = c.manifest(args.run)
    sd.MCP_PROJECT = c.REPO / ".run" / "omp-kb-project"
    c.require(sd.MCP_PROJECT.is_dir(), f"OMP kb-mcp project dir missing: {sd.MCP_PROJECT}")
    out = c.run_dir(args.run) / "laya-ab"
    out.mkdir(parents=True, exist_ok=True)
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    c.require(all(a in ARMS for a in arms), f"unknown arm in {arms}")
    c.ledger(args.run, "laya-ab", "start", arms=arms, scripts=c.script_hashes())

    questions_doc = sd.dim_questions()
    questions = questions_doc["questions"]
    if args.qids:
        want = {x.strip() for x in args.qids.split(",") if x.strip()}
        questions = [q for q in questions if q["id"] in want]

    ingest = sd.ingest_document(args.run, record, out)

    results_path = out / "results.json"
    results = c.load_json(results_path) if results_path.exists() else {}
    for q in questions:
        qid = q["id"]
        results.setdefault(qid, {})
        for arm in arms:
            prior = results[qid].get(arm)
            if prior and sd._valid_answer(prior.get("answer")):
                print(f"{qid}/{arm}: cached", flush=True)
                continue
            attempts = []
            row = None
            for attempt in range(1, 4):
                cand = run_omp(arm, q["question"], ingest["kb_id"], ingest["kb_name"] or "", out)
                c.require(cand.get("provider") == PROVIDER and cand.get("model") == "qwen-flash",
                          f"{qid}/{arm}: unexpected model {cand.get('provider')}/{cand.get('model')}")
                ok = sd._valid_answer(cand.get("answer"))
                attempts.append({"attempt": attempt, "ok": ok,
                                 "tool_call_count": cand.get("tool_call_count"),
                                 "seconds": cand.get("seconds")})
                if ok:
                    row = cand
                    break
                print(f"{qid}/{arm}: attempt {attempt} malformed answer, retrying", flush=True)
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
    judge = sd.judge_answers(questions, results, out)
    summary = summarize(questions_doc, results, judge, ingest, out)
    (out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    (out / "judge.json").write_text(json.dumps(judge, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    full = (not args.qids and set(arms) == set(ARMS)
            and all(all((results.get(q["id"]) or {}).get(a) for a in ARMS)
                    for q in questions_doc["questions"]))
    if full:
        c.ledger(args.run, "laya-ab", "done", arms=arms,
                 per_arm={arm: summary["per_arm"][arm] for arm in ARMS if arm in summary["per_arm"]})
        print("laya-ab done:", json.dumps(summary["per_arm"], ensure_ascii=False), flush=True)
    else:
        c.ledger(args.run, "laya-ab", "partial", arms=arms,
                 qids=[q["id"] for q in questions],
                 per_arm={arm: summary["per_arm"][arm] for arm in summary["per_arm"]})
        print("laya-ab partial run (stage not marked done):",
              json.dumps(summary["per_arm"], ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
