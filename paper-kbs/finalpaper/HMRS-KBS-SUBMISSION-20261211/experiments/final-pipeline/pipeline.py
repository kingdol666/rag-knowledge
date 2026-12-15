#!/usr/bin/env python3
"""Final HMRS experiment pipeline: run manifest, preflight and stage dispatch.

Standard library only. Run with the kb-mcp Python environment:

    python -X utf8 pipeline.py --run <name> init
    # restart the stack, then:
    python -X utf8 pipeline.py --run <name> preflight --phase after
    python -X utf8 pipeline.py --run <name> all --reps 2

Single stages: filing, lifecycle, bm25, retrieval, ext-arms, verifier-order
(the last three take --rep N), summarize. A finished stage is a no-op.

Every stage writes under runs/<name>/ and appends events to ledger.jsonl.
Outbound HTTP in this file is limited to the literal loopback host and never
follows a redirect; MCP tools are called through scripts/mcp_call.py.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

BACKEND_PY = c.REPO / "backend/.venv/Scripts/python.exe"
PORTS = {"web": 6789, "backend": 8770, "mcp": 8000, "neo4j": 7687, "laya": 8791}
OMP_FLAGS = ["--model=ustc/qwen-flash", "--thinking=off", "--no-tools", "--no-skills",
             "--no-context-files", "--no-extensions", "--no-session", "--mode=json",
             "--max-time=60s"]
STAGES = {
    "filing": ("stage_filing.py", None),
    "lifecycle": ("stage_lifecycle.py", None),
    "bm25": ("bm25_lane.py", BACKEND_PY),
    "retrieval": ("stage_retrieval.py", None),
    "ext-arms": ("stage_ext_arms.py", None),
    "verifier-order": ("stage_verifier_order.py", None),
    "upper-bound": ("stage_upper_bound.py", None),
    "dimension": ("stage_dimension.py", None),
    "laya-ab": ("stage_laya_ab.py", None),
    "summarize": ("summarize.py", None),
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def http_get(url: str, timeout: float, limit: int = 300) -> dict:
    c.require(url.startswith("http://127.0.0.1:"), f"refusing non-loopback URL: {url!r}")
    try:
        with _OPENER.open(urllib.request.Request(url), timeout=timeout) as reply:
            return {"status": reply.status, "body": reply.read(limit).decode("utf-8", "replace")}
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "error": "HTTPError"}
    except (urllib.error.URLError, OSError) as exc:
        return {"status": None, "error": type(exc).__name__}


def mcp(tool: str, arguments: dict, timeout: float = 600.0) -> tuple[dict, float]:
    started = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(c.REPO / "scripts/mcp_call.py"), tool,
         json.dumps(arguments, ensure_ascii=False), "--raw"],
        cwd=c.REPO, capture_output=True, encoding="utf-8", errors="replace",
        timeout=timeout, stdin=subprocess.DEVNULL)
    start, end = proc.stdout.find("{"), proc.stdout.rfind("}")
    c.require(start >= 0 and end > start, f"{tool}: no JSON in MCP output: {proc.stdout[:200]!r}")
    return json.loads(proc.stdout[start:end + 1]), round(time.perf_counter() - started, 2)


def process_info(pid: int) -> dict:
    command = (
        "$p = Get-CimInstance Win32_Process -Filter 'ProcessId=%d'; "
        "if ($p) { $g = Get-Process -Id %d -ErrorAction SilentlyContinue; "
        "$q = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $p.ParentProcessId); "
        "[pscustomobject]@{pid=$p.ProcessId; ppid=$p.ParentProcessId; "
        "created=$(if ($g) { $g.StartTime.ToUniversalTime().ToString('o') } else { $null }); "
        "cmd=$p.CommandLine; parent_cmd=$q.CommandLine} | ConvertTo-Json -Compress }" % (pid, pid))
    proc = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=60)
    text = proc.stdout.strip()
    if not text.startswith("{"):
        return {"pid": pid, "error": "process not readable"}
    row = json.loads(text)
    return {k: (v.strip()[:400] if isinstance(v, str) else v) for k, v in row.items()}


def listeners() -> dict:
    proc = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    seen: dict[int, set[int]] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3] == "LISTENING":
            try:
                seen.setdefault(int(parts[1].rsplit(":", 1)[1]), set()).add(int(parts[4]))
            except ValueError:
                continue
    return {name: {"port": port, "processes": [process_info(pid) for pid in sorted(seen.get(port, set()))]}
            for name, port in PORTS.items()}


def catalog() -> dict:
    data, _ = mcp("kb_list", {"lightweight": True}, timeout=180)
    rows = sorted((str(r.get("kb_id")), str(r.get("name")), str(r.get("parent_id") or ""))
                  for r in (data.get("catalog") or []) if isinstance(r, dict))
    return {"success": data.get("success"), "collections": len(rows),
            "sha256": c.sha(json.dumps(rows, ensure_ascii=False).encode())}

def model_probe() -> dict:
    exe = shutil.which("omp.exe") or shutil.which("omp")
    c.require(exe, "OMP executable not found on PATH")
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="hmrs-final-probe-") as cwd:
        proc = subprocess.run([exe, *OMP_FLAGS, "-p", "Reply with exactly the word OK and nothing else."],
                              cwd=cwd, capture_output=True, encoding="utf-8", errors="replace",
                              timeout=150, stdin=subprocess.DEVNULL)
    message = {}
    for line in proc.stdout.splitlines():
        if line.lstrip().startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "message_end" and event.get("message", {}).get("role") == "assistant":
                message = event["message"]
    identity = (message.get("provider"), message.get("model"), message.get("stopReason"))
    return {"provider": identity[0], "model": identity[1], "stop": identity[2],
            "exit_code": proc.returncode, "seconds": round(time.perf_counter() - started, 1),
            "usage": message.get("usage"), "pass": identity == ("ustc", "qwen-flash", "stop")}


def _wait_task(task_id, seconds: float = 90) -> dict:
    if not task_id:
        return {"status": "missing"}
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        data, _ = mcp("kb_task_status", {"task_id": task_id}, timeout=120)
        if data.get("status") == "done" or data.get("success") is False:
            return data
        if data.get("status") in ("failed", "error"):
            return data
        time.sleep(2)
    return {"status": "timeout"}


def _chunks(task: dict):
    return ((task or {}).get("result") or {}).get("vector_index", {}).get("total_chunks")


def canary(run: str) -> dict:
    """Prove the write path on a throwaway collection and warm the web routes."""
    name = f"hmrs-20261213-canary-{run}"
    body = ("# Canary\n\nThe final pipeline canary is a synthetic record with the inventory code "
            f"CANARY-{run}. It exists only to prove the write path.\n")
    query = "final pipeline canary inventory code"
    steps: list[dict] = []
    state: dict[str, object] = {"root": None, "child": None, "doc": None, "path": None, "task": None}

    def norm(value):
        return str(value or "").replace("\\", "/")

    def step(label, tool, arguments, accept):
        """accept(response) returns (ok, detail, kept). Returns (ok, kept)."""
        try:
            data, seconds = mcp(tool, arguments)
            ok, detail, kept = accept(data)
            steps.append({"step": label, "tool": tool, "ok": bool(ok), "seconds": seconds,
                          "success": data.get("success"), "detail": detail})
            return bool(ok), kept
        except Exception as exc:  # recorded; the caller decides whether to continue
            steps.append({"step": label, "tool": tool, "ok": False,
                          "error": f"{type(exc).__name__}: {exc}"[:300]})
            return False, None

    def kb_id(data):
        return (data.get("knowledgeBase") or {}).get("id")

    def doc_fields(data):
        document = data.get("document") or {}
        return {"id": document.get("id"), "path": norm(document.get("path")),
                "task": (data.get("_auto_index") or {}).get("task_id")}

    ok, root = step("create_root", "kb_create", {"name": name, "description": "Pipeline canary."},
                    lambda d: (kb_id(d) is not None, {"id": kb_id(d)}, kb_id(d)))
    state["root"] = root
    try:
        if ok:
            ok, state["child"] = step(
                "create_child", "kb_create",
                {"name": name + "-child", "description": "Pipeline canary child.", "parent_id": root},
                lambda d: (kb_id(d) is not None, {"id": kb_id(d)}, kb_id(d)))
        if ok:
            ok, fields = step(
                "create_document", "kb_doc_create",
                {"kb_id": state["child"], "name": "canary.md", "content": body,
                 "description": "Synthetic canary record for the final pipeline."},
                lambda d: (bool(doc_fields(d)["id"]), doc_fields(d), doc_fields(d)))
            state.update(doc=(fields or {}).get("id"), path=(fields or {}).get("path"),
                         task=(fields or {}).get("task"))
            auto = _wait_task(state.get("task"), seconds=60)
            steps.append({"step": "auto_index", "tool": "kb_task_status", "ok": bool(_chunks(auto)),
                          "detail": {"status": auto.get("status"), "chunks": _chunks(auto)}})
            if ok and not _chunks(auto):
                ok, _ = step(
                    "explicit_index", "kb_index_document",
                    {"kb_id": state["child"], "doc_path": state.get("path")},
                    lambda d: (bool((d.get("vector_index") or {}).get("total_chunks")),
                               {"chunks": (d.get("vector_index") or {}).get("total_chunks")}, None))
        if ok:
            step("read_back", "kb_doc_read", {"doc_id": state.get("doc"), "max_chars": 4000},
                 lambda d: (d.get("content") == body, {"equal": d.get("content") == body}, None))
            step("scoped_vector", "kb_search_vector",
                 {"query": query, "kb_id": state["child"], "top_k": 3, "score_threshold": 0.0},
                 lambda d: (any(norm(r.get("doc_path")) == state.get("path")
                                for r in d.get("results") or []),
                            {"hits": len(d.get("results") or [])}, None))
            step("list_shelf", "kb_get_documents",
                 {"kb_id": state["child"], "lightweight": True},
                 lambda d: (any(r.get("doc_id") == state.get("doc") for r in d.get("catalog") or []),
                            {"count": d.get("count")}, None))

            # Regression check for the registry cap: create more documents in a
            # row than task_registry.MAX_RUNNING (20) without pausing, and
            # require a confirmed index receipt for every one of them.
            bulk = {}
            for i in range(24):
                try:
                    data, _ = mcp("kb_doc_create", {
                        "kb_id": state["child"], "name": f"bulk-{i:02d}.md",
                        "content": (f"# Bulk canary {i:02d}\n\nSynthetic bulk record {i:02d} with the "
                                    f"inventory code CANARY-BULK-{i:02d}.\n"),
                        "description": f"Synthetic bulk canary record {i:02d}."})
                    task = (data.get("_auto_index") or {}).get("task_id")
                    if task:
                        bulk[task] = f"bulk-{i:02d}.md"
                except RuntimeError:
                    pass
            outcome, left = {}, dict(bulk)
            deadline = time.monotonic() + 300
            while left and time.monotonic() < deadline:
                for task in list(left):
                    try:
                        view, _ = mcp("kb_task_status", {"task_id": task})
                    except RuntimeError:
                        continue
                    if view.get("status") in ("running", "pending", "queued"):
                        continue
                    outcome[left.pop(task)] = {"status": view.get("status"), "error": view.get("error"),
                                               "chunks": _chunks(view)}
                if left:
                    time.sleep(1)
            by_status: dict = {}
            for value in outcome.values():
                by_status[value["status"]] = by_status.get(value["status"], 0) + 1
            steps.append({"step": "batch_auto_index", "tool": "kb_task_status",
                          "ok": (len(bulk) == 24 and not left
                                 and all(v["status"] == "done" and v["chunks"] for v in outcome.values())),
                          "detail": {"documents": len(bulk), "by_status": by_status, "unsettled": len(left),
                                     "errors": sorted({str(v["error"]) for v in outcome.values() if v.get("error")})[:3]}})

            def at(data, leaf):
                path = norm((data.get("document") or {}).get("path"))
                return bool(path) and path.rsplit("/", 1)[-1] == leaf, {"path": path}, path

            ok, path = step("rename", "kb_doc_update_meta",
                            {"kb_id": state["child"], "doc_path": state.get("path"),
                             "name": "canary-renamed.md"},
                            lambda d: at(d, "canary-renamed.md"))
            state["path"] = path

            def move_step(label, target, changes_folder):
                before = state.get("path")

                def accept(data):
                    good, detail, new = at(data, "canary-renamed.md")
                    moved = bool(new) and new.rsplit("/", 1)[0] != str(before).rsplit("/", 1)[0]
                    detail = {**detail, "reported_moved": data.get("moved"), "changed_folder": moved}
                    return (good and moved is changes_folder
                            and (changes_folder or data.get("moved") is False)), detail, new

                good, new = step(label, "kb_doc_move",
                                 {"doc_path": before, "target_kb_id": target}, accept)
                if good and changes_folder:
                    state["path"] = new
                return good

            if ok:
                ok = move_step("move_child_to_parent", root, True)
            if ok:
                ok = move_step("move_parent_to_child", state["child"], True)
            if ok:
                ok = move_step("same_kb_move_is_noop", state["child"], False)
        if ok:
            ok, task = step("forced_reindex", "kb_reindex", {"kb_id": root, "force": True},
                            lambda d: (bool(d.get("task_id")), {"task": d.get("task_id")},
                                       d.get("task_id")))
            if ok:
                result = _wait_task(task, seconds=300)
                steps.append({"step": "forced_reindex_settled", "tool": "kb_task_status",
                              "ok": result.get("status") == "done",
                              "detail": {"status": result.get("status"), "chunks": _chunks(result)}})
            # Regression check for handles left behind by a client reopen: a
            # forced reindex deletes chunks, after which unscoped searches can
            # meet stale segment readers and one of them reopens the client.
            # Searches running at the same moment must all still complete.
            # Two at once: the backend admits two vector jobs and answers a
            # third with capacity_exhausted by design.
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(_unscoped_search, range(2)))
            steps.append({"step": "unscoped_search_concurrent", "tool": "kb_search_vector",
                          "ok": all(_search_completed(item) for item in outcomes),
                          "detail": {"outcomes": outcomes}})
            step("stats", "kb_search_stats", {"kb_id": root},
                 lambda d: (d.get("success") is not False, {"has_stats": bool(d.get("stats"))}, None))
            step("stale_check", "experience_check_stale", {"kb_id": root},
                 lambda d: (d.get("success") is not False, {}, None))
            step("laya_engine", "kb_laya_judge",
                 {"query": "What is the canary inventory code?",
                  "documents": json.dumps([{"doc_path": state.get("path"), "content": body}]),
                  "criterion": "evidence", "threshold": 0.5, "max_evidence_chars": 4000},
                 lambda d: (((d.get("jev") or d).get("real_engine") is True),
                            {"real_engine": (d.get("jev") or d).get("real_engine"),
                             "scored": (d.get("jev") or d).get("scored_count")}, None))
            # The keyword index is rebuilt lazily after any collection delete, and
            # the MCP tool answers a cold keyword search early while the backend
            # keeps building. Trigger the rebuild, then poll until it is ready.
            try:
                state_of_index = _poll_keyword_state()
            except RuntimeError as exc:
                state_of_index = {"error": str(exc)[:120]}
            if _keyword_ready(state_of_index):
                steps.append({"step": "keyword_index_ready", "tool": "backend_status", "ok": True,
                              "detail": {"already_ready": True}})
            else:
                mark = time.perf_counter()
                cold, _ = mcp("kb_search_two_stage",
                              {"query": "warm up the keyword index", "stage1_top_k": 5,
                               "stage2_top_k": 3}, timeout=600)
                early = {"success": cold.get("success"), "seconds": round(time.perf_counter() - mark, 1)}
                deadline = time.monotonic() + 600
                while time.monotonic() < deadline and not _keyword_ready(_poll_keyword_state()):
                    time.sleep(5)
                final = _poll_keyword_state()
                steps.append({"step": "keyword_index_ready", "tool": "backend_status",
                              "ok": _keyword_ready(final), "seconds": round(time.perf_counter() - mark, 1),
                              "detail": {"cold_search_returned": early, "state": final}})
            step("two_stage", "kb_search_two_stage",
                 {"query": query, "kb_id": root, "stage1_top_k": 5, "stage2_top_k": 3},
                 lambda d: (d.get("success") is not False, {"count": d.get("count")}, None))
            step("delete_document", "kb_doc_delete",
                 {"kb_id": root, "doc_path": state.get("path")},
                 lambda d: (d.get("success") is not False, {}, None))
    finally:
        if state.get("root"):
            step("delete_collection", "kb_delete", {"kb_id": state["root"]},
                 lambda d: (d.get("success") is not False, {}, None))
            gone, waited = False, 0
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline and not gone:
                try:
                    rows = mcp("kb_list", {"lightweight": True}, 180)[0].get("catalog") or []
                    gone = not any(r.get("kb_id") == state["root"] for r in rows)
                except RuntimeError:
                    pass
                if not gone:
                    time.sleep(3)
                    waited += 3
            steps.append({"step": "cascade_settled", "tool": "kb_list", "ok": gone,
                          "detail": {"waited_seconds": waited}})
    failed = [s["step"] for s in steps if not s["ok"]]
    return {"name": name, "pass": not failed, "failed_steps": failed, "steps": steps,
            "seconds": round(sum(float(s.get("seconds") or 0) for s in steps), 1)}


def _keyword_state() -> dict | None:
    """Keyword-index readiness from the backend health endpoint, or ``None`` when unknown.

    ``/api/v1/health`` reports ``{"ready": bool, "building": bool}``. The MCP
    ``backend_status`` tool wraps the same endpoint with a 5 s timeout and
    answers an error object instead when the backend is busy; reading a missing
    object as "not building" released the gate while the build was still
    running (run r2, 18:32Z). So the endpoint is asked directly, and anything
    short of a definite reading is ``None``, which every caller treats as
    unknown.
    """
    reply = http_get("http://127.0.0.1:8770/api/v1/health", 20, limit=4000)
    try:
        data = json.loads(reply.get("body") or "null") if reply.get("status") == 200 else None
    except ValueError:
        data = None
    state = data.get("keyword_index") if isinstance(data, dict) else None
    if not isinstance(state, dict) or state.get("building") is None:
        return None
    return state


def _keyword_ready(state: dict | None) -> bool:
    return bool(state) and state.get("ready") is True and not state.get("building")


def _poll_keyword_state(attempts: int = 5) -> dict | None:
    """Latest definite state, or ``None`` if none could be read in ``attempts`` tries."""
    state = None
    for attempt in range(attempts):
        try:
            state = _keyword_state()
        except RuntimeError:
            state = None
        if state is not None:
            return state
        if attempt < attempts - 1:
            time.sleep(4)
    return None


def _embedding_search(query: str) -> dict:
    # 25 s stays below the 30 s HTTP timeout of the MCP client, so one call
    # waits for the search instead of leaving timed-out work behind.
    mark = time.perf_counter()
    data, _ = mcp("kb_search_vector", {"query": query, "top_k": 1, "score_threshold": 0.0, "slim": True,
                                       "wait_budget_ms": 25000}, timeout=900)
    retrieval = data.get("retrieval") if isinstance(data.get("retrieval"), dict) else {}
    return {"seconds": round(time.perf_counter() - mark, 1), "success": data.get("success"),
            "status": retrieval.get("status"), "count": data.get("count"),
            "degraded": retrieval.get("degraded")}


def _search_completed(outcome: dict) -> bool:
    return outcome.get("success") is True and outcome.get("status") in (None, "completed") and not outcome.get("degraded")


def _unscoped_search(number: int) -> dict:
    try:
        return _embedding_search(f"concurrent unscoped warm-up probe {number}")
    except RuntimeError as exc:
        return {"success": False, "status": "error", "error": str(exc)[:160]}


def wait_warm(backend_created: str | None, timeout: float = 900.0) -> dict:
    """Bring the restarted system out of its start-up window and time what it costs.

    A restarted backend answers /health at once, but two things are still
    pending. A start-up prewarm builds the keyword index in the background
    (139 to 146 s for this library); while it runs, the first request that
    needs an embedding waits for the lazily loaded model far longer than usual
    (measured 2026-12-13: 131 s against 14 s on an idle backend). So the gate
    (1) waits until no keyword build is running and (2) issues one read-only
    vector search, which loads the embedding model before anything timed
    depends on it. Both waits are recorded.

    Keyword-index readiness itself is recorded, not required: any collection
    delete invalidates that index, the MCP tool layer answers a cold keyword
    search after about 35 s while the backend keeps building, and no
    experiment stage uses the index.
    """
    started = time.perf_counter()
    if backend_created:
        # The start-up keyword build begins 33 to 41 s after the backend starts,
        # so a reading taken earlier can miss it.
        age = datetime.now(timezone.utc) - datetime.fromisoformat(backend_created.replace("Z", "+00:00"))
        if age.total_seconds() < 75:
            time.sleep(75 - age.total_seconds())
    state = _poll_keyword_state()
    deadline = time.monotonic() + timeout
    # Fail closed: an unknown state is waited out, never read as "not building".
    while (state is None or state.get("building")) and time.monotonic() < deadline:
        time.sleep(5)
        state = _poll_keyword_state()
    c.require(state is not None and not state.get("building"),
              "keyword index state still unknown or building; not releasing the gate")
    waited = round(time.perf_counter() - started, 1)
    # The first read-only search pays the lazy model load and can be answered
    # with a wait-budget status while the backend keeps working; repeat until
    # one completes, and record every attempt.
    attempts = []
    for attempt in range(12):
        attempts.append(_embedding_search("warm up the embedding model"))
        if _search_completed(attempts[-1]):
            break
        time.sleep(5)
    c.require(_search_completed(attempts[-1]), "the read-only embedding search never completed")
    return {"keyword_build_wait_seconds": waited,
            "keyword_index_state_at_gate": state,
            "embedding_search_attempts": attempts,
            "first_embedding_search_seconds": attempts[0]["seconds"],
            "embedding_warm_seconds": round(sum(item["seconds"] for item in attempts), 1)}


def cmd_init(run: str, reps: int, passes: int) -> int:
    target = c.run_dir(run)
    target.mkdir(parents=True, exist_ok=False)
    (target / "logs").mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(c.REPO), *args], capture_output=True, check=True).stdout

    diff = git("diff", "HEAD")
    record = {
        "run": run, "created_utc": c.now(), "prefix": f"hmrs-20261213-final-{run}",
        "git_head": git("rev-parse", "HEAD").decode().strip(),
        "git_branch": git("branch", "--show-current").decode().strip(),
        "git_diff_sha256": c.sha(diff), "git_diff_bytes": len(diff),
        "git_status_short": git("status", "--short").decode("utf-8", "replace").splitlines(),
        "fixture_path": str(c.FIXTURE), "fixture_sha256": c.sha(c.FIXTURE.read_bytes()),
        "protocol_sha256": {rel: c.sha((c.CANON / rel).read_bytes()) for rel in c.PROTOCOL},
        "pipeline_sha256_at_init": c.script_hashes(),
        "model": c.MODEL, "replicates": reps, "filing_passes": passes,
        "python": sys.version.split()[0],
        "note": ("The experiment directory is not tracked by git; the SHA-256 values above "
                 "identify the exact fixture, protocol and pipeline files used by this run."),
    }
    c.require(record["fixture_sha256"] == c.FIXTURE_SHA, "fixture.json is not the frozen fixture")
    c.write_json(target / "run.json", record)
    c.ledger(run, "init", "done", reps=reps, passes=passes)
    print(f"initialised {target} prefix={record['prefix']}")
    return 0


def health_http() -> dict:
    return {"backend_health": http_get("http://127.0.0.1:8770/health", 10),
            "web_root": http_get("http://127.0.0.1:6789/", 20)}


def cmd_preflight(run: str, phase: str) -> int:
    c.check_frozen(run)
    snap: dict = {"phase": phase, "utc": c.now(), "listeners": listeners()}
    if phase != "after":
        snap["http"] = health_http()
    for label, tool, arguments in (("catalog", "kb_list", {"lightweight": True}),
                                   ("project_status", "kb_project_status", {"scope": "runtime"}),
                                   ("backend_status", "backend_status", {})):
        try:
            data, seconds = mcp(tool, arguments, timeout=300)
            if label == "catalog":
                snap[label] = catalog()
            elif label == "project_status":
                snap[label] = {"ok": True, "seconds": seconds, "ready": data.get("ready"),
                               "status": data.get("status"), "services": data.get("services")}
            else:
                health = data.get("backend_health") or {}
                snap[label] = {"ok": True, "seconds": seconds, "status": health.get("status"),
                               "vector": health.get("vector"),
                               "health_keys": sorted(health) if isinstance(health, dict) else None,
                               "keyword_index": data.get("keyword_index", health.get("keyword_index"))}
        except RuntimeError as exc:
            snap[label] = {"ok": False, "error": str(exc)[:200]}
    if phase == "after":
        started = time.perf_counter()
        try:
            created = ((snap["listeners"].get("backend") or {}).get("processes") or [{}])
            snap["warmup"] = wait_warm(created[0].get("created"))
        except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
            snap["warmup"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        # The HTTP health probes follow the readiness gate. Asked during the
        # start-up window they can outlive the probe timeout while the keyword
        # build runs (run r2, 19:01Z), which says nothing about health.
        snap["http"] = health_http()
        snap["http_utc"] = c.now()
        snap["warmup"]["observed_utc"] = c.now()
        try:
            snap["model"] = model_probe()
        except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
            snap["model"] = {"pass": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
        snap["canary"] = canary(run)
        try:
            after = catalog()
            snap["catalog_after_canary"] = {"collections": after["collections"],
                                            "sha256": after["sha256"]}
        except RuntimeError as exc:
            snap["catalog_after_canary"] = {"error": str(exc)[:200]}
        # The canary ends by deleting its collection, which invalidates the
        # keyword index again; it is rebuilt lazily and no experiment stage
        # uses it. Record the state rather than hide it.
        try:
            snap["keyword_index_after_canary"] = _poll_keyword_state()
        except RuntimeError as exc:
            snap["keyword_index_after_canary"] = {"error": str(exc)[:200]}
        health = snap.get("backend_status") or {}
        vector = health.get("vector") if isinstance(health.get("vector"), dict) else {}
        snap["checks"] = {
            "all_ports_listening": {k: bool(v["processes"]) for k, v in snap["listeners"].items()},
            "backend_healthy": snap["http"]["backend_health"].get("status") == 200,
            "web_serving": snap["http"]["web_root"].get("status") == 200,
            "mcp_ready": (snap.get("project_status") or {}).get("ready") is True,
            "vector_ready": vector.get("ready") is True,
            "model_is_qwen_flash": snap["model"].get("pass") is True,
            "warm_before_canary": "error" not in snap["warmup"],
            "canary": snap["canary"]["pass"],
        }
        snap["pass"] = bool(all(snap["checks"]["all_ports_listening"].values())
                            and all(value for key, value in snap["checks"].items()
                                    if key != "all_ports_listening"))
        c.ledger(run, "preflight", "done" if snap["pass"] else "fail", phase=phase,
                 checks=snap["checks"])
    c.write_json(c.run_dir(run) / f"preflight-{phase}.json", snap)
    brief = {k: v for k, v in snap.items() if k not in ("listeners", "canary")}
    print(json.dumps(brief, ensure_ascii=False, indent=1)[:3500])
    if phase == "after":
        print("canary failed steps:", snap["canary"]["failed_steps"], flush=True)
        return 0 if snap["pass"] else 1
    return 0


def run_stage(run: str, stage: str, extra: list[str]) -> int:
    script, python = STAGES[stage]
    tag = "-".join(x.lstrip("-") for x in extra)
    log = c.run_dir(run) / "logs" / f"{stage}{'-' + tag if tag else ''}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    command = [str(python or sys.executable), "-X", "utf8", str(c.HERE / script), "--run", run, *extra]
    environment = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", NO_PROXY="127.0.0.1,localhost")
    with log.open("w", encoding="utf-8", newline="\n") as handle:
        code = subprocess.run(command, cwd=c.HERE, stdout=handle, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, env=environment).returncode
    print(f"{stage} {tag}: exit {code} (log {log.name})", flush=True)
    return code


def cmd_note(run: str, text: str, file: str | None) -> int:
    """Record a manual intervention (for example a code fix during preflight)."""
    diff = subprocess.run(["git", "-C", str(c.REPO), "diff", "HEAD"], capture_output=True,
                          check=True).stdout
    record = c.manifest(run)
    record.setdefault("manual_interventions", []).append(
        {"utc": c.now(), "text": text, "file": file,
         "git_diff_sha256": c.sha(diff), "git_diff_bytes": len(diff)})
    c.write_json(c.run_dir(run) / "run.json", record)
    c.ledger(run, "note", "recorded", text=text, file=file, git_diff_sha256=c.sha(diff))
    print("note recorded")
    return 0


def cmd_all(run: str, reps: int) -> int:
    pre = c.load_json(c.run_dir(run) / "preflight-after.json")
    c.require(pre.get("pass") is True, "preflight-after has not passed")
    order = [("filing", []), ("lifecycle", []), ("bm25", [])]
    order += [(stage, ["--rep", str(rep)]) for rep in range(1, reps + 1)
              for stage in ("retrieval", "ext-arms", "verifier-order", "upper-bound")]
    order.append(("dimension", []))
    order.append(("summarize", []))
    for stage, extra in order:
        code = run_stage(run, stage, extra)
        if code:
            c.ledger(run, "pipeline", "fail", at_stage=stage, extra=extra, exit_code=code)
            print("pipeline stopped at", stage, extra, flush=True)
            return code
    c.ledger(run, "pipeline", "done", reps=reps)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("command", choices=("init", "preflight", "all", "note", *STAGES))
    parser.add_argument("--phase", choices=("before", "after"), default="after")
    parser.add_argument("--reps", type=int, default=2)
    parser.add_argument("--passes", type=int, default=3)
    parser.add_argument("--rep", type=int)
    parser.add_argument("--note", help="text recorded in the ledger by the note command")
    parser.add_argument("--file", help="file touched by the intervention, if any")
    args = parser.parse_args()
    if args.command == "init":
        return cmd_init(args.run, args.reps, args.passes)
    if args.command == "preflight":
        return cmd_preflight(args.run, args.phase)
    if args.command == "note":
        c.require(bool(args.note), "--note text is required")
        return cmd_note(args.run, args.note, args.file)
    if args.command == "all":
        return cmd_all(args.run, args.reps)
    return run_stage(args.run, args.command, ["--rep", str(args.rep)] if args.rep else [])


if __name__ == "__main__":
    raise SystemExit(main())
