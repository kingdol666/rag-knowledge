#!/usr/bin/env python3
"""S8 — question-dimension comparative experiment (new long document, 5 retrieval arms).

A fresh long document (GraphQL Specification Section 3: Type System) is
direct-ingested into a run-prefixed knowledge base with the A2.5 agent split
plan. A designed question set spans six dimensions:

  simple_lookup           one-fact lookup in one section
  numeric_table           exact values / defaults from tables
  deep_reasoning          why-question requiring rule + rationale
  doc_only_detail         a fact that only this document contains
  cross_section_synthesis facts spread over two sections
  off_topic_abstention    questions with no answer in the document (must abstain)

Each question is asked under five retrieval arms, every model decision going
through OMP (`ustc/qwen-flash`) as an in-band tool-using agent restricted to
that arm's kb-mcp tools:

  hybrid     kb_hybrid_search + kb_doc_read
  vector     kb_search_vector (top_k=10, threshold 0.35, slim) + kb_doc_read
  two_stage  kb_search_two_stage + kb_doc_read
  librarian  kb_list -> kb_get_documents -> kb_laya_judge -> kb_doc_read
  catalog    kb_search (metadata keyword scan) + kb_doc_read

Each answer is scored offline by an external judge model against the frozen
ground-truth key (0/1 correctness + 0-5 quality) and by L1 deterministic checks
(gold keywords, abstention behaviour, citation grounding).

Run with the kb-mcp Python environment:  stage_dimension.py --run <name>
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

HERE = Path(__file__).resolve().parent
CANON = c.CANON
DIM_DIR = CANON / "dimension"
DOC = DIM_DIR / "docs" / "graphql-spec-section3.md"
QUESTIONS = DIM_DIR / "questions.json"
PLAN = DIM_DIR / "plans-graphql-plan.json"
ARMS = ("hybrid", "vector", "two_stage", "librarian", "catalog")
MODEL = c.MODEL
PROVIDER = "ustc"
OMP_EXE = shutil.which("omp.exe") or shutil.which("omp")
WEB_BASE = "http://127.0.0.1:6789"   # literal loopback only
WEB_HOST, WEB_PORT = "127.0.0.1", 6789
MCP_PROJECT = None  # resolved from the repo .run/omp-kb-project (written by web engine)

# built-in tools are denied through the OMP config overlay; the arm's kb-mcp
# tools are the only tools left. tools.commands=false keeps the direct tool
# surface (in-band tool calls) instead of bash command shims.
BUILTIN_DENY = {
    "bash": "deny", "read": "deny", "edit": "deny", "write": "deny",
    "grep": "deny", "glob": "deny", "find": "deny", "eval": "deny",
    "task": "deny", "wait": "deny", "todo": "deny", "web_search": "deny",
    "lsp": "deny", "ast_grep": "deny", "ast_edit": "deny",
}
ALL_KB_TOOLS = (
    "kb_list", "kb_search", "kb_search_vector", "kb_search_two_stage",
    "kb_hybrid_search", "kb_laya_judge", "kb_doc_read", "kb_get_documents",
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def guard_web_url(path: str) -> str:
    """Only literal loopback web paths are legal targets (SSRF hard bound)."""
    c.require(path.startswith("/") and "//" not in path and "\\" not in path,
              f"refusing non-path URL fragment: {path!r}")
    for info in socket.getaddrinfo(WEB_HOST, WEB_PORT):
        ip = ipaddress.ip_address(info[4][0])
        c.require(ip.is_loopback, f"blocked non-loopback resolve: {ip}")
    return WEB_BASE + path


def web_json(path: str, method: str, payload, token: str, timeout: int = 120):
    req = urllib.request.Request(guard_web_url(path), method=method,
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except ValueError:
            return {"success": False, "status": exc.code, "error": raw[:300]}


def mcp(tool: str, arguments: dict, timeout: float = 600.0) -> dict:
    started = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(c.REPO / "scripts/mcp_call.py"), tool,
         json.dumps(arguments, ensure_ascii=False), "--raw"],
        cwd=c.REPO, capture_output=True, encoding="utf-8", errors="replace",
        timeout=timeout, stdin=subprocess.DEVNULL)
    start, end = proc.stdout.find("{"), proc.stdout.rfind("}")
    c.require(start >= 0 and end > start, f"{tool}: no JSON in MCP output: {proc.stdout[:200]!r}")
    return json.loads(proc.stdout[start:end + 1])


def dim_questions() -> dict:
    return c.load_json(QUESTIONS)


def _overlay(arm: str, out: Path) -> Path:
    """Allow ONLY the arm's kb-mcp tools: every other kb tool is denied."""
    allowed = {
        "hybrid": {"kb_hybrid_search", "kb_doc_read", "kb_list"},
        "vector": {"kb_search_vector", "kb_doc_read"},
        "two_stage": {"kb_search_two_stage", "kb_doc_read"},
        "librarian": {"kb_list", "kb_get_documents", "kb_laya_judge", "kb_doc_read"},
        "catalog": {"kb_search", "kb_doc_read", "kb_list"},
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
        "hybrid": (
            "Use kb_hybrid_search (kb_scope=the knowledge base id below) first: it runs the "
            "vector lane and the catalog lane, merges, judges with the Laya engine and returns "
            "cut.kept plus reads. Then read kept documents with kb_doc_read (kb_id + doc_path, "
            "max_chars up to 4000) to verify a quote. You may also call kb_list."
        ),
        "vector": (
            "Use kb_search_vector with kb_id set to the knowledge base id below, top_k=10, "
            "score_threshold=0.35, slim=true. Read the best matching documents with kb_doc_read "
            "(kb_id + doc_path, max_chars up to 4000) to verify quotes."
        ),
        "two_stage": (
            "Use kb_search_two_stage with kb_id set to the knowledge base id below "
            "(stage1_top_k=20, stage2_top_k=5). Read the best matching documents with kb_doc_read "
            "(kb_id + doc_path, max_chars up to 4000) to verify quotes."
        ),
        "librarian": (
            "Tiered flow: call kb_list to find the knowledge base, kb_get_documents(lightweight=true) "
            "to see document descriptions, kb_laya_judge with document references "
            "([{kb_id, doc_path}, ...], criterion='evidence', threshold=0.5) to select survivors, "
            "then kb_doc_read the survivors (kb_id + doc_path, max_chars up to 4000)."
        ),
        "catalog": (
            "Use kb_search (metadata keyword scan on document names and descriptions) with "
            "kb_id set to the knowledge base id, then kb_doc_read the matching documents "
            "(kb_id + doc_path, max_chars up to 4000)."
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
        "knowledge.\n\n"
        f"QUESTION: {question}\n"
    )


def _short_args(args: dict) -> dict:
    out = {}
    for k, v in (args or {}).items():
        if isinstance(v, str) and len(v) > 300:
            out[k] = v[:300] + "…"
        elif isinstance(v, (list, dict)):
            s = json.dumps(v, ensure_ascii=False)
            out[k] = s[:300] + ("…" if len(s) > 300 else "")
        else:
            out[k] = v
    return out


def _valid_answer(answer) -> bool:
    """A real answer: non-empty text that is NOT a malformed pseudo-tool call.

    The provider occasionally emits a text-only turn containing literal
    `<tool_call>mcp__kb_mcp_...` XML instead of a structured tool call; the
    session ends with zero real tool calls and the pseudo-call as the answer.
    Such a cell is not a measured answer and is retried (same retry budget as
    the recorded run.py model(): 3 attempts).
    """
    text = (answer or "").strip()
    if not text:
        return False
    if "<tool_call>" in text or "</function>" in text or "mcp__kb_mcp_" in text:
        return False
    if "<parameter=" in text or "<function=" in text:
        return False
    return True


def run_omp(arm: str, question: str, kb_id: str, kb_name: str, out: Path,
            timeout_s: int = 420) -> dict:
    """One arm/question OMP agent session (in-band MCP tool loop). Returns a raw trace."""
    overlay = _overlay(arm, out)
    prompt = _prompt(arm, question, kb_id, kb_name)
    flags = [
        "--model", MODEL, "--thinking", "off", "--no-skills", "--no-rules",
        "--no-context-files", "--no-extensions", "--no-session", "--mode=json",
        "--auto-approve", "--cwd", str(MCP_PROJECT), "--config", str(overlay),
        f"--max-time={int(timeout_s) - 20}s", "-p",
    ]
    started = time.perf_counter()
    try:
        proc = subprocess.run([OMP_EXE, *flags, prompt], cwd=str(MCP_PROJECT),
                              capture_output=True, encoding="utf-8", errors="replace",
                              timeout=timeout_s, stdin=subprocess.DEVNULL)
        stdout, code, error = proc.stdout, proc.returncode, None
        if code:
            error = (proc.stderr or "")[:600]
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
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
                            "arguments": _short_args(block.get("arguments") or block.get("input")),
                        })
                    elif block.get("type") == "text" and (block.get("text") or "").strip():
                        texts.append(block["text"])
            elif role == "toolResult":
                raw = msg.get("content")
                if isinstance(raw, list):
                    raw = "".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in raw)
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


