# -*- coding: utf-8 -*-
"""In-process background task registry for long-running parse jobs.

A PDF parse (PDF -> Markdown via MinerU OCR) can take minutes. If an MCP
tool awaits it directly, the tool response is blocked for that whole time,
which freezes the calling agent. Instead we hand the coroutine off to this
registry as a fire-and-forget asyncio task and return a ``task_id`` at once;
the agent polls ``parse_task_status(task_id)`` for the outcome.

Scope & lifetime
----------------
Storage is purely in-memory and lives for the lifetime of the MCP server
process (one process per agent session under stdio transport). State does
NOT survive a restart. A hard reference to every live ``asyncio.Task`` is
kept so the event-loop garbage collector never cancels a running parse.

Concurrency
-----------
The server runs a single event loop and all registry access happens on it,
so the plain dict operations here need no locking.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timezone

# Cap on how many *finished* records we retain, to bound memory use.
MAX_COMPLETED = 50
MAX_RUNNING = 20    # cap for running tasks; oldest excess are auto-cancelled
RUNNING_TTL = 7200  # seconds; tasks running longer are considered stale

# task_id -> record dict (one entry per submitted job, running or done)
_records: dict[str, dict] = {}
# task_id -> asyncio.Task. Kept so the GC cannot collect a running task.
_handles: dict[str, asyncio.Task] = {}

# ── Cross-process persistence (P2) ──────────────────────────────────
# The registry above is per-process: every stdio MCP session spawns a fresh
# server process, so a task_id submitted in one session was unresolvable from
# another ("unknown task_id"). We now mirror every record to an append-only
# JSONL file under <root>/storage/ so kb_task_status from ANY process can
# resolve the latest known state. The owning process's in-memory record stays
# authoritative (full result); the persisted copy truncates large results.
_PERSIST_PATH: str | None = None
PERSIST_MAX_BYTES = 5_000_000
PERSIST_RESULT_CAP = 8000


def _persist_path() -> str:
    global _PERSIST_PATH
    if _PERSIST_PATH is None:
        root = os.environ.get("RAG_PROJECT_ROOT") or ""
        if not root:
            d = os.getcwd()
            for _ in range(6):
                if os.path.exists(os.path.join(d, "config.yml")):
                    root = d
                    break
                d = os.path.dirname(d)
            root = root or os.getcwd()
        os.makedirs(os.path.join(root, "storage"), exist_ok=True)
        _PERSIST_PATH = os.path.join(root, "storage", "mcp-task-registry.jsonl")
    return _PERSIST_PATH


def _persist(rec: dict) -> None:
    """Best-effort append of a record snapshot; never raises."""
    try:
        path = _persist_path()
        if os.path.exists(path) and os.path.getsize(path) > PERSIST_MAX_BYTES:
            with open(path, encoding="utf-8") as f:
                lines = f.readlines()[-1000:]
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(lines)
            os.replace(tmp, path)
        view = {k: rec.get(k) for k in
                ("task_id", "kind", "status", "created_at", "finished_at", "error", "meta")}
        view["meta"] = {k: v for k, v in (view["meta"] or {}).items()
                        if isinstance(v, (str, int, float, bool))}
        result = rec.get("result")
        if result is not None:
            blob = json.dumps(result, ensure_ascii=False, default=str)
            view["result"] = result if len(blob) <= PERSIST_RESULT_CAP else {
                "_truncated": True, "preview": blob[:800]}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(view, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


def _lookup_persisted(task_id: str) -> dict | None:
    """Latest persisted record for task_id from any MCP server process."""
    try:
        path = _persist_path()
        if not os.path.exists(path):
            return None
        found = None
        with open(path, encoding="utf-8") as f:
            for line in f:
                if task_id not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("task_id") == task_id:
                    found = obj
        if found is None:
            return None
        found["_cross_process"] = True
        return found
    except Exception:
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return uuid.uuid4().hex[:12]



def running_count() -> int:
    """Number of task records currently in the ``running`` state."""
    return sum(1 for r in _records.values() if r["status"] == "running")


def _reap_stale() -> None:
    """Cancel running tasks that exceed the cap or have timed out."""
    import time
    now = time.monotonic()
    for tid, r in list(_records.items()):
        if r["status"] != "running": continue
        if now - r["started_monotonic"] > RUNNING_TTL:
            handle = _handles.pop(tid, None)
            if handle and not handle.done(): handle.cancel()
            r["status"] = "error"
            r["error"] = f"task timed out after {RUNNING_TTL}s"
            r["finished_at"] = _now_iso()
    running = [(tid, r) for tid, r in _records.items() if r["status"] == "running"]
    if len(running) > MAX_RUNNING:
        running.sort(key=lambda x: x[1]["started_monotonic"])
        for tid, r in running[:len(running) - MAX_RUNNING]:
            handle = _handles.pop(tid, None)
            if handle and not handle.done(): handle.cancel()
            r["status"] = "error"
            r["error"] = "cancelled: too many concurrent tasks"
            r["finished_at"] = _now_iso()

def submit(coro, kind: str, meta: dict | None = None) -> str:
    """Schedule *coro* on the running loop and return its task id instantly.

    Must be called from within a running event loop (i.e. inside an async
    MCP tool). The coroutine's return value is stored on the record under
    ``result``; any exception is captured into ``error``.

    ``coro`` may be a coroutine object (existing callers) or a callable
    factory ``(task_id) -> coroutine`` — factories receive the task id so
    the runner can report intermediate ``progress`` via :func:`update_progress`.
    """
    task_id = _new_id()
    record = {
        "task_id": task_id,
        "kind": kind,          # parse_pdf | parse_pdf_batch | parse_pdf_to_kb | soul_*
        "status": "running",   # running | done | error
        "created_at": _now_iso(),
        "started_monotonic": time.monotonic(),
        "meta": meta or {},
        "progress": None,
        "result": None,
        "error": None,
    }
    _records[task_id] = record

    async def _runner():
        try:
            target = coro(task_id) if not asyncio.iscoroutine(coro) else coro
            record["result"] = await target
            record["status"] = "done"
        except Exception as e:  # surface any failure to the caller, never raise
            record["error"] = f"{type(e).__name__}: {e}"
            record["status"] = "error"
        finally:
            record["finished_at"] = _now_iso()
            _handles.pop(task_id, None)
            _reap_completed()
            _persist(record)

    _handles[task_id] = asyncio.create_task(_runner())
    _reap_stale()
    _persist(record)
    return task_id


def update_progress(task_id: str, progress: dict) -> None:
    """Running-task progress report (visible via public_view)."""
    rec = _records.get(task_id)
    if rec and rec["status"] == "running":
        rec["progress"] = progress


def update_meta(task_id: str, meta_patch: dict) -> None:
    """Merge fields into a task's meta (P1-3: e.g. backend_task_id so callers
    can poll the backend directly and survive MCP process restarts)."""
    rec = _records.get(task_id)
    if rec:
        rec["meta"] = {**(rec.get("meta") or {}), **meta_patch}


def get(task_id: str) -> dict | None:
    """Return the raw record for *task_id*, or ``None`` if unknown.

    Falls back to the persisted JSONL mirror so task ids submitted by OTHER
    MCP server processes (each stdio session spawns its own) still resolve.
    """
    rec = _records.get(task_id)
    if rec is not None:
        return rec
    return _lookup_persisted(task_id)


def public_view(rec: dict | None) -> dict | None:
    """Project a record into a response-safe view (drops the internal clock)."""
    if rec is None:
        return None
    out = {
        "task_id": rec["task_id"],
        "kind": rec["kind"],
        "status": rec["status"],
        "created_at": rec["created_at"],
    }
    # P1-3: expose the backend task id so callers can poll the backend
    # directly (kb-mcp task ids are process-local and do not survive restarts)
    backend_tid = (rec.get("meta") or {}).get("backend_task_id")
    if backend_tid:
        out["backend_task_id"] = backend_tid
    if rec["status"] == "running":
        started = rec.get("started_monotonic")
        if started is not None:
            out["elapsed_seconds"] = round(time.monotonic() - started, 1)
        elif rec.get("created_at"):
            # cross-process record: no monotonic clock — derive from wall clock
            try:
                from datetime import datetime
                created = datetime.fromisoformat(rec["created_at"])
                out["elapsed_seconds"] = round(
                    max(0.0, (datetime.now(timezone.utc) - created).total_seconds()), 1)
            except Exception:
                pass
    if rec.get("progress"):
        out["progress"] = rec["progress"]
    if rec.get("finished_at"):
        out["finished_at"] = rec["finished_at"]
    if rec.get("_cross_process"):
        out["cross_process"] = True
    if rec["status"] in ("done", "error"):
        out["result"] = rec["result"] if rec["status"] == "done" else None
        out["error"] = rec.get("error")
    return out


def list_views(status: str = "") -> list[dict]:
    """Return public views for all tasks, optionally filtered by status."""
    views = [public_view(r) for r in _records.values()]
    if status:
        views = [v for v in views if v and v["status"] == status]
    return sorted([v for v in views if v], key=lambda v: v["created_at"])


def _reap_completed() -> None:
    """Drop the oldest finished records once we exceed MAX_COMPLETED."""
    done = [tid for tid, r in _records.items() if r["status"] in ("done", "error")]
    if len(done) <= MAX_COMPLETED:
        return
    done.sort(key=lambda tid: _records[tid].get("finished_at", ""))
    for tid in done[: len(done) - MAX_COMPLETED]:
        _records.pop(tid, None)