def _web_token() -> str:
    loop = c.REPO / "storage" / "loop-auth.json"
    if loop.exists():
        tok = json.loads(loop.read_text(encoding="utf-8")).get("token")
        if tok:
            return tok
    for line in (c.REPO / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("MCP_AUTH_TOKEN="):
            return line.split("=", 1)[1].strip()
    return ""


def _kb_lookup(name: str) -> str:
    r = mcp("kb_list", {"lightweight": True}, timeout=120)
    for row in r.get("catalog") or []:
        if row.get("name") == name:
            return row.get("kb_id")
    return ""


def _wait_task(task_id, seconds: float) -> dict:
    if not task_id:
        return {"status": "missing"}
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        data = mcp("kb_task_status", {"task_id": task_id}, timeout=120)
        if data.get("status") in ("done", "failed", "error"):
            return data
        time.sleep(2)
    return {"status": "timeout"}


def ingest_document(run: str, record: dict, out: Path) -> dict:
    """Exercise the real direct-ingest API: create the KB, split-plan + create
    the doc parts through POST /api/kb/documents/create {agentPlan}, tag,
    reindex, then verify every part is readable and searchable.

    Resumable: if a previous invocation of this run already finished the
    ingest, its ingest.json is reused (the KB id is the same run-prefixed KB).
    """
    cached = out / "ingest.json"
    if cached.exists():
        data = c.load_json(cached)
        if data.get("kb_id") and data.get("parts"):
            print(f"ingest: reusing {cached} (kb {data.get('kb_name')} parts={len(data['parts'])})",
                  flush=True)
            return data
    token = _web_token()
    kb_name = record["prefix"] + "-dimension"
    kb_id = _kb_lookup(kb_name)
    if not kb_id:
        created = web_json("/api/kb/create", "POST",
                           {"name": kb_name, "description":
                            "Run-prefixed dimension experiment KB: GraphQL Specification Section 3 "
                            "(Type System) ingested via the A2.5 agent split plan."}, token)
        c.require(created.get("success") is not False, f"kb_create failed: {created}")
        kb_id = (created.get("knowledgeBase") or {}).get("id") or created.get("id")
        c.require(bool(kb_id), f"kb_create returned no id: {created}")
    out.mkdir(parents=True, exist_ok=True)
    doc_text = DOC.read_text(encoding="utf-8")
    source_chars = len(doc_text)
    plan = c.load_json(PLAN)
    body = {
        "kbId": kb_id, "name": "GraphQL-Spec-Section3-Type-System.md",
        "content": doc_text,
        "description": ("GraphQL Specification Section 3 (Type System): type definitions, built-in "
                        "scalars, objects, interfaces, unions, enums, input objects, List/NonNull, directives."),
        "agentPlan": plan,
    }
    created = web_json("/api/kb/documents/create", "POST", body, token, timeout=300)
    c.require(created.get("success") is not False, f"document create failed: {created}")
    parts = created.get("documents") or ([created["document"]] if created.get("document") else [])
    c.require(parts, f"documents/create returned no document: {created}")
    (out / "ingest-create.json").write_text(json.dumps(created, ensure_ascii=False, indent=1),
                                            encoding="utf-8")
    tags = ["GraphQL", "type-system", "specification"]
    for part in parts:
        dp = part.get("path") or part.get("docPath") or ""
        if dp:
            try:
                web_json("/api/kb/documents/tags", "PATCH",
                         {"kbId": kb_id, "docPath": dp, "tags": tags}, token)
            except Exception as exc:  # noqa: BLE001
                (out / "tags-error.json").write_text(
                    json.dumps({"docPath": dp, "error": str(exc)[:300]}, ensure_ascii=False),
                    encoding="utf-8")
    task = mcp("kb_reindex", {"kb_id": kb_id, "force": True}, timeout=600)
    settled = _wait_task(task.get("task_id"), 600)
    (out / "reindex.json").write_text(json.dumps(settled, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    c.require(settled.get("status") == "done", f"reindex did not finish: {settled.get('status')}")
    stats = mcp("kb_search_stats", {"kb_id": kb_id}, timeout=120)
    (out / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    docs = mcp("kb_get_documents", {"kb_id": kb_id, "lightweight": True}, timeout=120)
    readback = []
    for row in docs.get("catalog") or []:
        dp = row.get("doc_path") or row.get("path") or ""
        if not dp:
            continue
        r = mcp("kb_doc_read", {"kb_id": kb_id, "doc_path": dp, "max_chars": 40000}, timeout=120)
        readback.append({"doc_path": dp, "name": row.get("name"), "description": row.get("description"),
                         "chars": len(r.get("content") or ""), "truncated": r.get("truncated"),
                         "total_lines": r.get("totalLines")})
    probe = mcp("kb_search_vector", {
        "query": "GraphQL Non-Null type default nullable", "kb_id": kb_id,
        "top_k": 5, "score_threshold": 0.3, "slim": True, "wait_budget_ms": 30000}, timeout=200)
    ingest = {
        "kb_id": kb_id, "kb_name": kb_name, "source_chars": source_chars,
        "split": created.get("split"), "part_count": created.get("part_count"),
        "strategy": created.get("strategy"), "planner": created.get("planner"),
        "parts": [{"path": p.get("path"), "id": p.get("id")} for p in parts],
        "readback": readback,
        "stats": stats.get("stats"),
        "probe": {"success": probe.get("success"), "count": probe.get("count"),
                  "top": [{"doc_path": r.get("doc_path"), "score": r.get("score")}
                          for r in (probe.get("results") or [])[:5]]},
    }
    (out / "ingest.json").write_text(json.dumps(ingest, ensure_ascii=False, indent=1), encoding="utf-8")
    c.require(probe.get("success") is not False and probe.get("count", 0) >= 1,
              "ingested document is not retrievable by vector search")
    return ingest


def _l1(q: dict, answer: str, row: dict) -> dict:
    low = answer.lower()
    kw = [k for k in (q.get("gold_keywords") or []) if k]
    hit = [k for k in kw if k.lower() in low]
    abstained = any(phrase in low for phrase in (
        "does not contain", "does not mention", "not mention", "not in the knowledge base",
        "no information", "cannot be answered", "not answered", "does not provide",
        "not found in", "not included", "unable to find", "no relevant", "absent",
        "knowledge base does not", "not available in"))
    return {
        "keywords": kw, "keyword_hits": hit,
        "keyword_rate": round(len(hit) / len(kw), 3) if kw else None,
        "abstained": abstained,
        "empty": not answer.strip(),
    }


def _parse_json_obj(text: str):
    dec = json.JSONDecoder()
    for i, ch in enumerate(text or ""):
        if ch == "{":
            try:
                obj, _ = dec.raw_decode(text[i:])
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue
    return None


def _omp_oneshot(prompt: str, timeout_s: int = 180) -> dict:
    """One judge call: fresh OMP process, no tools, JSON output."""
    flags = [
        "--model", MODEL, "--thinking", "off", "--no-tools", "--no-skills",
        "--no-context-files", "--no-extensions", "--no-session", "--mode=json",
        f"--max-time={timeout_s - 20}s", "-p", prompt,
    ]
    try:
        proc = subprocess.run([OMP_EXE, *flags], cwd=str(MCP_PROJECT),
                              capture_output=True, encoding="utf-8", errors="replace",
                              timeout=timeout_s, stdin=subprocess.DEVNULL)
        stdout, code, error = proc.stdout, proc.returncode, (proc.stderr or "")[:400] if proc.returncode else None
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        code, error = None, "timeout"
    provider = model = None
    texts = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "message_end":
            msg = ev.get("message") or {}
            if msg.get("role") == "assistant":
                provider, model = msg.get("provider"), msg.get("model")
                for b in msg.get("content") or []:
                    if b.get("type") == "text":
                        texts.append(b.get("text", ""))
    return {"provider": provider, "model": model, "text": "".join(texts),
            "exit": code, "error": error}


def judge_answers(questions: list[dict], results: dict, out: Path) -> dict:
    """External judge (same model family, fresh process) scores every answer
    against the frozen key: correctness 0/1 + quality 0-5; plus L1 checks.
    Only (question, arm) cells that have an answer are judged."""
    scores = {}
    for q in questions:
        qid = q["id"]
        for arm in ARMS:
            row = (results.get(qid) or {}).get(arm)
            if row is None:
                continue
            answer = (row.get("answer") or "").strip()
            l1 = _l1(q, answer, row)
            scores.setdefault(qid, {})[arm] = {"l1": l1, "answer": answer,
                                               "tool_calls": row.get("tool_calls")}
    prompt_template = (
        "You are a strict grader in a controlled retrieval experiment.\n"
        "Below is a QUESTION, its GROUND TRUTH (complete answer from the source document), "
        "and a CANDIDATE ANSWER produced by a retrieval system.\n"
        "Score the candidate:\n"
        "- correct: 1 if the candidate states the same facts as the ground truth (allow "
        "paraphrase, require all key facts/numbers); 0 otherwise. For an off-topic question, "
        "1 means the candidate explicitly refused / said the knowledge base does not contain "
        "it AND did not invent an answer.\n"
        "- quality: 0-5 (5 = fully correct, well-cited, exact wording; 0 = wrong/fabricated).\n"
        "Reply with ONLY a JSON object: {{\"correct\": 0|1, \"quality\": 0-5, \"reason\": \"<one line>\"}}\n\n"
        "QUESTION: {question}\nGROUND TRUTH: {gt}\nCANDIDATE ANSWER: {answer}\n"
    )
    verdicts = {}
    progress = out / "judge-progress.json"
    if progress.exists():
        verdicts = c.load_json(progress)
    for q in questions:
        for arm in ARMS:
            if arm not in (scores.get(q["id"]) or {}):
                continue  # partial run: this cell was never asked
            if (verdicts.get(q["id"]) or {}).get(arm, {}).get("correct") is not None:
                continue
            answer = scores[q["id"]][arm]["answer"]
            prompt = prompt_template.format(question=q["question"], gt=q["ground_truth"],
                                            answer=answer[:8000] or "(empty answer)")
            parsed = None
            res = {}
            for attempt in range(3):
                res = _omp_oneshot(prompt)
                parsed = _parse_json_obj(res.get("text", ""))
                if isinstance(parsed, dict) and parsed.get("correct") in (0, 1):
                    break
                parsed = None
            if parsed is None:
                verdicts.setdefault(q["id"], {})[arm] = {
                    "correct": None, "quality": None,
                    "reason": "judge parse failed after 3 attempts",
                    "judge_provider": res.get("provider"), "judge_model": res.get("model"),
                    "judge_raw": (res.get("text") or "")[:2000],
                }
            else:
                verdicts.setdefault(q["id"], {})[arm] = {
                    "correct": parsed.get("correct"),
                    "quality": parsed.get("quality"),
                    "reason": parsed.get("reason"),
                    "judge_provider": res.get("provider"), "judge_model": res.get("model"),
                    "judge_raw": (res.get("text") or "")[:2000],
                }
            progress.write_text(json.dumps(verdicts, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"scores": scores, "verdicts": verdicts}


def summarize(questions_doc: dict, results: dict, judge: dict, ingest: dict, out: Path) -> dict:
    questions = questions_doc["questions"]
    per_arm = {}
    for arm in ARMS:
        rows = []
        for q in questions:
            qid = q["id"]
            cell = (judge["scores"].get(qid) or {}).get(arm)
            if cell is None:
                continue  # partial run: cell not measured
            l1 = cell["l1"]
            v = (judge["verdicts"].get(qid) or {}).get(arm) or {}
            rows.append({"qid": qid, "dimension": q["dimension"],
                         "correct": v.get("correct"), "quality": v.get("quality"),
                         "keyword_rate": l1.get("keyword_rate"),
                         "abstained": l1.get("abstained"), "empty": l1.get("empty"),
                         "tool_calls": cell.get("tool_calls")})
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
    summary = {
        "stage": "dimension", "utc": c.now(), "model": MODEL,
        "document": {"title": questions_doc["document"]["title"],
                     "chars": ingest.get("source_chars"),
                     "kb_id": ingest.get("kb_id"),
                     "split": ingest.get("split"), "part_count": ingest.get("part_count"),
                     "strategy": ingest.get("strategy"), "planner": ingest.get("planner")},
        "questions": len(questions), "arms": [arm for arm in ARMS if arm in per_arm],
        "per_arm": {arm: {k: v for k, v in per_arm[arm].items() if k != "rows"}
                    for arm in per_arm},
        "by_dimension": by_dim,
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "dimension.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                        encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--arms", default=",".join(ARMS))
    parser.add_argument("--qids", default="")
    args = parser.parse_args()
    c.check_frozen(args.run)
    if c.done(args.run, "dimension"):
        print("dimension: already done")
        return 0
    record = c.manifest(args.run)
    global MCP_PROJECT
    MCP_PROJECT = c.REPO / ".run" / "omp-kb-project"
    c.require(MCP_PROJECT.is_dir(), f"OMP kb-mcp project dir missing: {MCP_PROJECT}")
    out = c.run_dir(args.run) / "dimension"
    out.mkdir(parents=True, exist_ok=True)
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    c.require(all(a in ARMS for a in arms), f"unknown arm in {arms}")
    c.ledger(args.run, "dimension", "start", arms=arms, scripts=c.script_hashes())

    questions_doc = dim_questions()
    questions = questions_doc["questions"]
    if args.qids:
        want = {x.strip() for x in args.qids.split(",") if x.strip()}
        questions = [q for q in questions if q["id"] in want]

    ingest = ingest_document(args.run, record, out)

    results_path = out / "results.json"
    results = c.load_json(results_path) if results_path.exists() else {}
    for q in questions:
        qid = q["id"]
        results.setdefault(qid, {})
        for arm in arms:
            prior = results[qid].get(arm)
            if prior and _valid_answer(prior.get("answer")):
                print(f"{qid}/{arm}: cached", flush=True)
                continue
            attempts = []
            row = None
            for attempt in range(1, 4):
                cand = run_omp(arm, q["question"], ingest["kb_id"], ingest["kb_name"] or "", out)
                c.require(cand.get("provider") == PROVIDER and cand.get("model") == "qwen-flash",
                          f"{qid}/{arm}: unexpected model {cand.get('provider')}/{cand.get('model')}")
                ok = _valid_answer(cand.get("answer"))
                attempts.append({"attempt": attempt, "ok": ok,
                                 "tool_call_count": cand.get("tool_call_count"),
                                 "seconds": cand.get("seconds")})
                if ok:
                    row = cand
                    break
                print(f"{qid}/{arm}: attempt {attempt} malformed answer, retrying", flush=True)
            if row is None:
                row = cand  # keep the last attempt; flagged in attempts + summary
                row["answer_malformed_after_retries"] = True
            row["attempts"] = attempts
            results[qid][arm] = row
            results_path.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"{qid}/{arm}: {row['seconds']}s tools={row['tool_call_count']} "
                  f"answer={len(row.get('answer') or '')} chars", flush=True)
    judge = judge_answers(questions, results, out)
    summary = summarize(questions_doc, results, judge, ingest, out)
    (out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    (out / "judge.json").write_text(json.dumps(judge, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    full = (not args.qids and set(arms) == set(ARMS)
            and all(any((results.get(q["id"]) or {}).get(a) for a in ARMS)
                    for q in questions_doc["questions"]))
    if full:
        c.ledger(args.run, "dimension", "done", arms=arms,
                 per_arm={arm: summary["per_arm"][arm] for arm in ARMS if arm in summary["per_arm"]})
        print("dimension done:", json.dumps(summary["per_arm"], ensure_ascii=False), flush=True)
    else:
        c.ledger(args.run, "dimension", "partial", arms=arms,
                 qids=[q["id"] for q in questions],
                 per_arm={arm: summary["per_arm"][arm] for arm in summary["per_arm"]})
        print("dimension partial run (stage not marked done):",
              json.dumps(summary["per_arm"], ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
