# -*- coding: utf-8 -*-
"""
kb-mcp MCP Server
=================
Thin MCP tool layer over kb_client.KbClient.

This server defines MCP tools. Each tool is a one-liner that
delegates to the matching KbClient method. All HTTP logic lives in
kb_client/client.py ??this file contains zero HTTP code.

Long-running parse jobs (parse_doc / parse_doc_batch)
are NON-BLOCKING: they hand the slow work to an in-process background
task (task_registry) and return a task_id immediately. Poll results with
parse_task_status(task_id).

Run:
  python server.py            # stdio mode (for Agent harness)
  python server.py --http     # SSE mode
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from kb_client import KbClient

import task_registry

# 自动索引并发上限（默认 1 = 串行）。批量保存会为每个文件各起一个索引任务，
# 全部并发会压垮 backend 的单例 chroma 客户端；需要更高并发时用环境变量覆盖。
_AUTO_INDEX_CONCURRENCY = max(1, int(os.environ.get("MCP_AUTO_INDEX_CONCURRENCY", "1")))
_AUTO_INDEX_SEM = asyncio.Semaphore(_AUTO_INDEX_CONCURRENCY)
import project_manager

mcp = FastMCP("kb-mcp")

# Singleton client (shared across all tool calls for connection pooling)
_kb: KbClient | None = None


def _client() -> KbClient:
    global _kb
    if _kb is None:
        import config
        _kb = KbClient(
            web_url=config.WEB_URL,
            backend_url=config.BACKEND_URL
        )
    return _kb


# ---------- cross-process file locks (multi-harness resource guard) ----------
# Every harness session spawns its OWN kb-mcp instance (stdio transport). Two
# things must therefore be guarded ACROSS instances, not just in-process:
#   1. service auto-launch — concurrent spawns racing "backend is down" each
#      start a backend; the loser cannot bind the port and drifts (measured
#      2026-09-28: duplicate backends on :8765 + :8771);
#   2. the Laya judge — each judge spawns a GPU torch subprocess (~1-2 GB
#      commit); N instances × parallel judges re-create the commit-exhaustion
#      WinError 1455 fail-closed seen the same day.

def _lock_path(name: str) -> Path:
    return Path(__file__).resolve().parent / name


def _acquire_file_lock(path: Path, stale_s: float, poll_s: float = 1.0,
                       wait_s: float = 0.0) -> bool:
    """Try to create-and-hold an O_EXCL lock file; poll up to wait_s seconds.

    A lock older than ``stale_s`` is considered abandoned (crashed holder) and
    stolen. Returns True when THIS process holds the lock.
    """
    deadline = time.time() + wait_s
    while True:
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time():.0f}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
                if age > stale_s:  # abandoned lock — steal it
                    path.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
        except OSError:
            return False
        if time.time() >= deadline:
            return False
        time.sleep(poll_s)


def _release_file_lock(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _j(data) -> str:
    """Serialize to compact JSON string."""
    return json.dumps(data, ensure_ascii=False)


def _is_http_timeout(result: object) -> bool:
    """Recognize the timeout contract returned by KbClient or an HTTP 504."""
    return (isinstance(result, dict) and not result.get("success") and
            (result.get("error_kind") == "timeout" or
             result.get("status") in (504, "504")))


def _require_kb(kb_id: str) -> str | None:
    """MCP tool input validation: return error JSON if kb_id is empty, None otherwise.

    Prevents empty kb_id from producing double-slash URLs (/api/.../{empty}//...)
    that result in opaque HTTP 404 errors for the calling agent.
    """
    if not kb_id or not kb_id.strip():
        return _j({"success": False, "error": "kb_id is required and cannot be empty", "status": 400})
    return None


def _require_param(name: str, value: str) -> str | None:
    """MCP tool input validation: return error JSON if value is empty, None otherwise."""
    if not value or not value.strip():
        return _j({"success": False, "error": f"{name} is required and cannot be empty", "status": 400})
    return None


async def _auto_index_doc(kb_id: str, doc_path: str) -> dict:
    """Index in the background and let the registry record the actual outcome."""
    # 并发上限：批量保存会为每个文件各起一个索引任务，全部并发打到 backend 的
    # 单例 chroma 客户端上。实测 5 个并发索引把 backend 打入单核空转、25 分钟
    # 无写入、全部向量调用超时。串行化后单次批量入库不再压垮向量通道。
    async with _AUTO_INDEX_SEM:
        result = await _client().index_document(kb_id, doc_path)
    if not isinstance(result, dict) or result.get("success") is not True:
        raise RuntimeError(f"index request failed: {_j(result)}")
    # The backend currently returns success=True even if the vector service is
    # unavailable, throws, or produces no chunks. Do not call that indexed.
    vector = result.get("vector_index")
    if (not isinstance(vector, dict) or not vector.get("collection") or
            not isinstance(vector.get("total_chunks"), int) or
            isinstance(vector.get("total_chunks"), bool) or vector["total_chunks"] < 1):
        raise RuntimeError(f"index request did not confirm vector chunks: {_j(result)}")
    return result


# An auto-index task is "running" from the moment it is submitted, even while
# it waits for _AUTO_INDEX_SEM, and task_registry cancels the oldest tasks
# beyond MAX_RUNNING. A batch of quick creates therefore lost the indexing of
# its earliest documents while every create call reported success (measured
# 2026-12-13: 24 documents created in two seconds; the first tasks ended as
# "cancelled: too many concurrent tasks" with result null). Wait for a free
# slot before submitting: the create call then carries the queue.
_AUTO_INDEX_SUBMIT_WAIT = 120.0


async def _submit_auto_index(coro, meta: dict) -> str:
    """Submit an auto-index task once the registry has room to keep it."""
    deadline = time.monotonic() + _AUTO_INDEX_SUBMIT_WAIT
    while task_registry.running_count() >= task_registry.MAX_RUNNING - 1:
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.1)
    return task_registry.submit(coro, kind="auto-index", meta=meta)


async def _auto_index_saved(parent_id: str, result: object) -> object:
    """Fire-and-forget: background-index every file a save_parsed call wrote.

    kb_doc_create auto-indexes; until 2026-11-03 kb_doc_save_parsed did NOT,
    so any caller that skipped the manual kb_index_document step left the
    document "saved but invisible" to the vector lane (measured: 0 hits
    pre-index). This closes that gap at the mechanism level. Graph indexing
    stays at organize stage (kb_graph_build), matching backend skip_graph=True.
    """
    if not isinstance(result, dict):
        return result

    def path_key(path: str) -> str:
        return path.replace("\\", "/")

    # The top-level files list also includes partially written files from
    # failed items. If item receipts are present, they are authoritative.
    if "items" in result:
        items = result["items"]
        if not isinstance(items, list):
            return result
        files = []
        excluded = set()
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("files"), list):
                continue
            for f in item["files"]:
                if not isinstance(f, dict):
                    continue
                path = f.get("path")
                if not isinstance(path, str) or not path.strip():
                    continue
                if item.get("success") is not True:
                    # Web reports an untouched ordinary duplicate as a failed
                    # item with deduped=True. It did not modify this path, so
                    # it must not veto a successful write in the same batch.
                    # Non-deduped failed files may be incomplete writes.
                    if item.get("success") is not False or f.get("deduped") is not True:
                        excluded.add(path_key(path))
                elif not f.get("deduped"):
                    files.append(f)
    elif result.get("success") is True and isinstance(result.get("files"), list):
        # Older web versions only return a top-level success and files list.
        files = result["files"]
        excluded = {path_key(f["path"]) for f in files
                    if isinstance(f, dict) and f.get("deduped") and
                    isinstance(f.get("path"), str)}
    else:
        return result

    existing = result.get("_auto_index")
    indexed = list(existing.get("documents", [])) if isinstance(existing, dict) and isinstance(existing.get("documents"), list) else []
    seen = {path_key(entry["path"]) for entry in indexed
            if isinstance(entry, dict) and isinstance(entry.get("path"), str)}
    for f in files:
        doc_path = f.get("path") if isinstance(f, dict) else None
        if not isinstance(doc_path, str) or not doc_path.strip() or f.get("deduped"):
            continue
        key = path_key(doc_path)
        if key in seen or key in excluded:
            continue
        task_id = await _submit_auto_index(
            lambda _task_id, _parent=parent_id, _path=doc_path: _auto_index_doc(_parent, _path),
            meta={"kb_id": parent_id, "doc_path": doc_path, "action": "save_parsed"},
        )
        seen.add(key)
        indexed.append({"path": doc_path, "task_id": task_id})
    if indexed:
        result["_auto_index"] = {
            "triggered": True,
            "documents": indexed,
            "note": ("Background vector indexing started; poll kb_task_status per "
                     "task_id, then verify (A6-V: collection == kb_<uuid>, chunks >= 1, "
                     "vector search hits). Graph via kb_graph_build at organize stage."),
        }
    return result

async def _resolve_doc_full_path(client, kb_id: str, doc_path: str) -> str:
    """Resolve a bare filename to its stored full relative path BEFORE deletion.

    Graph nodes are keyed by the full path; passing only a basename to
    graph_delete_document matches nothing and leaves an orphan node
    (measured 2026-12-12: delete removed file+vectors but kb_graph_document
    still returned found=true).
    """
    if not doc_path or "/" in doc_path or "\\" in doc_path:
        return doc_path
    try:
        data = await client.kb_get_documents(kb_id)
    except Exception:
        return doc_path
    docs = data.get("documents") if isinstance(data, dict) else None
    for d in docs or []:
        if not isinstance(d, dict):
            continue
        p = str(d.get("path") or "")
        if d.get("name") == doc_path or p.replace("\\", "/").rsplit("/", 1)[-1] == doc_path:
            return p
    return doc_path


async def _auto_unindex_doc(kb_id: str, doc_path: str) -> None:
    """Fire-and-forget: clean graph + vectors for a deleted document.

    Runs in background; silently catches errors so cleanup failure
    never blocks the delete response."""
    try:
        await _client().delete_document_vectors(kb_id, doc_path)
    except Exception as exc:
        print(f"[auto-unindex] WARNING: vector cleanup failed for {kb_id}/{doc_path}: {exc}", file=sys.stderr)
    try:
        await _client().graph_delete_document(doc_path)
    except Exception as exc:
        print(f"[auto-unindex] WARNING: graph cleanup failed for {kb_id}/{doc_path}: {exc}", file=sys.stderr)

async def _auto_unindex_kb(kb_id: str) -> None:
    """Fire-and-forget: clean graph + vectors for a deleted KB.

    Runs in background; silently catches errors so cleanup failure
    never blocks the delete response."""
    try:
        await _client().delete_kb_vectors(kb_id)
    except Exception as exc:
        print(f"[auto-unindex] WARNING: vector cleanup failed for KB {kb_id}: {exc}", file=sys.stderr)
    try:
        await _client().graph_delete_kb(kb_id)
    except Exception as exc:
        print(f"[auto-unindex] WARNING: graph cleanup failed for KB {kb_id}: {exc}", file=sys.stderr)


def _norm(s: str) -> str:
    return (s or "").replace("\\", "/").strip().lower()


async def _resolve_kb_aliases(client, kb_id: str) -> set[str]:
    """Resolve a kb_id to the set of all its identifiers (UUID, path, name).

    The backend's experience search returns hits keyed by ``kb_path``, but
    callers may pass any of UUID/path/name as ``kb_id``. Returning all forms
    lets the scope filter match regardless of which form the caller used.
    Falls back to just the normalised kb_id if the catalog fetch fails.
    """
    aliases = {_norm(kb_id)}
    try:
        # Allow tests to inject a precomputed catalog via attribute hook.
        catalog = getattr(client, "_kb_aliases", None)
        if catalog is None:
            data = await client.kb_list()
            catalog = data.get("knowledgeBases", []) if isinstance(data, dict) else []
        for kb in catalog:
            ids = [kb.get("kbId"), kb.get("kb_id"), kb.get("id"), kb.get("path"), kb.get("name")]
            if _norm(kb_id) in {_norm(x) for x in ids if x}:
                for x in ids:
                    if x:
                        aliases.add(_norm(x))
                break
    except Exception:
        pass
    return aliases


# _kb_exists TTL cache: every search with a kb_id used to re-fetch the FULL
# catalog (+ sometimes the whole FS tree) just to validate one id — 1-2 backend
# round trips of pure overhead per call. 60 s TTL; invalidated by kb CRUD.
_KB_EXISTS_TTL = 60.0
_KB_EXISTS_NEG_TTL = 5.0  # transient web flaps must not pin "not found" for a minute
_kb_exists_cache: dict[str, tuple[float, bool]] = {}

# ---- Catalog tool-return budget (hidden retrieval dependency, measured 2026-10-12) ----
# Engines cap MCP tool results; oversized returns are persisted to disk with only a
# 2KB preview passed to the model — the model then "sees" 2-3 docs of a 131-doc shelf
# and false-refuses while the gold entry sat in the unsent tail (B×cm1,
# review/retrieval-e2e-20261012/REPORT.md 发现1). Every catalog-shaped return is
# therefore budget-guarded and paginated server-side: a response over the budget can
# never reach the engine, no matter what the caller asked for.
KB_TOOL_RETURN_BUDGET = max(4000, int(os.environ.get("KB_TOOL_RETURN_BUDGET", "28000")))  # chars
KB_DOC_PAGE_SIZE = max(1, int(os.environ.get("KB_DOC_PAGE_SIZE", "40")))
KB_ROOT_SENTINEL = "__root__"  # kb_list(parent_id="__root__") → top-level KBs only


def _doc_group_key(doc_path: str) -> str:
    """First-level shelf partition: the `prefix__` in a filename (nlp__2310.10981__… → nlp),
    falling back to the first directory segment under the KB, else "(flat)"."""
    p = (doc_path or "").replace("\\", "/")
    name = p.rsplit("/", 1)[-1]
    stem = re.sub(r"\.(md|markdown|txt)$", "", name, flags=re.IGNORECASE)
    if "__" in stem:
        return stem.split("__", 1)[0]
    parts = p.split("/")
    return parts[1] if len(parts) > 2 else "(flat)"


def _page_slice(entries: list, page: int, page_size: int) -> tuple[list, dict]:
    total = len(entries)
    page_count = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, page_count))
    start = (page - 1) * page_size
    meta = {"total": total, "page": page, "page_count": page_count,
            "page_size": page_size, "has_more": page < page_count}
    return entries[start:start + page_size], meta


def _budget_page_size(entries: list, requested: int) -> int:
    """Clamp page_size so one page serializes under the tool budget (per-entry estimate)."""
    if not entries:
        return max(1, requested)
    per = max(1, len(_j(entries[:8])) // min(8, len(entries)))
    safe = max(1, (KB_TOOL_RETURN_BUDGET * 9 // 10) // per)
    return max(1, min(requested, safe))


def _kb_exists_cache_clear() -> None:
    _kb_exists_cache.clear()


async def _kb_exists(client, kb_id: str) -> bool:
    """Check if a kb_id (UUID or path) corresponds to a known KB (root or sub)."""
    if not kb_id or not kb_id.strip():
        return False
    kb_id_norm = _norm(kb_id)
    cached = _kb_exists_cache.get(kb_id_norm)
    if cached:
        age = time.time() - cached[0]
        if cached[1] and age < _KB_EXISTS_TTL:
            return True
        if not cached[1] and age < _KB_EXISTS_NEG_TTL:
            return False
    found = await _kb_exists_uncached(client, kb_id_norm)
    _kb_exists_cache[kb_id_norm] = (time.time(), found)
    return found


async def _kb_exists_uncached(client, kb_id_norm: str) -> bool:
    try:
        data = await client.kb_list()
        if isinstance(data, dict):
            for kb in data.get("knowledgeBases", []):
                if (_norm(kb.get("kbId", "")) == kb_id_norm or
                    _norm(kb.get("id", "")) == kb_id_norm or
                    _norm(kb.get("path", "")) == kb_id_norm or
                    _norm(kb.get("name", "")) == kb_id_norm):
                    return True
        tree = await client.fs_get_tree()
        def _find_in_tree(nodes):
            if not isinstance(nodes, list):
                return False
            for n in nodes:
                if not isinstance(n, dict):
                    continue
                if n.get("isKnowledgeBase") or n.get("is_knowledge_base"):
                    nid = n.get("id") or n.get("node_id", "")
                    npath = n.get("path") or n.get("name", "")
                    if (_norm(nid) == kb_id_norm or
                        _norm(npath) == kb_id_norm or
                        _norm(n.get("name", "")) == kb_id_norm):
                        return True
                if _find_in_tree(n.get("children", [])):
                    return True
            return False
        tree_list = tree if isinstance(tree, list) else ([tree] if isinstance(tree, dict) else [])
        if _find_in_tree(tree_list):
            return True
    except Exception:
        pass
    return False


def _matches_any_alias(exp: dict, aliases: set[str]) -> bool:
    """True if the experience's kb_id/kb_path matches any alias."""
    for field in ("kb_id", "kb_path", "kb_name"):
        if _norm(exp.get(field, "")) in aliases:
            return True
    return False


def _exists(file_path: str) -> bool:
    from pathlib import Path
    return bool(file_path) and Path(file_path).exists()


def _running_payload(task_id: str, kind: str, detail: dict | None = None,
                     message: str = "parsing task is running; call parse_task_status to get the result") -> str:
    """Immediate 'task is running' reply returned for non-blocking tools."""
    payload = {
        "success": True,
        "status": "running",
        "message": message,
        "task_id": task_id,
        "kind": kind,
    }
    if detail:
        payload.update(detail)
    return _j(payload)


# ────────────────────────────────────────────────────────────────
# NOTE: All MCP tools are ATOMIC operations.
# Each tool does ONE thing only. Complex workflows (parse → upload → index)
# are orchestrated by skills, NOT by the API layer.
# ────────────────────────────────────────────────────────────────


# ============================================================
# HEALTH
# ============================================================

async def health_check() -> str:
    """Combined health check for backend, web, and MinerU services.

    Returns {backend, web, mineru, all_ok} as a JSON string.
    Convenience wrapper for the E2E test and internal diagnostics;
    agents should use the backend_status MCP tool instead.
    """
    return _j(await _client().health_check())

# ============================================================
# KNOWLEDGE BASE MANAGEMENT (CRUD)
# ============================================================

def _dedup_by_kb_id(entries: list) -> list:
    """按 kb_id 去重，保留首次出现的条目（保持原有顺序）。"""
    seen: set[str] = set()
    out = []
    for e in entries:
        if not isinstance(e, dict):
            out.append(e)
            continue
        key = str(e.get("kb_id") or e.get("kbId") or e.get("path") or "")
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append(e)
    return out


@mcp.tool()
async def kb_list(lightweight: bool = False, parent_id: str = "") -> str:
    """List knowledge bases with id, name, description, and document count.

    Set lightweight=True for a minimal catalog [{kb_id, name, description, doc_count, path, parent_id}]
    that keeps agent context clean (no file_size/tags/vector_index metadata).
    Default lightweight=False returns the full backend response enriched with sub-KBs.

    parent_id — ONE-LEVEL navigation filter (逐级下钻; ladder discipline):
      "" (default)  → whole catalog: roots + sub-KBs, every entry carries parent_id;
      "__root__"    → only TOP-LEVEL KBs — judge these descriptions first;
      "<kb_id>"     → only the DIRECT children of that KB (its sub-KBs, one level).
    Ladder: kb_list(parent_id="__root__") → pick candidate KB by description →
    if it has sub-KBs, judge ONLY the sub-KB level (kb_list(parent_id=<kb_id>)) and
    descend level by level; never list documents of a parent that still has
    unvisited sub-KBs. Leaf shelves go to kb_get_documents(view="groups" first)."""
    client = _client()
    data = await client.kb_list()
    top_kbs = (data.get("knowledgeBases", []) if isinstance(data, dict) else [])

    def _pid(e: dict) -> str:
        v = e.get("parent_id") or e.get("parentId") or ""
        return v if isinstance(v, str) else str(v or "")

    # Fetch sub-KBs from the full tree (kb_list alone returns only root KBs)
    sub_kbs = []
    try:
        tree = await client.fs_get_tree()
        def _collect_kb_nodes(nodes):
            if not isinstance(nodes, list):
                return
            for n in nodes:
                if not isinstance(n, dict):
                    continue
                if n.get("isKnowledgeBase") or n.get("is_knowledge_base"):
                    nid = n.get("id") or n.get("node_id")
                    par_id = n.get("parentId") or n.get("parent_id") or ""
                    if nid and par_id:
                        sub_kbs.append({
                            "kbId": nid,
                            "path": n.get("path") or n.get("name", ""),
                            "name": n.get("name") or n.get("path", ""),
                            "description": n.get("description") or n.get("desc") or "",
                            "documentCount": n.get("documentCount") or n.get("doc_count") or n.get("document_count") or 0,
                            "parentId": par_id,
                        })
                _collect_kb_nodes(n.get("children", []))
        tree_list = tree if isinstance(tree, list) else ([tree] if isinstance(tree, dict) else [])
        _collect_kb_nodes(tree_list)
    except Exception:
        pass

    if lightweight:
        if not isinstance(data, dict) or not data.get("success"):
            return _j(data)
        catalog = [{
            "kb_id": kb.get("kbId") or kb.get("path"),
            "name": kb.get("name") or kb.get("path"),
            "description": kb.get("description", ""),
            "doc_count": kb.get("documentCount", 0),
            "path": kb.get("path", ""),
            "parent_id": kb.get("parentId", ""),
        } for kb in top_kbs]
        for skb in sub_kbs:
            catalog.append({
                "kb_id": skb["kbId"],
                "name": skb["name"],
                "description": skb.get("description", ""),
                "doc_count": skb.get("documentCount", 0),
                "path": skb.get("path", ""),
                "parent_id": skb.get("parentId", ""),
            })
        # 顶层目录与树节点两条来源会重复收录同一个 KB（实测 10 个库各出现两次），
        # 按 kb_id 去重，避免逐级检索把同一个书架当成两个候选。
        catalog = _dedup_by_kb_id(catalog)
        if parent_id:
            want_root = parent_id == KB_ROOT_SENTINEL
            catalog = [kb for kb in catalog
                       if (_pid(kb) == "" if want_root else _pid(kb) == parent_id)]
        return _j({"success": True, "count": len(catalog),
                   "parent_filter": parent_id or "all", "catalog": catalog})

    if isinstance(data, dict) and "knowledgeBases" in data:
        for skb in sub_kbs:
            data["knowledgeBases"].append(skb)
        data["knowledgeBases"] = _dedup_by_kb_id(data["knowledgeBases"])
        if parent_id:
            want_root = parent_id == KB_ROOT_SENTINEL
            data["knowledgeBases"] = [kb for kb in data["knowledgeBases"]
                                      if (_pid(kb) == "" if want_root else _pid(kb) == parent_id)]
        data["count"] = len(data["knowledgeBases"])
    return _j(data)


@mcp.tool()
async def kb_create(name: str, description: str = "", parent_id: str = "") -> str:
    """Create a new knowledge base. parent_id is an optional tree folder UUID for nesting (omit for root). Returns knowledgeBase with id (UUID) and path -- both work as kb_id in other tools."""
    result = await _client().kb_create(name, description, parent_id)
    _kb_exists_cache_clear()
    return _j(result)


@mcp.tool()
async def kb_update(kb_id: str, name: str = "", description: str = "") -> str:
    """Update a knowledge base's name and/or description. kb_id accepts path or UUID."""
    if (err := _require_kb(kb_id)): return err
    result = await _client().kb_update(kb_id, name, description)
    _kb_exists_cache_clear()
    return _j(result)


@mcp.tool()
async def kb_delete(kb_id: str) -> str:
    """Delete an entire knowledge base and all its contents (irreversible). kb_id accepts either the path string or the UUID returned by kb_create."""
    if (err := _require_kb(kb_id)): return err
    result = await _client().kb_delete(kb_id)
    _kb_exists_cache_clear()
    # Fire-and-forget: clean up graph + vectors
    asyncio.create_task(_auto_unindex_kb(kb_id))
    return _j(result)


@mcp.tool()
async def kb_search(query: str, top_k: int = 10, kb_id: str = "") -> str:
    """Search KB metadata by keyword across ALL knowledge bases. Scans only document
    name and description (NOT the full document body or path). Returns ranked hits
    with scores where name match > description match.

    USE CASE: quick metadata lookup when you already have a specific doc name in
    mind and want to find which KB it lives in. For semantic content retrieval,
    prefer kb_search_vector or kb_search_two_stage.

    This is NOT a full-text content search. It does NOT read document bodies."""
    if not query.strip():
        return _j({"success": False, "error": "query must not be empty"})
    return _j(await _client().kb_search(query, top_k, kb_id))


@mcp.tool()
async def kb_get_documents(kb_id: str, lightweight: bool = False, view: str = "docs",
                           group: str = "", page: int = 0, page_size: int = 0,
                           revision: str = "", cursor: str = "") -> str:
    """List documents inside a knowledge base — PAGINATED and budget-guarded. kb_id accepts path or UUID.

    Ladder discipline (逐级检索): never request a whole large shelf in one call. Engines
    truncate oversized tool returns to a 2KB preview — measured: a 131-doc shelf returned
    74.9KB, the model saw only the first 2-3 docs and false-refused while the answer sat
    in the unsent tail. This server hard-caps every return at the tool budget regardless
    of the caller's arguments, so an oversized catalog can never reach the engine again.

    ONE call at a parent KB shows BOTH levels: its sub-KBs appear as container entries
    (entry_type="sub_kb", carrying the SUB-KB's own description) alongside its direct
    documents. Navigate into a sub-KB via kb_list(parent_id=<sub_kb_id>) or
    kb_get_documents(kb_id=<sub_kb_id>) — container entries have no doc_id and cannot
    be read as documents.

    - view="groups": return the shelf MAP first — first-level topic groups with counts
      (derived from the `prefix__` in filenames, e.g. nlp__2310.10981__… → "nlp"). Tiny
      response; START HERE when the shelf is bigger than one page, then drill into the
      most promising group only.
    - view="docs" (default): the document catalog. lightweight=True keeps it minimal
      [{doc_id, file_id, doc_path, name, description}] (recommended for agents).
    - group=<name>: only documents of that group (as reported by view="groups").
    - page/page_size: 1-based paging, page_size default 40. page=0 = auto: shelves that
      fit the budget return whole (backward compatible) with has_more=false; oversized
      shelves are AUTOMATICALLY cut to page 1 + truncated="budget_guard" — keep calling
      with page=2,3,… until has_more=false. Full literal coverage of a big shelf belongs
      to machine-side scanners (enumerate_scan), not to agent context."""
    if (err := _require_kb(kb_id)): return err
    client = _client()
    if not await _kb_exists(client, kb_id):
        return _j({"success": False, "error": f"knowledge base not found: {kb_id}"})
    data = await client.kb_get_documents(kb_id)
    if not isinstance(data, dict) or not data.get("success"):
        return _j(data)
    raw_docs = data.get("documents", [])
    if lightweight:
        entries = [{
            "doc_id": d.get("id") or d.get("file_id") or d.get("doc_id"),
            "file_id": d.get("file_id") or d.get("id") or d.get("doc_id"),
            "doc_path": d.get("path"),
            "name": d.get("name"),
            "description": d.get("description", ""),
        } for d in raw_docs]
        # Sub-KB container entries (no doc/file id, extensionless path) carry the
        # SUB-KB's own description — tag them so agents navigate instead of reading.
        for e in entries:
            if not e["doc_id"] and not e["file_id"]:
                e["entry_type"] = "sub_kb"
    else:
        entries = raw_docs

    def _path_of(e):
        return e.get("doc_path") or e.get("path") or ""

    if view == "groups":
        counts: dict[str, int] = {}
        for e in entries:
            if e.get("entry_type") == "sub_kb":
                continue  # containers are navigation, not documents
            g = _doc_group_key(_path_of(e))
            counts[g] = counts.get(g, 0) + 1
        groups = [{"group": g, "count": c}
                  for g, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        return _j({"success": True, "kb_id": kb_id, "view": "groups",
                   "total_docs": len(entries), "group_count": len(groups),
                   "groups": groups,
                   "note": "drill down with view='docs' + group='<name>'; page through with page=k"})

    if group:
        entries = [e for e in entries if _doc_group_key(_path_of(e)) == group]

    # 稳定排序 + revision：分页期间若有并发写（增删/改名），旧实现按 YAML 顺序
    # 切片会整页移位，导致漏项/重复。按 doc_id（回退 path）排序后，page 切片
    # 至少不随插入顺序漂移；revision 变化时显式提示调用方重走。
    def _doc_key(e):
        return str(e.get("doc_id") or e.get("file_id") or _path_of(e) or "")

    entries.sort(key=_doc_key)
    digest = hashlib.sha256()
    for e in entries:
        digest.update(_doc_key(e).encode("utf-8", "replace"))
        digest.update(b"\x00")
        digest.update(_path_of(e).encode("utf-8", "replace"))
        digest.update(b"\x01")
    revision_now = digest.hexdigest()[:12]
    revision_changed = bool(revision) and revision != revision_now

    requested_size = page_size if page_size and page_size > 0 else KB_DOC_PAGE_SIZE
    requested_size = max(1, min(requested_size, 200))
    safe_size = _budget_page_size(entries, requested_size)
    # 预算守卫把页大小调小时必须显式告知调用方，否则调用方会以为拿到了完整页。
    clamped = safe_size < requested_size

    if page >= 1:
        if cursor:
            # 游标分页：从 cursor（上一页最后一个 doc_id）之后继续，避免并发
            # 写入导致 page 切片整体移位。
            start = next((i + 1 for i, e in enumerate(entries) if _doc_key(e) == cursor), None)
            if start is None:
                return _j({"success": False, "error": "cursor_not_found",
                           "detail": f"cursor={cursor!r} is not in the current revision",
                           "revision": revision_now})
            chunk = entries[start:start + safe_size]
            meta = {"total": len(entries), "page": 0, "page_count": 0,
                    "page_size": safe_size,
                    "has_more": start + safe_size < len(entries),
                    "next_cursor": _doc_key(chunk[-1]) if chunk else cursor}
        else:
            chunk, meta = _page_slice(entries, page, safe_size)
        payload = {"success": True, "kb_id": kb_id, "view": "docs",
                   "count": len(chunk), "catalog": chunk,
                   "revision": revision_now, **meta}
        if revision_changed:
            payload["revision_changed"] = True
            payload["hint"] = "shelf changed since the traversal started; restart from page 1 or use cursor"
        if clamped:
            payload["truncated"] = "budget_guard"
            payload["requested_page_size"] = requested_size
        return _j(payload)

    whole = _j({"success": True, "kb_id": kb_id, "view": "docs",
                "count": len(entries), "catalog": entries})
    if len(whole) <= KB_TOOL_RETURN_BUDGET:
        return _j({"success": True, "kb_id": kb_id, "view": "docs",
                   "count": len(entries), "catalog": entries,
                   "total": len(entries), "page": 1, "page_count": 1,
                   "page_size": len(entries) or 1, "has_more": False,
                   "revision": revision_now})
    chunk, meta = _page_slice(entries, 1, safe_size)
    return _j({"success": True, "kb_id": kb_id, "view": "docs",
               "count": len(chunk), "catalog": chunk,
               "truncated": "budget_guard",
               "requested_page_size": requested_size,
               "revision": revision_now,
               "note": (f"shelf catalog ({len(entries)} docs) exceeds the engine tool-return "
                        f"budget — this is page 1/{meta['page_count']}. Continue with page=2,… "
                        f"until has_more=false, drill into view='groups' + group='<name>', or "
                        f"pre-scan descriptions with kb_search instead of reading every page."),
               **meta})


# ============================================================
# DOCUMENT MANAGEMENT (CRUD)
# ============================================================

@mcp.tool()
async def kb_doc_read(kb_id: str = "", doc_path: str = "", path: str = "", doc_id: str = "", max_chars: int = 20000, offset: int = 0, limit: int = 200) -> str:
    """Read the content of a document (Markdown body, paginated).

    Accepts one of:
    - doc_id: document UUID (preferred, resolves automatically)
    - kb_id+doc_path (bare filename or relative, e.g. kb_id="uuid" doc_path="readme.md")
    - path (full relative path, e.g. "test/readme.md")

    Pagination: offset = starting LINE number (0-based), limit = number of
    lines to return (default 200) — NOT character offsets. max_chars then
    caps the returned text size on top of the line slice.

    The response carries ``totalLines`` and ``truncated``; callers MUST check
    ``truncated`` before treating the content as the whole document."""
    if offset < 0:
        return _j({"success": False, "error": "offset must be >= 0", "status": 400})
    result = await _client().kb_doc_read(kb_id, doc_path, path, max_chars, offset, limit, doc_id)
    if isinstance(result, dict) and result.get("success"):
        total = result.get("totalLines")
        content = result.get("content") or ""
        # 越界 offset 原本返回 success + 空内容 + truncated=false，调用方无法
        # 区分「已经读到尾」和「文档本身是空的」。
        if offset > 0 and not content.strip() and isinstance(total, int) and offset >= total:
            return _j({
                "success": False,
                "error": "offset_out_of_range",
                "detail": f"offset={offset} >= totalLines={total}",
                "totalLines": total,
                "status": 400,
            })
        # 字符计数让「max_chars 被行切片限制」可被调用方看见（旧行为只给
        # truncated 布尔值，无法判断读到了多少 / 全文多大）。
        result.setdefault("returned_chars", len(content))
        result.setdefault("total_chars", result.get("totalChars"))
        result.setdefault("total_lines", total)
    return _j(result)


@mcp.tool()
async def kb_doc_create(kb_id: str, name: str, content: str, description: str = "", tags: list = None) -> str:
    """Create a new Markdown document in a KB. Auto-dedup on name collision.

    **Atomic**: ONLY creates the document (file + .tree-fs.json + .knowledge-base.yml with file ID).
    Automatically triggers background indexing (vector + graph) after creation.
    Indexing is fire-and-forget: the create returns immediately while indexing runs in background.
    Use kb_index_document to force re-index if needed.

    tags: 可选标签列表（A3b 标签质量门）——传入后自动调 kb_doc_update_tags 落库,
    避免创建后二次调用（原实现无 tags 参数, 传入被静默丢弃）。"""
    if (err := _require_kb(kb_id)): return err
    result = await _client().kb_doc_create(kb_id, name, content, description)
    # Fire-and-forget auto-indexing
    if isinstance(result, dict) and result.get("success"):
        doc = result.get("document", {})
        doc_path = doc.get("path", "")
        if doc_path:
            # 标签透传: create 后自动打标（web 层 create 不处理 tags）
            if tags:
                try:
                    tag_r = await _client().kb_doc_update_tags(kb_id, doc_path, list(tags))
                    if isinstance(tag_r, dict) and not tag_r.get("success", True):
                        result["_tags_error"] = str(tag_r.get("error", "tag_update_failed"))
                    else:
                        result["_tags_applied"] = True
                except Exception as e:
                    result["_tags_error"] = str(e)[:200]
            task_id = await _submit_auto_index(
                lambda _task_id, _kb=kb_id, _path=doc_path: _auto_index_doc(_kb, _path),
                meta={"kb_id": kb_id, "doc_path": doc_path, "action": "create"}
            )
            result["_auto_index"] = {"triggered": True, "task_id": task_id, "note": "Background indexing (vector+graph) started. Check with parse_task_status if needed."}
    return _j(result)


@mcp.tool()
async def kb_doc_update_meta(kb_id: str, doc_path: str, name: str = "", description: str = "") -> str:
    """Update a document's metadata (name, description)."""
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("doc_path", doc_path)): return err
    return _j(await _client().kb_doc_update_meta(kb_id, doc_path, name, description))


@mcp.tool()
async def kb_doc_update_content(kb_id: str, doc_path: str, content: str) -> str:
    """Overwrite a document's content.

    **Atomic**: ONLY updates the file content + syncs .tree-fs.json + .knowledge-base.yml.
    Automatically triggers background re-indexing (vector + graph) after update.
    Indexing is fire-and-forget: the update returns immediately while indexing runs in background.
    Use kb_index_document to force re-index if needed."""
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("doc_path", doc_path)): return err
    result = await _client().kb_doc_update_content(kb_id, doc_path, content)
    # Fire-and-forget auto-reindexing
    if isinstance(result, dict) and result.get("success"):
        task_id = await _submit_auto_index(
            lambda _task_id, _kb=kb_id, _path=doc_path: _auto_index_doc(_kb, _path),
            meta={"kb_id": kb_id, "doc_path": doc_path, "action": "update"}
        )
        result["_auto_index"] = {"triggered": True, "task_id": task_id, "note": "Background re-indexing (vector+graph) started. Check with parse_task_status if needed."}
    return _j(result)


@mcp.tool()
async def kb_doc_delete(kb_id: str, doc_path: str) -> str:
    """Delete a single document.

    Removes file from disk + .tree-fs.json + .knowledge-base.yml.
    Automatically cleans up vector chunks and graph nodes (fire-and-forget)."""
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("doc_path", doc_path)): return err
    client = _client()
    # Resolve BEFORE deletion — after the file is gone the shelf no longer lists it.
    full_path = await _resolve_doc_full_path(client, kb_id, doc_path)
    result = await client.kb_doc_delete(kb_id, doc_path)
    # Fire-and-forget: clean up graph + vectors (don't block the response)
    asyncio.create_task(_auto_unindex_doc(kb_id, full_path))
    return _j(result)


@mcp.tool()
async def kb_doc_batch_delete(kb_id: str, doc_paths: list) -> str:
    """Delete multiple documents at once."""
    client = _client()
    full_paths = [await _resolve_doc_full_path(client, kb_id, str(dp)) for dp in doc_paths]
    result = await client.kb_doc_batch_delete(kb_id, doc_paths)
    # Fire-and-forget: clean up graph + vectors for each doc (full paths)
    for dp in full_paths:
        asyncio.create_task(_auto_unindex_doc(kb_id, dp))
    return _j(result)


@mcp.tool()
async def kb_doc_move(doc_path: str, target_kb_id: str) -> str:
    """Move a document to a different knowledge base.

    Moves the file on disk, syncs .tree-fs.json + .knowledge-base.yml (source
    and target KB), then performs **index hygiene** at the move endpoint
    (single choke point, so the web UI and MCP behave identically):
    - deletes the old-path vector chunks from the SOURCE collection
    - deletes the old graph node
    - re-indexes the document at its NEW path in the target KB

    The response carries ``index_hygiene`` with the outcome of each step — check
    it. Hygiene failure never fails the move, but if it reports an error, close
    out with ``kb_reindex(kb_id=<source>, force=true)`` and verify with a
    negative ``kb_search_vector`` probe (the old path must stop matching).

    Why this exists (D1, fixed 2026-09-24): the move endpoint used to only move
    the *file*, so old-path chunks survived — measured symptoms were a doubled
    ``chunk_count`` (18 for a 9-chunk doc), every chunk returned twice (old +
    new path, identical scores) and a false self-duplicate from
    ``kb_find_duplicates``."""
    if (err := _require_param("doc_path", doc_path)): return err
    if (err := _require_kb(target_kb_id)): return err
    return _j(await _client().kb_doc_move(doc_path, target_kb_id))


# ============================================================
# FILE SYSTEM OPERATIONS
# ============================================================

@mcp.tool()
async def fs_get_tree(include_files: bool = True, max_depth: int = 0) -> str:
    """Get the full file system tree of knowledge bases and their contents.

    Returns the complete tree-schema starting from root folders, with
    recursive nesting. Set include_files=False to see only folder structure.
    Set max_depth>0 to limit nesting depth (1=root KBs only, 2=KB+first
    level children, etc.). 0 means unlimited.
    Response includes _stats: {folders, files, total} count metadata."""
    tree = await _client().fs_get_tree()
    count_data = await _client().fs_get_count()

    def _filter(nodes, depth=1):
        out = []
        for n in nodes:
            node_type = n.get("type", "")
            if not include_files and node_type == "file":
                continue
            copy = {k: v for k, v in n.items() if k != "children"}
            children = n.get("children", [])
            if not include_files:
                children = [c for c in children if c.get("type") == "folder"]
            if len(children) > 0 and (0 == max_depth or depth < max_depth):
                copy["children"] = _filter(children, depth + 1)
            elif len(children) == 0:
                copy["children"] = []
            out.append(copy)
        return out

    result = _filter(tree)
    if isinstance(count_data, dict):
        result_with_stats = {"tree": result, "_stats": count_data}
    else:
        result_with_stats = {"tree": result}
    return _j(result_with_stats)


@mcp.tool()
async def fs_get_children(parent_id: str = "") -> str:
    """Get immediate children (folders + files) of a folder."""
    client = _client()
    if parent_id and parent_id.strip():
        import uuid as _uuid_mod
        try:
            _uuid_mod.UUID(parent_id)
        except ValueError:
            try:
                tree = await client.fs_get_tree()
                def _find_folder(nodes, target):
                    if not isinstance(nodes, list):
                        return None
                    for n in nodes:
                        if not isinstance(n, dict):
                            continue
                        npath = _norm(n.get("path") or n.get("name", ""))
                        if npath == _norm(target):
                            return n.get("id") or n.get("node_id")
                        found = _find_folder(n.get("children", []), target)
                        if found:
                            return found
                    return None
                tree_list = tree if isinstance(tree, list) else ([tree] if isinstance(tree, dict) else [])
                resolved = _find_folder(tree_list, parent_id)
                if resolved:
                    return _j(await client.fs_get_children(resolved))
                return _j({"success": False, "error": f"folder not found: {parent_id}"})
            except Exception as e:
                return _j({"success": False, "error": f"folder resolution failed: {e}"})
    return _j(await client.fs_get_children(parent_id))


@mcp.tool()
async def fs_upload_file(file_path: str, parent_id: str = "", description: str = "") -> str:
    """Upload a local file into the file system tree. file_path is an absolute local disk path. parent_id is a tree folder UUID (empty = root).

    **Atomic**: ONLY uploads the file + writes .tree-fs.json + .knowledge-base.yml (with file ID).
    Does NOT index. Use kb_index_document separately if needed."""
    return _j(await _client().fs_upload_file(file_path, parent_id, description))


# ============================================================
# PREVIEW
# ============================================================

# ============================================================
# DOCUMENT PARSING  (NON-BLOCKING)
# The MinerU OCR engine runs alongside the backend — no manual
# startup needed. Each parse call returns a task_id immediately;
# poll parse_task_status(task_id) for the result.
# Supported formats: .pdf .png .jpg .jpeg .docx .xlsx
# ============================================================

@mcp.tool()
async def parse_doc(file_path: str, use_ocr: bool = True) -> str:
    """Parse a document (PDF / Image / Word / Excel) into Markdown.

    **Atomic**: ONLY parses the file and returns the markdown content + paths.
    Does NOT save to KB, does NOT index.
    After parsing, use kb_doc_save_parsed to save the markdown into a KB
    (it stores full content + images), then kb_index_document to index
    (save_parsed does NOT auto-index). Oversized markdown must go through
    the A2.5 split gate first (see skill://knowledgebase-ingest).

    NON-BLOCKING: returns a task_id immediately; poll with parse_task_status.

    Supported formats: .pdf .png .jpg .jpeg .docx .xlsx

    Returns {success, status:'running', task_id} right away.
    When done, result holds {markdown, markdown_path, images_dir, ...}.
    """
    if not _exists(file_path):
        return _j({"success": False, "error": f"file not found: {file_path}"})
    suffix = Path(file_path).suffix.lower()
    if suffix not in {".pdf", ".png", ".jpg", ".jpeg", ".docx", ".xlsx"}:
        return _j({"success": False,
                   "error": (f"unsupported parse format: {suffix or '(no extension)'} — "
                             "parse_doc supports pdf/png/jpg/jpeg/docx/xlsx only; "
                             "save text formats (.md/.txt) directly via kb_doc_save_parsed "
                             "(manual markdown mode) or kb_doc_create, no parsing needed")})
    client = _client()
    meta = {"file_path": file_path, "use_ocr": use_ocr}

    async def _work():
        result = await client.parse_doc(file_path, use_ocr=use_ocr)
        if isinstance(result, dict) and result.get("success"):
            return {
                "success": True,
                "source_filename": result.get("source_filename"),
                "markdown_path": result.get("markdown_path"),
                "images_dir": result.get("images_dir") or result.get("image_dir"),
                "image_count": result.get("image_count"),
                "markdown": result.get("markdown", ""),
                "markdown_chars": len(result.get("markdown", "") or ""),
                "parse_method": result.get("parse_method"),
            }
        return result

    task_id = task_registry.submit(_work(), "parse_doc", meta)
    return _running_payload(task_id, "parse_doc", {"file_path": file_path})


@mcp.tool()
async def parse_doc_batch(file_paths: list, use_ocr: bool = True) -> str:
    """Batch: parse multiple documents (PDF / Image / Word / Excel) into Markdown.

    **Atomic**: ONLY parses files and returns markdown results.
    Does NOT save to KB, does NOT index, does NOT auto-describe.
    After parsing, use kb_doc_save_parsed for each file (full content + images;
    then kb_index_document — save_parsed does NOT auto-index), or the A2.5
    split gate for oversized markdown (see skill://knowledgebase-ingest).

    NON-BLOCKING: all files parse sequentially in ONE background task.
    Poll with parse_task_status(task_id).
    When done the result is {total, successful, results:[...]}.

    Supported formats: .pdf .png .jpg .jpeg .docx .xlsx"""
    missing = [fp for fp in file_paths if not _exists(fp)]
    if missing:
        return _j({"success": False, "error": "file(s) not found", "missing": missing})
    unsupported = [fp for fp in file_paths
                   if Path(fp).suffix.lower() not in {".pdf", ".png", ".jpg", ".jpeg", ".docx", ".xlsx"}]
    if unsupported:
        return _j({"success": False,
                   "error": ("unsupported parse format(s) — parse_doc_batch supports "
                             "pdf/png/jpg/jpeg/docx/xlsx only; save text formats "
                             "(.md/.txt) directly via kb_doc_save_parsed manual mode"),
                   "unsupported": unsupported})
    client = _client()
    meta = {"file_paths": list(file_paths), "use_ocr": use_ocr}

    async def _batch_work():
        """Parse batch only — no save, no index, no quality check."""
        parse_result = await client.parse_doc_batch(file_paths, use_ocr=use_ocr)
        return parse_result

    task_id = task_registry.submit(
        _batch_work(),
        "parse_doc_batch",
        meta,
    )
    return _running_payload(
        task_id, "parse_doc_batch", {"file_count": len(file_paths)}
    )


@mcp.tool()
async def parse_task_status(task_id: str) -> str:
    """Check the status of a non-blocking parse task.

    status is 'running', 'done', or 'error'. When done, result holds the
    parse summary (markdown_path, image_count, ...). When error, error
    holds the message. Use this to poll tasks from parse_doc* tools.

    Full markdown content is omitted from the response to keep it compact;
    use kb_doc_save_parsed(task_id) to persist the parsed content into a KB.
    """
    rec = task_registry.get(task_id)
    if rec is None:
        return _j({"success": False, "error": f"unknown task_id: {task_id}"})
    view = task_registry.public_view(rec)
    # Slim: strip full markdown from parse results; keep stats only
    if isinstance(view, dict) and view.get("status") == "done":
        result = view.get("result")
        if isinstance(result, dict) and "markdown" in result:
            slimmed = {}
            for k, v in result.items():
                if k == "markdown":
                    slimmed["markdown_omitted"] = True
                    slimmed["markdown_length"] = len(v) if isinstance(v, str) else 0
                elif k in ("markdown_path", "image_count", "source_filename",
                           "method", "chars", "pages", "status", "kind"):
                    slimmed[k] = v
                else:
                    slimmed[k] = v
            view["result"] = slimmed
    view["success"] = True
    return _j(view)

@mcp.tool()
async def kb_task_status(task_id: str) -> str:
    """Check the status of ANY non-blocking background task (kb_reindex, kb_graph_build).

    status is 'running', 'done', or 'error'. When done, result holds the task output
    (reindex stats, graph relations, etc.). Works for all task_registry tasks including
    parse_doc and meditation_run — use this as the universal task poller.
    Parse task results have markdown content omitted (use kb_doc_save_parsed for full content).
    """
    rec = task_registry.get(task_id)
    if rec is None:
        return _j({"success": False, "error": f"unknown task_id: {task_id}"})
    view = task_registry.public_view(rec)
    # Slim parse results: omit full markdown
    if isinstance(view, dict) and view.get("status") == "done":
        result = view.get("result")
        if isinstance(result, dict) and "markdown" in result:
            slimmed = {}
            for k, v in result.items():
                if k == "markdown":
                    slimmed["markdown_omitted"] = True
                    slimmed["markdown_length"] = len(v) if isinstance(v, str) else 0
                elif k in ("markdown_path", "image_count", "source_filename",
                           "method", "chars", "pages", "status", "kind"):
                    slimmed[k] = v
                else:
                    slimmed[k] = v
            view["result"] = slimmed
    view["success"] = True
    return _j(view)


@mcp.tool()
async def kb_doc_save_parsed(
    parent_id: str,
    task_id: str = "",
    markdown: str = "",
    markdown_path: str = "",
    images_dir: str = "",
    source_filename: str = "",
    description: str = "",
    parse_method: str = "",
    recovery_receipt: str = "",
    recovery_receipts: dict[str, str] | None = None,
) -> str:
    """Save parsed markdown (FULL content + images) into a knowledge base.

    This is the PREFERRED way to store parsed documents — it writes the
    complete markdown content (not truncated) AND copies all parsed images
    to the KB's images/ folder. Use this instead of kb_doc_create for
    parse-path documents.

    Two modes:
    1. **task_id mode** (recommended): pass task_id from parse_doc/parse_doc_batch.
       The tool reads the full parse result (markdown + images_dir + source_filename)
       from the task registry automatically.
    2. **manual mode**: pass markdown/markdown_path/images_dir/source_filename directly.

    Args:
        parent_id: Target KB or folder UUID.
        task_id: Parse task ID from parse_doc() (preferred — auto-extracts all fields).
        markdown: Full parsed markdown content (manual mode; omit if using task_id).
        markdown_path: Path to .md file on disk (manual mode fallback).
        images_dir: Path to parsed images directory (manual mode).
        source_filename: Original filename, e.g. "paper.pdf" (manual mode).
        description: Document description (from content analysis).
        parse_method: Parse method used (auto, ocr, etc.).
        recovery_receipt: Opaque items[0].recoveryReceipt for a single-result retry.
        recovery_receipts: Batch retry map from Web items[].index (as a string)
            to that item's recoveryReceipt. Only mapped items are retried; indices
            refer to the original save response, after failed parses were filtered.

    Returns:
        {success, savedCount, failedCount, files, items: [{index, success, files,
        error?, recoveryReceipt?}]}. A failed item can contain partial files.

    Recovery receipts are bearer secrets: do not log or share them. Retry with
    the same parent_id, task_id or manual inputs, description and parse_method;
    Web binds the receipt to the exact original result and destination. Receipts
    expire after one hour, are local to the same Web process, and are consumed on
    success. A missing, expired or invalid receipt requires manual inspection;
    ordinary dedup does not prove completeness and is not a recovery receipt.
    Batch retry response indices refer to the selected retry items, in original
    order. `_recovery_batch_indices` maps them back to original save indices;
    use those original indices when retrying the same parse task again.

    **Auto-indexing**: fully saved, non-deduplicated files are background-indexed
    (vector + BM25), including successful items in a partially failed batch.
    The response's `_auto_index.documents[]` carries one
    task_id per file (kind="auto-index"); poll kb_task_status to confirm, and
    verify with a vector search (A6-V: collection == kb_<uuid>, chunks >= 1).
    kb_index_document remains available to force a re-index. Graph indexing is
    NOT part of this step (backend index_document defaults skip_graph=True) —
    the graph is built at organize stage via kb_graph_build(force=true).
    """
    if not isinstance(recovery_receipt, str) or (recovery_receipt and not recovery_receipt.strip()):
        return _j({"success": False, "error": "Invalid recovery_receipt"})
    if recovery_receipt and recovery_receipts is not None:
        return _j({"success": False, "error": "Use either recovery_receipt or recovery_receipts, not both"})
    # If task_id is provided, extract full parse result from task registry
    if task_id:
        rec = task_registry.get(task_id)
        if rec is None:
            return _j({"success": False, "error": f"unknown task_id: {task_id}"})
        result = task_registry.public_view(rec)
        if result.get("status") != "done":
            return _j({"success": False, "error": f"task not done (status={result.get('status')})",
                        "task_id": task_id})
        inner = result.get("result", {})

        # Batch parse result: {total, successful, results: [...]}
        # Iterate through each individual result and save all files in one call.
        if isinstance(inner, dict) and "results" in inner and isinstance(inner["results"], list):
            batch_results = []
            for item in inner["results"]:
                if not isinstance(item, dict) or not item.get("success"):
                    continue
                batch_results.append({
                    "success": True,
                    "markdown": item.get("markdown", ""),
                    "markdown_path": item.get("markdown_path", ""),
                    "images_dir": item.get("images_dir") or item.get("image_dir", ""),
                    "image_dir": item.get("images_dir") or item.get("image_dir", ""),
                    "source_filename": item.get("source_filename") or item.get("file", ""),
                    "filename": item.get("source_filename") or item.get("file", ""),
                    "description": description,
                    "parse_method": item.get("parse_method", ""),
                })
            if not batch_results:
                return _j({"success": False, "error": "No successful parse results in batch task"})
            if recovery_receipt:
                return _j({"success": False, "error": "Batch tasks require recovery_receipts keyed by item index"})
            if recovery_receipts is not None:
                if (not isinstance(recovery_receipts, dict) or not recovery_receipts or
                        any(not isinstance(k, str) or not k.isascii() or not k.isdecimal() or
                            len(k) > len(str(len(batch_results) - 1)) or
                            str(int(k)) != k or int(k) >= len(batch_results) or
                            not isinstance(v, str) or not v.strip()
                            for k, v in recovery_receipts.items())):
                    return _j({"success": False, "error": "Invalid recovery_receipts index map"})
                selected_indices = sorted(int(k) for k in recovery_receipts)
                selected = []
                for index in selected_indices:
                    item = dict(batch_results[index])
                    item["recoveryReceipt"] = recovery_receipts[str(index)]
                    selected.append(item)
                saved = await _client().save_parsed_files(parent_id, selected)
                if isinstance(saved, dict):
                    saved["_recovery_batch_indices"] = selected_indices
                return _j(await _auto_index_saved(parent_id, saved))
            return _j(await _auto_index_saved(parent_id, await _client().save_parsed_files(parent_id, batch_results)))

        # Single parse result
        if not markdown:
            markdown = inner.get("markdown", "")
        if not markdown_path:
            markdown_path = inner.get("markdown_path", "")
        if not images_dir:
            images_dir = inner.get("images_dir", "")
        if not source_filename:
            source_filename = inner.get("source_filename", "")
        if not parse_method:
            parse_method = inner.get("parse_method", "")

    if recovery_receipts is not None:
        return _j({"success": False, "error": "recovery_receipts is only valid for batch tasks"})
    if not markdown and not markdown_path:
        return _j({"success": False, "error": "No markdown content: provide task_id or markdown/markdown_path"})

    parse_result = {
        "success": True,
        "markdown": markdown,
        "markdown_path": markdown_path,
        "images_dir": images_dir,
        "image_dir": images_dir,  # compat alias
        "source_filename": source_filename,
        "filename": source_filename,
        "description": description,
        "parse_method": parse_method,
    }
    if recovery_receipt:
        parse_result["recoveryReceipt"] = recovery_receipt

    return _j(await _auto_index_saved(parent_id, await _client().save_parsed_files(parent_id, [parse_result])))


# ============================================================
# TAGS MANAGEMENT
# ============================================================

@mcp.tool()
async def kb_tags_list() -> str:
    """List all registered tags in the system."""
    return _j(await _client().kb_tags_list())


@mcp.tool()
async def kb_doc_update_tags(kb_id: str, doc_path: str, tags: list) -> str:
    """Update a document's tags. kb_id accepts UUID; doc_path accepts full path or bare filename."""
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("doc_path", doc_path)): return err
    return _j(await _client().kb_doc_update_tags(kb_id, doc_path, tags))


@mcp.tool()
async def kb_tags_cleanup(dry_run: bool = True) -> str:
    """Detect and clean up orphan tags (tags referenced by 0 documents).

    Iterates all tags, checks reference counts via kb_doc_get_by_tag, marks 0-reference tags as orphan.
    dry_run=True (default): only lists orphan tags and their count.
    dry_run=False: removes orphan tags from the tag vocabulary (irreversible).

    Blacklist protection: the following tag patterns are never cleaned: domain vocabulary (PET/PVA/polymer etc.), existing KB domain tags.

    Returns:
        dry_run=True: {success, total_tags, referenced, orphan, orphan_tags, orphan_tag_names}
        dry_run=False: {success, total_tags, cleaned, cleaned_tag_names, skipped, errors}
    """
    client = _client()

    # 1. Fetch all tags
    tags_resp = await client.kb_tags_list()
    all_tags = (tags_resp.get("tags", []) if isinstance(tags_resp, dict) else [])
    total = len(all_tags)

    # 2. Blacklist: domain core terms are never cleaned
    protected_patterns = [
        # Polymer/materials core terms
        "pet", "pva", "pp", "pe", "pla", "pa6", "pa56", "bopet", "bopa6", "bopp",
        "uhmwpe", "pvdf", "pmma", "ptfe", "peek", "pc", "pbs", "ps", "sebs",
        "frp", "psp", "sio2", "tio₂", "mxene", "bge-m3",
        # Method/technology core terms
        "深度学习", "机器学习", "强化学习", "transformer", "attention",
        "rag", "graphrag", "self-rag", "llm", "nlp", "dqn", "adam", "shap",
        # Knowledge base domain terms
        "polymer", "双向拉伸", "双轴拉伸", "biaxial-stretching", "高分子",
        "锂离子电池", "钠离子电池", "固态电池", "超级电容器",
        "石墨烯", "2d材料", "超材料", "纳米压痕",
        "医学影像", "医疗器械", "可穿戴设备", "生物材料", "药物递送",
        "电催化", "光催化", "多相催化",
        "行为经济学", "因果推断", "金融风险",
        "缺陷检测", "薄膜", "逆设计", "半导体激光",
        "具身智能", "vla", "世界模型", "人形机器人", "sim-to-real",
        "创造性思维", "creative-thinking", "prism",
        "家常菜", "中式烹饪", "菜谱",
        "经验", "knowledge graph", "知识图谱",
        "e2e", "e2e-test", "integration-test",
    ]

    def _is_protected(tag: str) -> bool:
        tl = tag.lower().strip()
        # Blacklist match (case-insensitive)
        for p in protected_patterns:
            if tl == p.lower():
                return True
        # Length >= 3 and pure Chinese/English academic concept -> protect
        # Length < 3 or contains special characters -> can clean
        return False

    # 3. One-pass analysis: single HTTP call scans all .knowledge-base.yml
    # once (O(M) = ~31 file reads) and returns the full referenced/orphan
    # classification. Replaces the old O(N×M) pattern of N concurrent HTTP
    # probes to kb_doc_get_by_tag (~150 tags × 31 KBs = ~4650 file reads,
    # which reliably exceeded the 30s MCP tool timeout).
    analysis = await client.kb_tags_analysis()
    if not isinstance(analysis, dict) or not analysis.get("success"):
        return _j({"success": False, "error": "tag analysis failed", "detail": str(analysis)[:200]})

    backend_orphan = analysis.get("orphan_tags", [])
    backend_referenced = analysis.get("referenced", [])

    # 4. Domain-protection overlay (pure in-memory, no I/O): rescue protected
    # domain-vocabulary tags from the orphan list even if currently 0 refs.
    # The backend already classifies generic garbage (isGarbageTag); this
    # layer adds deployment-specific domain terms (PET/PVA/具身智能 etc.).
    orphan_tags: list = []
    orphan_tag_names: list = []
    referenced = len(backend_referenced)
    for entry in backend_orphan:
        tag = entry.get("tag", "")
        if _is_protected(tag):
            referenced += 1
            continue
        orphan_tags.append(entry)
        orphan_tag_names.append(tag)

    if dry_run:
        orphan_count = len(orphan_tags)
        return _j({
            "success": True,
            "dry_run": True,
            "total_tags": total,
            "checked": total,
            "referenced": referenced,
            "orphan": orphan_count,
            "orphan_tags": orphan_tags,
            "orphan_tag_names": orphan_tag_names,
            "hint": f"Found {orphan_count} orphan tags (0-referenced / garbage pattern). Use dry_run=False to clean (irreversible)."
        })
    else:
        # dry_run=False: actually remove orphan + garbage tags from the registry.
        # K3 fix: delegates to web DELETE endpoint which purges .tags.json in one pass.
        cleanup_result = await client.kb_tags_cleanup_orphans()
        removed_tags: list = []
        removed_count = 0
        errors: list = []
        if isinstance(cleanup_result, dict) and cleanup_result.get("success"):
            removed_tags = cleanup_result.get("removed", [])
            removed_count = cleanup_result.get("removed_count", len(removed_tags))
        else:
            errors.append({"error": str(cleanup_result)})

        return _j({
            "success": True,
            "dry_run": False,
            "total_tags": total,
            "checked": total,
            "cleaned": removed_count,
            "cleaned_tag_names": removed_tags,
            "skipped": max(total - removed_count, 0),
            "errors": errors,
            "hint": f"Removed {removed_count} orphan/garbage tags from the registry. "
                    f"Next kb_tags_list() returns only live, non-garbage tags.",
        })


@mcp.tool()
async def kb_doc_get_by_tag(tag: str, kb_id: str = "") -> str:
    """Find documents by tag across all KBs (or one KB if kb_id given)."""
    return _j(await _client().kb_doc_get_by_tag(tag, kb_id))

@mcp.tool()
async def kb_find_duplicates(kb_id: str = "", threshold: float = 0.90) -> str:
    """Find duplicate / near-duplicate documents via content hash + vector similarity.

    Two-layer detection:
      1. EXACT: SHA256 of normalized content (whitespace-trimmed, lowercase).
      2. NEAR: vector similarity >= threshold (default 0.90) within the same KB.

    Args:
        kb_id: scope to one KB (path or UUID). Empty = scan ALL KBs (slower).
        threshold: vector similarity cutoff for near-dup (0.85-0.95 recommended).

    Returns grouped duplicate clusters with recommendation (keep newest, merge tags).
    """
    import hashlib

    client = _client()

    # 1. Gather all KBs to scan. For a parent KB, also include its sub-KBs.
    kbs_to_scan: list = []
    if kb_id:
        # Direct docs of the specified KB
        kbs_to_scan.append((kb_id, await client.kb_get_documents(kb_id)))
        # If it has sub-KBs, include their docs too (parent KBs have 0 direct docs)
        try:
            overview = await client.graph_kb_overview(kb_id)
            if isinstance(overview, dict) and overview.get("success"):
                for sub in overview.get("overview", {}).get("sub_kbs", []):
                    sub_id = sub.get("kb_id", "")
                    if sub_id and sub_id != kb_id:
                        kbs_to_scan.append((sub_id, await client.kb_get_documents(sub_id)))
        except Exception:
            pass  # not a parent KB or graph unavailable
    else:
        list_resp = await client.kb_list()
        if isinstance(list_resp, dict):
            for kb in list_resp.get("knowledgeBases", []):
                kid = kb.get("kbId") or kb.get("id") or kb.get("path", "")
                if not kid: continue
                kbs_to_scan.append((kid, await client.kb_get_documents(kid)))

    # 2. Phase A: exact-hash dedup — read content, normalize, hash.
    # OPTIMIZATION: pre-filter by file_size so we only read content for
    # size-similar candidates. 170 docs → ~10-20 candidates instead of 170.
    size_buckets: dict[int, list[tuple]] = {}  # rounded_size -> [(kid, dp, dname, fsize)]
    all_docs: list[tuple] = []  # (kb_id, doc_path, doc_name, file_size)

    for kid, resp in kbs_to_scan:
        if not isinstance(resp, dict) or not resp.get("success"): continue
        for doc in resp.get("documents", []):
            dp = doc.get("path", "")
            if not dp or doc.get("file_type") == "knowledge-base": continue
            fsize = doc.get("file_size", 0)
            all_docs.append((kid, dp, doc.get("name", ""), fsize))
            # Bucket by rounded size (±5% tolerance via integer division)
            if fsize > 0:
                bucket = max(1, round(fsize / 50) * 50)  # 50-byte buckets
                size_buckets.setdefault(bucket, []).append((kid, dp, doc.get("name", ""), fsize))

    hash_groups: dict[str, list] = {}
    exact_dup_pairs: list = []

    # Only hash docs that share a size bucket with at least one other doc
    candidates = set()
    for bucket, docs in size_buckets.items():
        if len(docs) > 1:
            for d in docs:
                candidates.add((d[0], d[1]))

    for kid, dp, dname, fsize in all_docs:
        if (kid, dp) not in candidates:
            continue  # unique size → cannot be exact dup, skip content read
        try:
            read_resp = await client.kb_doc_read(kb_id=kid, doc_path=dp, max_chars=5000)
            if not isinstance(read_resp, dict): continue
            content = read_resp.get("content", "")
            if not content or len(content) < 50: continue
            normalized = " ".join(content.lower().split())
            h = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
            hash_groups.setdefault(h, []).append({"kb_id": kid, "doc_path": dp.replace("\\", "/"), "name": dname})
        except Exception:
            continue

    for h, group in hash_groups.items():
        if len(group) > 1:
            exact_dup_pairs.append({
                "type": "exact",
                "similarity": 1.0,
                "documents": group,
                "recommendation": f"Identical content (SHA256 match). Keep one, delete {len(group)-1}.",
            })

    # 3. Phase B: near-dup vector detection — CONCURRENT vector search.
    # OPTIMIZATION: was N sequential (read+search) HTTP round-trips (~170 for
    # 77 docs → 30s MCP timeout). Now all probes fire concurrently via gather.
    exact_paths = set()
    for pair in exact_dup_pairs:
        for d in pair["documents"]:
            exact_paths.add((d["kb_id"], d["doc_path"]))

    near_dup_pairs: list = []
    seen_pairs: set = set()

    # Phase B step 1: concurrently read content + vector-search for all candidates
    async def _near_dup_probe(kid, dp, dname):
        if (kid, dp) in exact_paths:
            return None
        try:
            read_resp = await client.kb_doc_read(kb_id=kid, doc_path=dp, max_chars=500)
            if not isinstance(read_resp, dict):
                return None
            probe_content = read_resp.get("content", "")
            if not probe_content or len(probe_content) < 50:
                return None
            search_resp = await client.vector_search(probe_content[:500], kb_id=kid, top_k=5, score_threshold=threshold)
            if not isinstance(search_resp, dict):
                return None
            return (kid, dp, dname, search_resp.get("results", []))
        except Exception:
            return None

    probe_results = await asyncio.gather(*[_near_dup_probe(k, d, n) for k, d, n, _ in all_docs])

    # Phase B step 2: collect near-dup pairs from concurrent results
    for result in probe_results:
        if result is None:
            continue
        kid, dp, dname, hits = result
        for hit in hits:
            hit_path = hit.get("doc_path", "").replace("\\", "/")
            my_path = dp.replace("\\", "/")
            if hit_path == my_path:
                continue
            score = hit.get("score", 0)
            if score < threshold:
                continue
            pair_key = tuple(sorted([my_path, hit_path]))
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)
            near_dup_pairs.append({
                "type": "near",
                "similarity": round(score, 4),
                "documents": [
                    {"kb_id": kid, "doc_path": my_path, "name": dname},
                    {"kb_id": kid, "doc_path": hit_path, "name": hit.get("doc_path", "").replace("\\", "/").split("/")[-1]},
                ],
                "recommendation": f"High vector similarity ({score:.2%}). Read both to confirm, keep the more complete version.",
            })

    all_dups = exact_dup_pairs + near_dup_pairs
    return _j({
        "success": True,
        "kb_id": kb_id or "(all)",
        "docs_scanned": len(all_docs),
        "exact_duplicates": len(exact_dup_pairs),
        "near_duplicates": len(near_dup_pairs),
        "total_duplicate_groups": len(all_dups),
        "duplicate_groups": all_dups,
        "hint": f"Found {len(all_dups)} duplicate group(s). Use kb_doc_delete to remove confirmed duplicates." if all_dups
                else "No duplicates found.",
    })

# ============================================================
# EXPERIENCE MANAGEMENT
# ============================================================

def _detect_query_type(query: str) -> str:
    """Detect query intent type from keywords. No LLM needed."""
    ql = query.lower()
    troubleshoot_kw = ["怎么", "如何", "故障", "报错", "失败", "修复", "排查", "解决",
                        "how to", "fix", "error", "fail", "troubleshoot", "debug", "bug",
                        "不工作", "出问题", "异常", "crash", "timeout"]
    decision_kw = ["选", "对比", "选择", "推荐", "哪个好", "评估", "which", "compare",
                   "recommend", "best option", "方案对比", "优缺点"]
    best_practice_kw = ["最佳实践", "经验", "practice", "pattern", "规范", "标准流程",
                        "best way", "推荐做法", "标准做法"]

    if any(kw in ql for kw in troubleshoot_kw):
        return "troubleshooting"
    if any(kw in ql for kw in decision_kw):
        return "decision"
    if any(kw in ql for kw in best_practice_kw):
        return "best_practice"
    return "learning"


def _tokenize_for_match(text: str) -> list:
    """Tokenize text for matching. Supports CJK bigram + English words."""
    text = text.lower().strip()
    tokens = []
    for part in text.split():
        if not part:
            continue
        has_cjk = any('一' <= ch <= '鿿' for ch in part)
        if has_cjk:
            cjk_chars = [ch for ch in part if '一' <= ch <= '鿿' or ch.isalnum()]
            for i in range(len(cjk_chars) - 1):
                tokens.append("".join(cjk_chars[i:i+2]))
        for w in part.replace('/', ' ').replace('-', ' ').split():
            if len(w) >= 2:
                tokens.append(w)
    seen = set()
    result = []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            result.append(t)
    return result


def _compute_match_details(query: str, exp: dict) -> dict:
    """Compute detailed match information for retrieval transparency."""
    query_tokens = _tokenize_for_match(query)
    title = exp.get("title", "").lower()
    scenario = exp.get("scenario", "").lower()
    tags = [t.lower() for t in exp.get("tags", [])]

    combined = f"{title} {scenario} {' '.join(tags)}"
    domain_match = [t for t in query_tokens if t in combined]
    problem_match = [t for t in query_tokens if t in exp.get("problem", "").lower()]

    return {
        "domain_match": domain_match[:5],
        "problem_match": problem_match[:5],
        "coverages": {
            "domain": round(len(domain_match) / max(len(query_tokens), 1), 2),
            "problem": round(len(problem_match) / max(len(query_tokens), 1), 2),
        }
    }


def _compute_ranking_reason(exp: dict) -> str:
    """Generate human-readable ranking reason."""
    parts = []
    tier = exp.get("tier", "")
    rating = exp.get("rating_avg", 0)
    applied = exp.get("applied_count", 0)
    vector_score = exp.get("vector_score", 0)
    content_score = exp.get("content_score", 0)

    if vector_score >= 0.65:
        parts.append("high-semantic-match")
    if content_score >= 6:
        parts.append("high-content-relevance")
    if rating >= 4:
        parts.append(f"high-rating({rating})")
    if applied >= 2:
        parts.append(f"verified({applied}x)")
    if tier == "P0":
        parts.insert(0, "P0-strong-evidence")

    return "; ".join(parts) if parts else f"tier={tier}"


@mcp.tool()
async def experience_create(kb_id: str, title: str, scenario: str = "",
    category: str = "tip", problem: str = "", solution: str = "",
    result: str = "success", key_lessons: list = None, tags: list = None,
    severity: str = "normal", related_docs: list = None,
    prerequisites: list = None, metrics: str = "",
    source_questions: list = None) -> str:
    """Create an experience record.

    An experience is reusable knowledge distilled from practice. Compared to documents, experiences have rating, application records, scenario binding, etc.
    Each experience includes: problem description, solution, key lessons (actionable items list), result (success/failure),
    severity (critical/important/normal/tip), scenario identifier, related documents, etc.

    Args:
        kb_id: Knowledge base ID or path
        title: Experience title
        scenario: Scenario identifier (e.g. "coal-mill-fault-prediction"), used for scenario-based retrieval
        category: Category (best_practice, troubleshooting, lesson_learned, optimization, tip, workflow, decision)
        problem: Description of the problem to solve
        solution: Solution or operation steps
        result: Result (success, partial, failed, inconclusive)
        key_lessons: List of key lessons — each should be an independently actionable item
        tags: List of tags
        severity: Severity (critical, important, normal, tip)
        related_docs: List of related document paths (e.g. ["Thermal-Power/doc1.md"])
        prerequisites: List of prerequisites
        metrics: JSON string of custom quantitative metrics (e.g. '{"effectiveness": 95, "difficulty": 60}')
        source_questions: List of source questions this experience was distilled from (SOUL learning provenance)

    Returns:
        {success, experience: {id, title, path, scenario, ...}}
    """
    if (err := _require_kb(kb_id)): return err
    if metrics:
        try:
            parsed_metrics = json.loads(metrics)
        except (json.JSONDecodeError, TypeError):
            return _j({"success": False, "error": "Invalid metrics: not valid JSON"})
    else:
        parsed_metrics = {}
    return _j(await _client().experience_create(
        kb_id, title, scenario, category, problem, solution, result,
        key_lessons or [], tags or [], severity, related_docs or [],
        prerequisites or [], parsed_metrics, source_questions or []
    ))


@mcp.tool()
async def experience_read(kb_id: str, exp_id: str) -> str:
    """Read full experience information (metadata + content body).

    Args:
        kb_id: Knowledge base ID or path
        exp_id: Experience ID (e.g. "exp-xxxxxxxxxxxx" returned on creation)

    Returns:
        {success, experience: {id, title, ...}, content: "markdown body"}
    """
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("exp_id", exp_id)): return err
    return _j(await _client().experience_read(kb_id, exp_id))


@mcp.tool()
async def experience_list(kb_id: str, scenario: str = "",
    category: str = "", tag: str = "") -> str:
    """List experiences in a knowledge base, supports filtering by scenario/category/tag. Results sorted by rating descending.

    Args:
        kb_id: Knowledge base ID or path
        scenario: Optional, filter by scenario identifier
        category: Optional, filter by category (best_practice/troubleshooting/lesson_learned/...)
        tag: Optional, filter by tag

    Returns:
        {success, count, experiences: [{id, title, scenario, rating_avg, ...}]}
    """
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().experience_list(kb_id, scenario, category, tag))


@mcp.tool()
async def experience_update(kb_id: str, exp_id: str, title: str = "",
    scenario: str = "", category: str = "", problem: str = "",
    solution: str = "", result: str = "", key_lessons: list = None,
    tags: list = None, severity: str = "", status: str = "",
    related_docs: list = None, prerequisites: list = None,
    metrics: str = "") -> str:
    """Update an experience record. Only pass fields to update; omitted fields stay unchanged.

    Args:
        kb_id: Knowledge base ID or path
        exp_id: Experience ID
        title: New title
        scenario: New scenario identifier
        category: New category
        problem: New problem description
        solution: New solution
        result: New result
        key_lessons: New list of key lessons
        tags: New list of tags
        severity: New severity (critical|important|normal|tip — invalid values are rejected by the backend enum)
        status: New status (draft, published, archived)
        related_docs: New list of related documents
        prerequisites: New list of prerequisites
        metrics: JSON string, new metrics

    Returns:
        {success, experience: {id, title, ...}}
    """
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("exp_id", exp_id)): return err
    kwargs = {}
    for k, v in [("title", title), ("scenario", scenario), ("category", category),
                 ("problem", problem), ("solution", solution), ("result", result),
                 ("severity", severity), ("status", status)]:
        if v: kwargs[k] = v
    if key_lessons: kwargs["key_lessons"] = key_lessons
    if tags: kwargs["tags"] = tags
    if related_docs: kwargs["related_docs"] = related_docs
    if prerequisites: kwargs["prerequisites"] = prerequisites
    if metrics:
        try:
            kwargs["metrics"] = json.loads(metrics)
        except (json.JSONDecodeError, TypeError):
            return _j({"success": False, "error": "Invalid metrics: not valid JSON"})
    return _j(await _client().experience_update(kb_id, exp_id, **kwargs))


@mcp.tool()
async def experience_delete(kb_id: str, exp_id: str) -> str:
    """Permanently delete an experience. Irreversible.

    Args:
        kb_id: Knowledge base ID or path
        exp_id: Experience ID

    Returns:
        {success, deleted_id}
    """
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("exp_id", exp_id)): return err
    return _j(await _client().experience_delete(kb_id, exp_id))


@mcp.tool()
async def experience_apply(kb_id: str, exp_id: str, user: str = "",
    context: str = "", result: str = "", notes: str = "") -> str:
    """Mark an experience as applied. Records the user, context, and effect. Each call increments applied_count.

    Args:
        kb_id: Knowledge base ID or path
        exp_id: Experience ID
        user: User identifier (e.g. employee ID, username)
        context: Application context description (e.g. "#3 Unit CNN-LSTM deviation 0.8")
        result: Application result (success, partial, failed)
        notes: Additional notes

    Returns:
        {success, experience: {..., applied_count, ...}, apply_record: {user, context, result, notes}}
    """
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("exp_id", exp_id)): return err
    return _j(await _client().experience_apply(kb_id, exp_id, user, context, result, notes))


@mcp.tool()
async def experience_review(kb_id: str, exp_id: str, reviewer: str = "",
    rating: float = 5.0, comment: str = "") -> str:
    """Review an experience with a rating (0-5) and comment. Automatically updates the experience's average rating and review count.

    Args:
        kb_id: Knowledge base ID or path
        exp_id: Experience ID
        reviewer: Reviewer name
        rating: Rating 0-5 (0=useless, 5=very useful)
        comment: Review comment

    Returns:
        {success, experience: {..., rating_avg, review_count, ...}, review_record}
    """
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("exp_id", exp_id)): return err
    return _j(await _client().experience_review(kb_id, exp_id, reviewer, rating, comment))

@mcp.tool()
async def experience_summary(kb_id: str) -> str:
    """Get experience statistics summary, including total count, distribution by category, distribution by severity, total applications, average rating, top 5 experiences.

    Args:
        kb_id: Knowledge base ID or path

    Returns:
        {success, summary: {total, by_category, by_severity, total_applied, avg_rating, top_experiences}}
    """
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().experience_summary(kb_id))


@mcp.tool()
async def experience_search_global(query: str, top_k: int = 10,
                                     score_threshold: float = None,
                                     verify_content: bool = True) -> str:
    """Cross-KB global experience search -- HMRS pipeline (isomorphic with document search).

    Vector recall -> hard threshold -> experience-level dedup -> content verification -> credibility tiering -> honest empty return.
    Vector handles "speed", content handles "accuracy"; no confirmed experience means honest declaration, no bluffing.

    Suitable for: "how did we handle similar X problem before", "what Y-related experiences does the whole plant have".
    Fault/operations queries should prioritize this tool.

    Args:
        query: Natural language query (Chinese or English; dual vector + keyword matching)
        top_k: Result cap (default 10)
        score_threshold: Vector hard threshold; None=0.45 (precision 0.55 / recall 0.35)
        verify_content: True=read body to verify (default); False=vector score only

    Returns:
        {success, query, count, experiences: [{id, title, scenario, problem, solution,
         vector_score, content_score, tier[P0/P1/P2], tier_reason, ...}],
         vector_recall, tier_counts, message}
        When count=0, message explains the blind spot.
    """
    return _j(await _client().experience_search_global(
        query, top_k, score_threshold=score_threshold, verify_content=verify_content))


@mcp.tool()
async def experience_search_smart(query: str, top_k: int = 10,
                                   score_threshold: float = None,
                                   verify_content: bool = True,
                                   kb_id: str = "") -> str:
    """Intelligent multi-path experience retrieval -- the RECOMMENDED entry point for experience search.

    Enhances experience_search_global with:
    - Query intent analysis (troubleshooting/learning/best_practice/decision)
    - Adaptive thresholding (stricter for troubleshooting 0.55, relaxed for learning 0.35)
    - Multi-round retrieval with automatic query expansion (up to 3 rounds)
    - Retrieval transparency (match_details, retrieval_paths, ranking_reason per result)

    Rounds: Round1=original threshold, Round2=threshold*0.7 if 0 results, Round3=threshold*0.5+skip content verify.

    Args:
        query: Natural language query (Chinese or English)
        top_k: Result cap (default 10)
        score_threshold: Vector hard threshold; None=adaptive (type-based, recommended)
        verify_content: True=content verification (default, recommended for first 2 rounds)

    Returns:
        {success, query, query_type, count, rounds, degraded,
         adaptive_threshold, effective_threshold,
         experiences: [{..., match_details, retrieval_paths, ranking_reason}],
         tier_counts, message}
    """
    # 1. Query understanding
    query_type = _detect_query_type(query)

    # 2. Adaptive threshold
    type_thresholds = {"troubleshooting": 0.55, "decision": 0.50, "best_practice": 0.45, "learning": 0.35}
    adaptive = type_thresholds.get(query_type, 0.45)
    threshold = score_threshold if score_threshold is not None else adaptive

    # 3. Single-pass call to backend (backend handles its own multi-round degradation)
    client = _client()
    result = await client.experience_search_global(
        query, top_k=top_k * 2, score_threshold=threshold, verify_content=verify_content)
    # Scope to a single KB when kb_id is provided (default remains cross-KB/global).
    # The backend response carries ``kb_path`` (and sometimes ``kb_id``), so we
    # must resolve the requested kb_id to ALL of its aliases (UUID / path /
    # name) and match any of them — otherwise passing a UUID silently drops
    # every hit because UUID ∉ kb_path (E2E BUG-2).
    if kb_id and isinstance(result, dict):
        aliases = await _resolve_kb_aliases(client, kb_id)
        _kept = [e for e in result.get("experiences", [])
                 if _matches_any_alias(e, aliases)]
        result["experiences"] = _kept
        result["count"] = len(_kept)
        result["scoped_kb_id"] = kb_id
        # Recompute tier_counts and message to reflect kb-scoped results
        tier_counts = {"P0": 0, "P1": 0, "P2": 0, "discarded": 0}
        for r in _kept:
            tier = r.get("tier", "")
            if tier in tier_counts:
                tier_counts[tier] += 1
        result["tier_counts"] = tier_counts
        vec_count = result.get("vector_recall", 0)
        kw_count = result.get("keyword_recall", 0)
        result["message"] = (
            f"向量{vec_count}+关键词{kw_count}召回 -> "
            f"经验级过滤 -> 返回{len(_kept)} "
            f"(P0:{tier_counts['P0']} P1:{tier_counts['P1']} P2:{tier_counts['P2']}, "
            f"scoped to {kb_id})"
        )

    # Backend already reports rounds/degraded/threshold in its response;
    # we enrich with retrieval transparency but do NOT add our own rounds.
    if isinstance(result, dict):
        result["query_type"] = query_type
        result["adaptive_threshold"] = adaptive
        result["effective_threshold"] = result.get("threshold", threshold)
        # Add match_details and ranking_reason for each experience
        for exp in result.get("experiences", []):
            exp["retrieval_paths"] = ["vector", "keyword"]
            exp["match_details"] = _compute_match_details(query, exp)
            exp["ranking_reason"] = _compute_ranking_reason(exp)

    return _j(result)


@mcp.tool()
async def experience_rerank(query: str, experiences_json: str) -> str:
    """Semantic reranking for experience search results -- multi-dimensional scoring.

    Re-ranks candidate experiences based on: tag overlap, problem match, solution match,
    and credibility (rating + applied_count). This is a lightweight MCP-side tool
    (no backend call). Use after experience_search_smart for final ordering.

    Args:
        query: The original user query
        experiences_json: JSON string of experience list (from search results)

    Returns:
        {success, ranked: [{id, title, scenario, tier, relevance_score, reason,
          vector_score, content_score, rating_avg, applied_count}],
         original_count, reranked_count, query}
    """
    try:
        exps = json.loads(experiences_json)
    except Exception:
        return _j({"success": False, "error": "Invalid experiences_json: not valid JSON"})

    if not exps:
        return _j({"success": True, "ranked": [], "original_count": 0, "reranked_count": 0,
                    "message": "No experiences to rerank"})

    ranked = []
    query_tokens = _tokenize_for_match(query)

    for exp in exps:
        score = 0.0
        reasons = []

        # Tag match (weight: up to 0.45)
        tags = exp.get("tags", [])
        tag_text = " ".join(tags).lower()
        tag_matches = [t for t in query_tokens if t in tag_text]
        if tag_matches:
            score += min(len(tag_matches) * 0.15, 0.45)
            reasons.append("tag-match:" + ",".join(tag_matches[:3]))

        # Problem match (weight: up to 0.3)
        problem = exp.get("problem", "").lower()
        prob_matches = [t for t in query_tokens if t in problem]
        if prob_matches:
            score += min(len(prob_matches) * 0.1, 0.3)
            reasons.append("problem-match")

        # Solution match (weight: up to 0.2)
        solution = exp.get("solution", "").lower()
        sol_matches = [t for t in query_tokens if t in solution]
        if sol_matches:
            score += min(len(sol_matches) * 0.08, 0.2)
            reasons.append("solution-match")

        # Credibility boost (weight: up to 0.25)
        rating = exp.get("rating_avg", 0) or 0
        applied = exp.get("applied_count", 0) or 0
        credibility = min(rating / 5.0 * 0.15, 0.15) + min(applied / 10.0 * 0.1, 0.1)
        score += credibility
        if credibility > 0.15:
            reasons.append("high-credibility(r={},a={})".format(rating, applied))

        ranked.append({
            "id": exp.get("id", ""),
            "title": exp.get("title", ""),
            "scenario": exp.get("scenario", ""),
            "tier": exp.get("tier", "P2"),
            "relevance_score": round(min(score, 1.0), 3),
            "reason": "; ".join(reasons) if reasons else "comprehensive",
            "vector_score": exp.get("vector_score", 0) or 0,
            "content_score": exp.get("content_score", 0) or 0,
            "rating_avg": rating,
            "applied_count": applied,
        })

    # Sort by relevance score descending
    ranked.sort(key=lambda x: (-x["relevance_score"], -x["vector_score"], -x["content_score"]))

    return _j({
        "success": True,
        "ranked": ranked,
        "original_count": len(exps),
        "reranked_count": len(ranked),
        "query": query,
        "hint": "Ranked by multi-dimensional relevance. Use experience_read to verify before acting on top results."
    })


# ============================================================
# EXPERIENCE ENHANCEMENT — E0/E1 Extraction / E3 Draft / E6 Sync / E8 Dashboard / E11 Decay
# ============================================================

@mcp.tool()
async def experience_extract(
    kb_id: str,
    doc_paths: list = None,
    dry_run: bool = True,
    mode: str = "heuristic",
) -> str:
    """E0/E1: Auto-extract experience candidates from KB documents.

    Two modes:
    - mode="heuristic" (default): heuristic rules extract candidate experiences. dry_run=True returns candidate list;
      dry_run=False writes to draft pool for review.
    - mode="prepare": returns an extraction task package (full document text + dedup context + extraction template)
      for the agent to refine with LLM (recommended for critical KBs).

    Typical scenario: scanning for experiences after new documents are ingested; batch learning from a KB.

    Args:
        kb_id: Target KB (UUID or path)
        doc_paths: Optional, scan only specified docs; empty scans all .md in the KB (excluding experience directory)
        dry_run: True=report only (default safe); False=write to draft pool
        mode: heuristic (rule-based extraction) | prepare (returns LLM task package)

    Returns:
        heuristic+dry_run: {success, total_candidates, candidates: [...], hint}
        heuristic+!dry_run: {success, drafts_created, draft_ids}
        prepare: {success, docs_to_extract, documents, existing_scenarios, extraction_template}
    """
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().experience_extract(kb_id, doc_paths, dry_run, mode))


@mcp.tool()
async def experience_drafts_list(kb_id: str) -> str:
    """E3: List the experience draft pool (pending review candidates).

    Drafts are produced by experience_extract(dry_run=False). Agent reviews them, then calls
    experience_draft_approve to publish or experience_draft_reject to reject.

    Returns: {success, count, drafts: [{id, title, scenario, confidence, ...}]}
    """
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().experience_drafts_list(kb_id))


@mcp.tool()
async def experience_draft_read(kb_id: str, draft_id: str) -> str:
    """E3: Read draft details (including extraction evidence, source document).

    Args:
        kb_id: KB ID or path
        draft_id: Draft ID (draft-xxx, from experience_drafts_list)

    Returns: {success, draft: {id, title, problem, solution, key_lessons, source_doc, ...}}
    """
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("draft_id", draft_id)): return err
    return _j(await _client().experience_draft_read(kb_id, draft_id))


@mcp.tool()
async def experience_draft_approve(
    kb_id: str, draft_id: str, edits: dict = None,
) -> str:
    """E3: Approve draft -> formal experience (write index + vector index).

    Optional edits parameter to override fields (passed after agent LLM refinement). After approval, draft is deleted from pool,
    experience is marked auto_extracted=true with extraction_method.

    Args:
        kb_id: KB ID or path
        draft_id: Draft ID
        edits: Optional field overrides, e.g. {"title":"...", "solution":"refined solution", "key_lessons":[...]}

    Returns: {success, approved, experience, exp_id}
    """
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("draft_id", draft_id)): return err
    return _j(await _client().experience_draft_approve(kb_id, draft_id, edits))


@mcp.tool()
async def experience_draft_reject(kb_id: str, draft_id: str, reason: str = "") -> str:
    """E3: Reject draft -> move to rejected/ (retain reject reason for traceability).

    Args:
        kb_id: KB ID or path
        draft_id: Draft ID
        reason: Rejection reason (optional)

    Returns: {success, rejected}
    """
    if (err := _require_kb(kb_id)): return err
    if (err := _require_param("draft_id", draft_id)): return err
    return _j(await _client().experience_draft_reject(kb_id, draft_id, reason))


@mcp.tool()
async def experience_check_stale(kb_id: str = "") -> str:
    """E6: Check consistency between experiences and their related documents.

    Unified entry — replaces the former experience_check_stale /
    experience_check_stale_global pair. Empty kb_id = global check across all KBs;
    a specific kb_id = single-KB check.

    Checks each experience's related_docs:
    - Document updated_at is newer than experience updated_at -> stale (experience needs re-extraction)
    - Document does not exist -> orphan (broken reference)

    Typical scenarios: after document updates, check which experiences are stale; periodic consistency audit.

    Returns (single-KB): {success, total, fresh, stale, orphan, stale_experiences, orphan_experiences}
    Returns (global):    {success, total_experiences, stale, orphan, stale_experiences, orphan_experiences}
    """
    client = _client()
    if not kb_id or not kb_id.strip():
        return _j(await client.experience_check_stale_global())
    if (err := _require_kb(kb_id)): return err
    return _j(await client.experience_check_stale(kb_id))


@mcp.tool()
async def experience_sync_kb(kb_id: str) -> str:
    """E6: Mark entire KB for sync (stale/orphan experiences marked needs_sync).

    After marking, the agent should read each related_doc, re-extract with experience_extract,
    then update_experience to refresh content. This is the "document update -> experience sync" trigger.

    Returns: {success, marked_for_sync, hint}
    """
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().experience_sync_kb(kb_id))


@mcp.tool()
async def experience_dashboard(kb_id: str) -> str:
    """E8: Experience dashboard - KB experience overview aggregate statistics.

    Includes: total count, P0/P1/P2 tiering, category/severity distribution, draft count, stale/orphan count, needs-sync count, top experiences.

    Typical scenarios: assess KB experience coverage and quality; discover experiences needing supplementation or cleanup.

    Returns: {success, total_experiences, by_tier, summary, drafts_pending, stale, orphan, needs_sync}
    """
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().experience_dashboard(kb_id))


@mcp.tool()
async def experience_apply_decay(kb_id: str) -> str:
    """E11: Apply experience decay rules (periodic credibility degradation).

    Rules:
    - stale_unverified: created > 30 days and 0 applications -> flagged (demoted in search)
    - disputed: >= 3 reviews and rating < 2.0 -> flagged (demoted to P2)
    - unvetted: 0 reviews and 0 applications -> flagged (max P1)

    Typical scenarios: periodic freshness maintenance; clean up long-unverified experiences.

    Returns: {success, decayed: {stale_unverified, disputed, unvetted}, total_flagged}
    """
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().experience_apply_decay(kb_id))



# ============================================================
# MEDITATION (Experience Auto-Summarization)
# ============================================================

@mcp.tool()
async def experience_meditation_status(kb_id: str = "") -> str:
    """Get meditation status: scheduler, harness health, circuit breaker, per-KB configs.

    Args:
        kb_id: Optional KB filter; empty returns global status

    Returns: {success, scheduler, harnesses, circuit_breaker, kb_configs}
    """
    if kb_id:
        return _j(await _client().meditation_status(kb_id))
    return _j(await _client().meditation_status())


@mcp.tool()
async def experience_meditation_run(kb_id: str = "", trigger: str = "manual") -> str:
    """Manually trigger a meditation run. Optionally scoped to one KB.

    NON-BLOCKING: returns a task_id immediately; poll with
    experience_meditation_task_status(task_id) for the result.
    The meditation agent (omp/claude) may run for several minutes.

    Args:
        kb_id: Target KB (empty = all enabled KBs)
        trigger: "manual" | "scheduled" | "incremental"

    Returns: {success, status:'running', task_id, kb_id} right away.
    When done, poll experience_meditation_task_status → result holds
    {success, report/experiences/drafts}.
    """
    client = _client()
    meta = {"kb_id": kb_id, "trigger": trigger}

    async def _work():
        return await client.meditation_run(kb_id, trigger)

    task_id = task_registry.submit(_work(), "meditation_run", meta)
    return _running_payload(
        task_id, "meditation_run", {"kb_id": kb_id},
        message="meditation is running; call experience_meditation_task_status to get the result",
    )


@mcp.tool()
async def experience_meditation_task_status(task_id: str) -> str:
    """Check the status of a non-blocking meditation run.

    status is 'running', 'done', or 'error'. When done, result holds the
    meditation report (experiences_created, drafts_created, summary, ...).
    When error, error holds the message. Use this to poll tasks from
    experience_meditation_run.
    """
    rec = task_registry.get(task_id)
    if rec is None:
        return _j({"success": False, "error": f"unknown task_id: {task_id}"})
    view = task_registry.public_view(rec)
    view["success"] = True
    return _j(view)


@mcp.tool()
async def experience_meditation_config_get(kb_id: str) -> str:
    """Get meditation config for a KB.

    Args:
        kb_id: Target KB (UUID or path)

    Returns: {success, kb_id, kb_path, config: {...}, source}
    """
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().meditation_config_get(kb_id))


@mcp.tool()
async def experience_meditation_config_update(kb_id: str, config: dict) -> str:
    """Update meditation config for a KB. Only pass fields to change.

    Args:
        kb_id: Target KB (UUID or path)
        config: Dict of config fields to update, e.g. {"enabled": true, "harness": "claude", "interval_hours": 12}

    Returns: {success, kb_id, kb_path, config}
    """
    if (err := _require_kb(kb_id)): return err
    if not config:
        return _j({"success": False, "error": "config parameter is required"})
    return _j(await _client().meditation_config_update(kb_id, config))


@mcp.tool()
async def experience_meditation_history(kb_id: str = "", limit: int = 20) -> str:
    """List recent meditation runs, optionally filtered by KB.

    Args:
        kb_id: Optional KB filter
        limit: Max results (default 20)

    Returns: {success, count, runs: [{id, kb_id, harness, trigger, status, ...}]}
    """
    return _j(await _client().meditation_history(kb_id, limit))

# ============================================================
# BACKEND STATUS
# ============================================================

@mcp.tool()
async def backend_status() -> str:
    """Get backend service health and MinerU OCR engine status."""
    return _j(await _client().backend_status())


@mcp.tool()
async def kb_project_status(scope: str = "runtime") -> str:
    """Full project service status.

    scope="runtime" (default): backend/web ports listening + HTTP health checks,
    Neo4j bolt/http ports, MinerU availability, per-service PIDs, and shared log
    file paths. Returns a one-line `summary` plus a per-service `services` dict.
    `ready` is True only when backend AND web are HTTP-healthy.

    scope="setup": Check whether the project is SET UP and ready to start services.
    Verifies .env exists, backend/web are initialized, and backend .venv + web
    node_modules are installed. Returns `ready_to_start` plus a list of `problems`
    and the exact `fix` command (`ragctl setup`)."""
    if scope == "setup":
        return _j(project_manager.preflight())
    data = await asyncio.to_thread(project_manager.project_status)
    return _j(data)


@mcp.tool()
async def kb_project_start(backend: bool = True, web: bool = True, neo4j: bool = False,
                           mode: str = "", wait: bool = False) -> str:
    """Silently start project services. HEADLESS on every OS and every mode —
    NO terminal/console window opens (dev behaves identically to prod).
    stdout+stderr are redirected to the shared log files that ragctl and the
    Tauri desktop console also read (backend/logs/desktop-stdout.log,
    web/logs/desktop-stdout.log). View via `ragctl logs <svc>` or Tauri.

    Args:
      backend: start the FastAPI backend (default True)
      web: start the Nuxt web server (default True)
      neo4j: start Neo4j via `docker compose up -d neo4j` (default False; needs Docker)
      mode: override APP_MODE "dev"|"prod" (default "" = current env)
      wait: if True, block until backend+web are HTTP-healthy or ~45s timeout
            (default False — returns immediately after launch; poll kb_project_status)

    Fails fast with a `preflight` block if the project isn't set up yet (missing
    .env / deps). Services already listening are skipped (idempotent).
    """
    data = await asyncio.to_thread(
        lambda: project_manager.start_project(
            backend=backend, web=web, neo4j=neo4j, mode=mode, wait=wait,
        ),
    )
    return _j(data)


@mcp.tool()
async def kb_project_update(check_only: bool = False, force: bool = False,
                            no_deps: bool = False, restart: bool = False,
                            show_version: bool = False) -> str:
    """Check GitHub for a newer version of the project and optionally pull it.
    Delegates to `ragctl update` (single source of truth for version compare +
    git pull + optional deps reinstall).

    Modes:
    - show_version=True: Show local project version (VERSION file + git SHA)
      compared with the latest GitHub release. Does NOT pull.
    - check_only=True: dry-run — report only, never pull (default False)
    - check_only=False: pull the update

    Safety:
      - Refuses to pull over a dirty worktree unless force=True
      - Prefer check_only=True first to preview

    Args:
      check_only: dry-run — report only, never pull (default False)
      force: pull even if versions look equal / worktree is dirty
      no_deps: after pull, skip `ragctl deps` reinstall
      restart: after pull, run `ragctl up --force` to reload services
      show_version: show local vs remote version without pulling (default False)
    """
    if show_version:
        data = await asyncio.to_thread(
            lambda: project_manager.project_version(local_only=False),
        )
        return _j(data)
    data = await asyncio.to_thread(
        lambda: project_manager.project_update(
            check_only=check_only, force=force, no_deps=no_deps, restart=restart,
        ),
    )
    return _j(data)


# ============================================================
# VECTOR SEARCH & TWO-STAGE PRECISION SEARCH
# ============================================================

@mcp.tool()
async def kb_search_vector(query: str, kb_id: str = "", top_k: int = 5,
                            score_threshold: float = 0.0,
                            balance_kbs: bool = False,
                            slim: bool = False,
                            wait_budget_ms: float = 5000.0,
                            doc_paths: "list | None" = None) -> str:
    """Vector semantic search for document chunks.

    Args:
        query: Query text
        kb_id: Limit to specific KB; empty means cross-KB
        top_k: Number of results to return
        score_threshold: Minimum cosine similarity threshold (0~1); <=0 uses backend default (0.35). Lower to recall more chunks
        balance_kbs: Whether to balance results across KBs in cross-KB search (default False). True prevents large KBs from dominating results
        slim: true → each hit carries only a 240-char snippet instead of the
              full chunk — the verification gate (kb_laya_judge reference mode)
              fetches real content server-side anyway, so screening runs keep
              the agent context small
        wait_budget_ms: Max time to wait on backend vector stage (default 5000ms); sync work may continue after timeout.
        doc_paths: Optional list of document paths (e.g. chosen by a catalogue
              route or a hierarchical scope) to restrict the vector search to.
              Paths are normalized to forward slashes.

    Returns:
        {success, results: [{content, score, doc_path, chunk_index, kb_id}]}
    """
    if not query.strip():
        return _j({"success": False, "error": "query must not be empty"})
    if not isinstance(wait_budget_ms, (int, float)) or not math.isfinite(wait_budget_ms) or wait_budget_ms < 0:
        return _j({"success": False, "status": 400, "error": "wait_budget_ms must be finite and non-negative"})
    client = _client()
    if kb_id and kb_id.strip() and not await _kb_exists(client, kb_id):
        return _j({"success": False, "error": f"knowledge base not found: {kb_id}"})
    # ENSURE-1b (2026-12-15): the HTTP timeout must cover the backend wait
    # budget. The MCP client default is 30s; with wait_budget_ms=120000 the
    # request still timed out at 30s on a cold backend (measured: probe attempt
    # "HTTP request timed out" ×2 then capacity_exhausted while the timed-out
    # backend jobs still occupied the admission slots). Give the HTTP call the
    # wait budget plus a small margin; never shorter than the client default.
    import kb_client.client as _kbclient_mod
    http_timeout = max(getattr(_kbclient_mod, "HTTP_TIMEOUT", 30),
                       float(wait_budget_ms) / 1000.0 + 15.0)
    result = await client.vector_search(query, kb_id, top_k, score_threshold, balance_kbs,
                                        wait_budget_ms=wait_budget_ms, timeout=http_timeout,
                                        doc_paths=([str(p).replace("\\", "/") for p in doc_paths]
                                                   if doc_paths else None))
    # Normalize doc_path separators and deduplicate (backend may return backslash/forward-slash variants)
    if isinstance(result, dict) and result.get("success"):
        raw_results = _filter_active(result.get("results", []))
        seen = {}
        for r in raw_results:
            if isinstance(r, dict) and r.get("doc_path"):
                norm_path = r["doc_path"].replace("\\", "/")
                r["doc_path"] = norm_path
                key = (norm_path, r.get("chunk_index", 0))
                if key not in seen or r.get("score", 0) > seen[key].get("score", 0):
                    seen[key] = r
        result["results"] = list(seen.values())
        result["count"] = len(result["results"])
        if slim:
            for r in result["results"]:
                c = str(r.get("content") or "")
                r["content"] = c[:240] + ("…" if len(c) > 240 else "")
    return _j(result)


@mcp.tool()
async def kb_search_two_stage(
    query: str,
    kb_id: str = "",
    stage1_top_k: int = 20,
    stage2_top_k: int = 5,
    enable_graph_expansion: bool = True,
    score_threshold: float = 0.0,
    balance_kbs: bool = False,
    slim: bool = False,
    graph_budget_ms: float | None = None,
    vector_budget_ms: float | None = None,
    supplement_budget_ms: float = 2000.0,
    response_budget_ms: float = 15000.0,
) -> str:
    """Two-stage precision search: first broad search to locate candidate documents, then vector fine-search for chunks.

    Recommended as the preferred tool for agents - more precise than pure vector search, reduces hallucination risk.

    Args:
        query: User question
        kb_id: Limit to specific KB; empty means cross-KB
        stage1_top_k: Number of candidate documents in Stage 1
        stage2_top_k: Number of chunks per document in Stage 2
        enable_graph_expansion: Whether to enable graph neighbor expansion
        score_threshold: Vector similarity threshold (0~1); <=0 uses backend default (0.35)
        balance_kbs: Whether to balance results across KBs in cross-KB search (default False). True prevents large KBs from dominating
        slim: true → stage2 hits carry only a 240-char snippet (verification gate kb_laya_judge reference mode fetches real content server-side)
        graph_budget_ms/vector_budget_ms: Optional backend stage budgets (milliseconds); omitted values use backend defaults of 1000/5000ms. Not hard request deadlines.
        supplement_budget_ms: Maximum wait for optional cross-KB vector supplement in milliseconds.
        response_budget_ms: Approximate MCP HTTP wait budget; supplement only receives the remaining time after primary retrieval.

    Returns:
        {success, stage1: {candidates}, stage2: {results}, total_results}
        When cross-KB search results come from <2 distinct KBs (BM25 blind spot),
        an auto-upgrade supplementary vector search is appended as _cross_kb_fallback.
    """
    if not query.strip():
        return _j({"success": False, "error": "query must not be empty"})
    budgets = {
        "graph_budget_ms": graph_budget_ms,
        "vector_budget_ms": vector_budget_ms,
        "supplement_budget_ms": supplement_budget_ms,
        "response_budget_ms": response_budget_ms,
    }
    for name, value in budgets.items():
        if value is None and name in {"graph_budget_ms", "vector_budget_ms"}:
            continue
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            return _j({"success": False, "error": f"{name} must be a finite non-negative number",
                       "status": 400})
    if response_budget_ms <= 0:
        return _j({"success": False, "error": "response_budget_ms must be greater than zero",
                   "status": 400})

    tool_started = time.monotonic()
    deadline = tool_started + response_budget_ms / 1000
    client = _client()
    try:
        async with asyncio.timeout(response_budget_ms / 1000):
            if kb_id and kb_id.strip() and not await _kb_exists(client, kb_id):
                return _j({"success": False, "error": f"knowledge base not found: {kb_id}"})
            # Give initial retrieval the remaining response budget. Supplement
            # consumes only whatever is left after this call actually returns.
            initial_wait = max(0.001, deadline - time.monotonic())
            async with asyncio.timeout(initial_wait):
                result = await client.two_stage_search(
                    query, kb_id, stage1_top_k, stage2_top_k, enable_graph_expansion,
                    score_threshold, balance_kbs,
                    graph_budget_ms=budgets["graph_budget_ms"],
                    vector_budget_ms=budgets["vector_budget_ms"],
                    timeout=initial_wait,
                )
    except TimeoutError:
        return _j({"success": False, "status": 504, "error_kind": "timeout",
                   "error": "two-stage search exceeded response wait budget",
                   "degraded": True, "degraded_reason": "two_stage_http_timeout",
                   "note": "The retrieval wait ended; synchronous backend work may still be running; stage budgets are not a total deadline."})
    # KbClient converts httpx.TimeoutException into this structured result
    # instead of raising it. Handle that contract before treating failures as
    # ordinary backend errors or (worse) empty search results.
    if _is_http_timeout(result):
        timeout_error = ("two-stage search HTTP request timed out"
                         if result.get("error_kind") == "timeout"
                         else "two-stage search returned HTTP 504")
        return _j({"success": False, "status": 504, "error_kind": "timeout",
                   "error": timeout_error,
                   "degraded": True, "degraded_reason": "two_stage_http_timeout",
                   "timeout_type": result.get("timeout_type"),
                   "note": "The HTTP wait ended; synchronous backend work may still be running; stage budgets are not a total deadline."})
    # Normalize paths and deduplicate stage2 results (keyword+graph sources may produce separator variants)
    if isinstance(result, dict) and result.get("success"):
        stage2 = result.get("stage2", {})
        if isinstance(stage2, dict):
            raw_results = _filter_active(stage2.get("results", []))
            seen = {}
            for r in raw_results:
                if isinstance(r, dict) and r.get("doc_path"):
                    norm_path = r["doc_path"].replace("\\", "/")
                    r["doc_path"] = norm_path
                    key = (norm_path, r.get("chunk_index", 0))
                    if key not in seen or r.get("score", 0) > seen[key].get("score", 0):
                        seen[key] = r
            deduped = list(seen.values())
            # FIX: cap total results at stage2_top_k so the parameter actually
            # controls result count (previously returned up to top_k*candidates).
            deduped = deduped[:stage2_top_k]
            if slim:
                for r in deduped:
                    c = str(r.get("content") or "")
                    r["content"] = c[:240] + ("…" if len(c) > 240 else "")
            stage2["results"] = deduped
            if "total_results" in stage2:
                stage2["total_results"] = len(deduped)
            if "total_results" in result:
                result["total_results"] = len(deduped)
            result["stage2"] = stage2
    # P2.1: Auto-upgrade for cross-KB BM25 blind spot.
    # When searching across all KBs with empty kb_id and the two-stage
    # results come from <2 distinct KBs, run a supplementary vector search
    # with balance_kbs=True to surface semantically relevant docs from
    # other KBs that BM25 missed.
    if not kb_id and result.get("success") and not balance_kbs:
        stage2 = result.get("stage2", {})
        results = stage2.get("results", []) if isinstance(stage2, dict) else []
        distinct_kbs = set(r.get("kb_id") for r in results if r.get("kb_id"))
        if len(distinct_kbs) < 2 and results:
            remaining_ms = (deadline - time.monotonic()) * 1000
            wait_ms = min(supplement_budget_ms, remaining_ms)
            if wait_ms > 0 and remaining_ms > 0:
                try:
                    async with asyncio.timeout(wait_ms / 1000):
                        supplement = await _client().vector_search(
                            query, kb_id="", top_k=max(stage2_top_k, 5),
                            score_threshold=score_threshold, balance_kbs=True,
                            timeout=wait_ms / 1000, wait_budget_ms=wait_ms,
                        )
                    if _is_http_timeout(supplement):
                        result["_cross_kb_fallback"] = {
                            "triggered": False, "degraded": True,
                            "reason": "supplement_http_timeout",
                            "status": 504, "error_kind": "timeout",
                            "timeout_type": supplement.get("timeout_type"),
                            "budget_ms": wait_ms,
                        }
                    elif supplement.get("success") and supplement.get("retrieval", {}).get("degraded"):
                        result["_cross_kb_fallback"] = {
                            "triggered": False, "degraded": True,
                            "reason": supplement["retrieval"].get("degraded_reasons", ["supplement_degraded"]),
                            "budget_ms": wait_ms,
                        }
                    elif supplement.get("success") and supplement.get("count", 0) > 0:
                        result["_cross_kb_fallback"] = {
                            "triggered": True,
                            "reason": f"BM25 stage1 returned results from only {len(distinct_kbs)} KB(s); supplementing with balanced vector search",
                            "supplement_count": supplement.get("count", 0),
                            "supplement": supplement.get("results", []),
                            "budget_ms": wait_ms,
                        }
                    elif not supplement.get("success"):
                        result["_cross_kb_fallback"] = {
                            "triggered": False, "degraded": True,
                            "reason": "supplement_failed",
                            "budget_ms": wait_ms,
                        }
                except TimeoutError:
                    result["_cross_kb_fallback"] = {
                        "triggered": False, "degraded": True,
                        "reason": "supplement_wait_budget_exhausted",
                        "status": 504, "error_kind": "timeout",
                        "budget_ms": wait_ms,
                    }
            else:
                result["_cross_kb_fallback"] = {
                    "triggered": False, "degraded": True,
                    "reason": "supplement_budget_exhausted",
                    "status": 504, "error_kind": "timeout", "budget_ms": 0,
                }
            if result.get("_cross_kb_fallback", {}).get("degraded"):
                retrieval = result.setdefault("retrieval", {})
                retrieval["degraded"] = True
                reasons = retrieval.setdefault("degraded_reasons", [])
                if "cross_kb_supplement_incomplete" not in reasons:
                    reasons.append("cross_kb_supplement_incomplete")
    return _j(result)


# ============================================================
# HYBRID ORCHESTRATION — server-side P1–P5 (plan 阶段 1)
# One MCP call replaces the executor's 8-turn P0–P6 dance: dual-lane
# fetch, merge+cap, Laya judge batches, doc-level cut, top reads —
# all machine-side, zero LLM rounds. The knowledgebase-hybrid SKILL.md
# keeps the manual P0–P6 spine only as the exploration path.
# ============================================================

def _hyb_tokens(text: str) -> set:
    """Bilingual keyword tokens: latin words + CJK bigrams (desc overlap ranking)."""
    import re
    t = (text or "").lower()
    toks = set(re.findall(r"[a-z0-9]{2,}", t))
    cjk = re.findall(r"[\u4e00-\u9fff]", t)
    toks |= {cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)}
    return toks


def _hyb_norm(p: str) -> str:
    return (p or "").replace("\\", "/")


# ── 阶段 4：库三态生命周期（active/archived/quarantined）──
# 状态落盘 storage/tree-file-system/.kb-states.json；检索 lane 硬过滤
# 非 active 库（归档=退出检索，数据不动，可随时恢复）。kb_list 保持
# 全量可见（管理面），只有检索路径被过滤。

_KB_STATES_VALID = {"active", "archived", "quarantined"}


def _kb_states() -> dict:
    try:
        p = Path(__file__).resolve().parents[1] / "storage" / "tree-file-system" / ".kb-states.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 状态读不到按全 active 处理
        pass
    return {}


def _kb_inactive_ids() -> set:
    """黑名单语义：archived/quarantined 的 kb_id 集合（不在表中 = active）。"""
    states = _kb_states()
    return {kb for kb, st in states.items() if st != "active"} if states else set()


def _filter_active(results: list) -> list:
    """过滤掉 archived/quarantined 库的检索结果（无状态文件=全放行）。"""
    inactive = _kb_inactive_ids()
    if not inactive:
        return results
    return [r for r in results if (r.get("kb_id") or "") not in inactive]


@mcp.tool()
async def kb_admin_set_state(kb_id: str, state: str, reason: str = "") -> str:
    """Set a knowledge base lifecycle state: active | archived | quarantined.

    archived/quarantined KBs exit every retrieval lane (hybrid orchestrator,
    vector, two-stage) — their data stays on disk and is restorable by setting
    the state back to active. kb_list keeps showing them for management.
    """
    state = state.strip().lower()
    if state not in _KB_STATES_VALID:
        return _j({"success": False, "error": f"state must be one of {sorted(_KB_STATES_VALID)}"})
    p = Path(__file__).resolve().parents[1] / "storage" / "tree-file-system" / ".kb-states.json"
    states = {}
    try:
        if p.exists():
            states = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        states = {}
    states[kb_id] = state
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(states, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[kb-admin] {kb_id[:8]}… → {state} {('('+reason+')') if reason else ''}", file=sys.stderr)
    return _j({"success": True, "kb_id": kb_id, "state": state, "reason": reason})


@mcp.tool()
async def kb_hybrid_search(query: str, kb_scope: str = "", top_k: int = 30,
                           candidate_cap: int = 12, judge_batch: int = 6,
                           read_top: int = 5, enable_judge: bool = False,
                           score_threshold: float = 0.35) -> str:
    """One-call serial hybrid retrieval: dual-lane candidates → merge+cap →
    optional Laya judge (batched ≤6) → doc-level cut → top reads. Returns the
    full evidence structure; the calling agent only synthesizes the answer.

    By default the Laya evidence gate is OFF: lane-merged candidates are kept
    in rank order and the top candidates are read (measured 2026-12-15: Laya
    admission at 0.5 lowers gold coverage and answer accuracy in the recorded
    and live experiments). Pass enable_judge=true to use the legacy Laya path.

    Args:
        query: user question
        kb_scope: optional kb_id/path/name to restrict both lanes
        top_k: vector lane wide-net size (default 30)
        candidate_cap: merged candidates cap before judging (both-lane docs
            always kept, then vector top8, then catalog top4; pre_filtered
            count is reported — never a silent drop)
        judge_batch: refs per kb_laya_judge call (≤6, measured stdio limit)
        read_top: how many top kept docs get a full kb_doc_read (≤2000 chars)
        enable_judge: false (default) = deterministic lane merge without a
            passage gate; true = legacy REAL Laya admission gate at 0.5
        score_threshold: vector lane threshold (default 0.35)

    Returns:
        {success, lanes:{vector_docs,catalog_docs}, merge:{merged,from_both,
        from_vector_only,from_catalog_only,pre_filtered}, judge:{enabled,gate,
        batches,scored,errors}, cut:{kept:[{doc_path,kb_id,score}],dropped},
        reads:[{doc_path,content}], elapsed_s, report}
    """
    t0 = time.time()
    if not query.strip():
        return _j({"success": False, "error": "query must not be empty"})
    client = _client()
    qtok = _hyb_tokens(query)
    inactive_ids = _kb_inactive_ids()

    # Resolve the requested scope to a KB row + descendants. The catalogue
    # lane previously matched kb_scope literally, so a parent scope listed only
    # the parent's direct docs (often zero) and a leaf scope hid siblings.
    kbs = await client.kb_list()
    kb_rows = kbs.get("knowledgeBases") or kbs.get("catalog") or []
    scope_row = None
    scope_ids: set[str] = set()
    if kb_scope:
        scope_row = next((k for k in kb_rows
                          if kb_scope in (k.get("kbId") or k.get("kb_id"),
                                          k.get("path"), k.get("name"))), None)
        if scope_row is None:
            # /api/kb/catalog omits nested sub-KBs. Fall back to the MCP
            # catalogue (tree-aware) so a leaf UUID resolves to its parent.
            try:
                full = json.loads(await kb_list(lightweight=True))
                kb_rows = full.get("catalog") or full.get("knowledgeBases") or kb_rows
            except Exception:
                pass
            scope_row = next((k for k in kb_rows
                              if kb_scope in (k.get("kbId") or k.get("kb_id"),
                                              k.get("path"), k.get("name"))), None)
        if scope_row:
            scope_ids.add(scope_row.get("kbId") or scope_row.get("kb_id"))
            changed = True
            while changed:
                changed = False
                for k in kb_rows:
                    kid = k.get("kbId") or k.get("kb_id")
                    if kid and kid not in scope_ids and (k.get("parentId") or k.get("parent_id")) in scope_ids:
                        scope_ids.add(kid)
                        changed = True

    # ── P1a vector lane (refs only) ──
    vec = await client.vector_search(query, kb_scope, top_k, score_threshold, True)
    vec_docs: dict = {}
    scope_fallback = ""
    if isinstance(vec, dict) and vec.get("success"):
        for r in vec.get("results", []):
            if (r.get("kb_id") or "") in inactive_ids:
                continue
            dp = _hyb_norm(r.get("doc_path", ""))
            key = (r.get("kb_id"), dp)
            sc = float(r.get("score", 0) or 0)
            if dp and (key not in vec_docs or sc > vec_docs[key]):
                vec_docs[key] = sc
    top_vec = max(vec_docs.values()) if vec_docs else 0.0
    if kb_scope and scope_row and (not vec_docs or top_vec < 0.5):
        parent_id = scope_row.get("parentId") or scope_row.get("parent_id") or ""
        if parent_id:
            fb = await client.vector_search(query, parent_id, top_k, score_threshold, True)
            if isinstance(fb, dict) and fb.get("success"):
                for r in fb.get("results", []):
                    if (r.get("kb_id") or "") in inactive_ids:
                        continue
                    dp = _hyb_norm(r.get("doc_path", ""))
                    key = (r.get("kb_id"), dp)
                    sc = float(r.get("score", 0) or 0)
                    if dp and (key not in vec_docs or sc > vec_docs[key]):
                        vec_docs[key] = sc
            if vec_docs:
                scope_fallback = "parent"

    # ── P1b/P2 catalog lane: every ACTIVE shelf, keyword-overlap ranked ──
    cat_docs: list = []
    for kb in kb_rows:
        kb_id = kb.get("kbId") or kb.get("kb_id")
        if (kb_id or "") in inactive_ids:
            continue
        if kb_scope:
            if scope_ids:
                if kb_id not in scope_ids:
                    continue
            elif kb_scope not in (kb_id, kb.get("path"), kb.get("name")):
                continue
        docs = await client.kb_get_documents(kb_id)
        for d in (docs.get("documents") or []):
            name = d.get("name") or ""
            desc = d.get("description") or ""
            overlap = len(qtok & _hyb_tokens(name + " " + desc))
            dp = _hyb_norm(d.get("path") or name)
            if dp:
                cat_docs.append({"kb_id": kb_id, "kb_path": kb.get("path"),
                                 "doc_path": dp, "overlap": overlap})

    # ── P3 merge on (kb_id, doc_path) with lane provenance ──
    merged: dict = {}
    for (kb_id, dp), sc in vec_docs.items():
        merged[(kb_id, dp)] = {"kb_id": kb_id, "doc_path": dp,
                               "lane": "vector", "vector_score": round(sc, 4)}
    for c in cat_docs:
        key = (c["kb_id"], c["doc_path"])
        if key in merged:
            merged[key]["lane"] = "both"
            merged[key]["catalog_overlap"] = c["overlap"]
        else:
            merged[key] = {**c, "lane": "catalog"}

    vec_rank = {k: i for i, k in enumerate(
        sorted(vec_docs, key=lambda k: -vec_docs[k]))}
    for m in merged.values():
        m["vec_rank"] = vec_rank.get((m["kb_id"], m["doc_path"]))
        m["agreed"] = bool(m["lane"] == "both" or m.get("catalog_overlap", 0) >= 2
                           or (m["vec_rank"] is not None and m["vec_rank"] < 3))
    both = [m for m in merged.values() if m["lane"] == "both"]
    vec_only = sorted((m for m in merged.values() if m["lane"] == "vector"),
                      key=lambda m: -m["vector_score"])
    cat_only = sorted((m for m in merged.values() if m["lane"] == "catalog"),
                      key=lambda m: -m["overlap"])
    kept = (both + vec_only[:8] + cat_only[:4])[: max(candidate_cap, 1)]
    pre_filtered = len(merged) - len(kept)
    n_both = len(both)
    n_vec = sum(1 for m in merged.values() if m["lane"] == "vector")
    n_cat = sum(1 for m in merged.values() if m["lane"] == "catalog")

    result = {
        "success": True, "query": query,
        "lanes": {"vector_docs": len(vec_docs), "catalog_docs": len(cat_docs)},
        "scope": {"requested": kb_scope or None,
                  "resolved_ids": sorted(scope_ids) if scope_ids else None,
                  "fallback": scope_fallback or None},
        "merge": {"merged": len(merged), "from_both": n_both, "from_vector_only": n_vec,
                  "from_catalog_only": n_cat, "pre_filtered": pre_filtered,
                  "judged_candidates": [m["doc_path"] for m in kept]},
    }

    # ── P4 judge: refs mode, batches ≤6, sequential (machine lock inside) ──
    survivors: list = []
    judge_errors: list = []
    batches = 0
    if enable_judge and kept:
        refs = [{"kb_id": m["kb_id"], "doc_path": m["doc_path"]} for m in kept]
        for i in range(0, len(refs), max(judge_batch, 1)):
            batch = refs[i:i + max(judge_batch, 1)]
            batches += 1
            raw = await kb_laya_judge(
                query=query, documents=json.dumps(batch, ensure_ascii=False),
                criterion="evidence", threshold=0.5)
            d = json.loads(raw) if isinstance(raw, str) else raw
            survivors.extend(d.get("survivors", []))
            judge_errors.extend(d.get("errors", []))
        result["judge"] = {"batches": batches, "scored": len(survivors),
                           "errors": judge_errors,
                           "real_engine": not judge_errors}
    else:
        result["judge"] = {
            "enabled": False, "gate": "none", "batches": 0, "scored": 0,
            "errors": [], "real_engine": False,
            "note": "Laya judge disabled (default); lane-merged candidates kept in rank order",
        }

    # ── P4b doc-level cut: best − 0.10, top-5 floor ──
    # Cross-domain anchor guard (Phase-3): the cut anchor must be set by an
    # IN-DOMAIN doc — vector-lane members (semantic relevance) or docs whose
    # path shares query tokens. Measured: lithium docs scored 0.919 on a PV
    # question; anchoring on them cut the truly-relevant EVA/POE docs whose
    # paths carry none of the query keywords.
    kept_docs, low_docs, dropped = {}, {}, []
    if not enable_judge:
        # Deterministic no-gate cut: keep the lane-merge order (both-lane docs
        # first, then vector top8, then catalog top4) up to candidate_cap.
        ordered = []
        for m in kept:
            key = (m.get("kb_id"), _hyb_norm(m.get("doc_path", "")))
            sc = m.get("vector_score")
            if sc is None:
                sc = min(0.99, 0.1 * float(m.get("catalog_overlap") or 0))
            kept_docs[key] = float(sc)
            ordered.append(key)
        for m in merged.values():
            key = (m.get("kb_id"), _hyb_norm(m.get("doc_path", "")))
            if key not in kept_docs:
                low_docs[key] = float(m.get("vector_score") or 0)
        dropped = [{"kb_id": k[0], "doc_path": k[1], "score": round(v, 4)}
                   for k, v in low_docs.items()]
        kept_sorted = [(k, kept_docs[k]) for k in ordered[:max(candidate_cap, 1)]]
    else:
        best_by_doc: dict = {}
        for s in survivors:
            key = (s.get("kb_id"), _hyb_norm(s.get("doc_path", "")))
            sc = float(s.get("score", 0) or 0)
            if key not in best_by_doc or sc > best_by_doc[key]:
                best_by_doc[key] = sc
        # 阶段 3 定稿：相对切割 margin 0.15（跨域膨胀实测 ~0.9 vs 域内 0.78-0.88，
        # 0.10 会误切域内中分段）+ kept 硬上限 candidate_cap（排序截断控上下文，
        # top-5 floor 保关键中分段）。pre_filtered/kept 总数都进结果供审计。
        agreed_map = {m["doc_path"]: m for m in kept if m.get("agreed")}
        if best_by_doc:
            cut_line = max(best_by_doc.values()) - 0.15
            for k, v in best_by_doc.items():
                # agreed（双信号：lane=both/目录重叠≥2/向量rank<3）按绝对阈值存活，
                # 不受相对切割约束——复用 retain_docs 的 agreed_keys 实测语义
                # （双独立召回信号 outrank 分布相关切割）。
                is_agreed = any(k[1].endswith(dp) or dp.endswith(k[1])
                                for dp in agreed_map)
                if v >= max(0.5, cut_line if not is_agreed else 0.0):
                    kept_docs[k] = v
                else:
                    low_docs[k] = v
            for k, v in sorted(best_by_doc.items(), key=lambda x: -x[1])[:5]:
                kept_docs[k] = kept_docs.get(k, v)
            if len(kept_docs) > max(candidate_cap, 1):
                over = sorted(kept_docs.items(), key=lambda x: -x[1])[max(candidate_cap, 1):]
                for k, _ in over:
                    low_docs[k] = kept_docs.pop(k)
            dropped = [{"kb_id": k[0], "doc_path": k[1], "score": round(v, 4)}
                       for k, v in low_docs.items() if k not in kept_docs]
        kept_sorted = sorted(kept_docs.items(), key=lambda x: -x[1])
    result["cut"] = {
        "kept": [{"kb_id": k[0], "doc_path": k[1], "score": round(v, 4)}
                 for k, v in kept_sorted],
        "dropped": dropped,
    }

    # ── P5 top reads (≤2000 chars each) ──
    reads = []
    for (kb_id, dp), sc in kept_sorted[: max(read_top, 0)]:
        try:
            r = await client.kb_doc_read(kb_id=kb_id, doc_path=dp, max_chars=2000)
            reads.append({"kb_id": kb_id, "doc_path": dp, "score": round(sc, 4),
                          "content": (r.get("content") or "") if isinstance(r, dict) else ""})
        except Exception as exc:  # noqa: BLE001 — read failure must not kill the result
            reads.append({"kb_id": kb_id, "doc_path": dp, "score": round(sc, 4),
                          "error": str(exc)[:160]})
    result["reads"] = reads
    result["elapsed_s"] = round(time.time() - t0, 2)
    result["report"] = (f"lanes vec={len(vec_docs)} cat={len(cat_docs)} → merged {len(merged)} "
                        f"(both {n_both}/vec {n_vec}/cat {n_cat}) → candidates {len(kept)} "
                        f"(gate={'laya' if enable_judge else 'none'}, batches {batches}) → "
                        f"kept {len(kept_docs)}, dropped {len(dropped)} "
                        f"→ read top {len(reads)}; pre_filtered {pre_filtered}")
    return _j(result)


@mcp.tool()
async def kb_hier_search(query: str, kb_scope: str = "", top_k: int = 12,
                         candidate_cap: int = 12, stage1_top_k: int = 20,
                         stage2_top_k: int = 5, score_threshold: float = 0.35,
                         enable_graph_expansion: bool = True,
                         route_top_docs: int = 5,
                         escalate_below: float = 0.45,
                         max_chunk_chars: int = 2000) -> str:
    """Guarded hierarchical retrieval (GHR v1): scope-aware chunk evidence, no Laya gate.

    Steps:
      1. Resolve `kb_scope` (UUID/path/name) and its descendant sub-KBs.
      2. Catalogue route: rank documents in the resolved scope by keyword
         overlap with name + description; the top `route_top_docs` become a
         soft focus set (never an exclusion set).
      3. Chunk evidence: run `two_stage_search` (BM25+graph coarse documents ->
         vector fine chunks) and `vector_search` inside the scope, plus a
         `vector_search` restricted to the catalogue route docs; merge chunk
         hits with RRF provenance.
      4. Guarded escalation: if the scoped result is empty or its best chunk
         score is below `escalate_below`, repeat retrieval once on the parent
         KB (if any), otherwise globally; record `scope_fallback`.
      5. Return full chunk content with doc_path / chunk_index / sources / RRF
         for citation. No Laya call and no document-head truncation.

    Args:
        query: user question
        kb_scope: optional kb_id / path / name; parent scopes include child KBs
        top_k: chunk result target (default 12)
        candidate_cap: maximum chunks returned (default 12)
        stage1_top_k / stage2_top_k: two-stage coarse/fine sizes
        score_threshold: vector/two-stage similarity threshold (default 0.35)
        enable_graph_expansion: pass through to two_stage_search
        route_top_docs: number of catalogue route documents to focus on
        escalate_below: best-score threshold under which scope escalation runs
        max_chunk_chars: per-chunk content cap (default 2000)
    """
    if not query.strip():
        return _j({"success": False, "error": "query must not be empty"})
    numeric = {"top_k": top_k, "candidate_cap": candidate_cap,
               "stage1_top_k": stage1_top_k, "stage2_top_k": stage2_top_k,
               "score_threshold": score_threshold, "route_top_docs": route_top_docs,
               "escalate_below": escalate_below, "max_chunk_chars": max_chunk_chars}
    for name, value in numeric.items():
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            return _j({"success": False, "status": 400,
                       "error": f"{name} must be a finite non-negative number"})
    client = _client()
    qtok = _hyb_tokens(query)
    inactive_ids = _kb_inactive_ids()

    # ── 1. Resolve scope (tree-aware, same lookup as kb_hybrid_search) ──
    try:
        kbs = await client.kb_list()
    except Exception as exc:  # noqa: BLE001
        kbs = {}
        kbs_error = f"{type(exc).__name__}: {exc}"[:200]
    else:
        kbs_error = None
    kb_rows = (kbs.get("knowledgeBases") if isinstance(kbs, dict) else None) or []
    scope_row = None
    scope_ids: set[str] = set()
    if kb_scope:
        scope_row = next((k for k in kb_rows
                          if kb_scope in (k.get("kbId") or k.get("kb_id"),
                                          k.get("path"), k.get("name"))), None)
        if scope_row is None:
            try:
                full = json.loads(await kb_list(lightweight=True))
                kb_rows = full.get("catalog") or full.get("knowledgeBases") or kb_rows
            except Exception:  # noqa: BLE001
                pass
            scope_row = next((k for k in kb_rows
                              if kb_scope in (k.get("kbId") or k.get("kb_id"),
                                              k.get("path"), k.get("name"))), None)
        if scope_row is not None:
            sid = scope_row.get("kbId") or scope_row.get("kb_id")
            if sid:
                scope_ids.add(sid)
                changed = True
                while changed:
                    changed = False
                    for k in kb_rows:
                        kid = k.get("kbId") or k.get("kb_id")
                        if (kid and kid not in scope_ids
                                and (k.get("parentId") or k.get("parent_id")) in scope_ids):
                            scope_ids.add(kid)
                            changed = True
    scope_not_found = bool(kb_scope) and scope_row is None
    scope_id = ("" if scope_row is None else
                (scope_row.get("kbId") or scope_row.get("kb_id")
                 or scope_row.get("path") or kb_scope))

    # ── 2. Catalogue route: query-vs-metadata keyword overlap in scope ──
    route_rows: list[dict] = []
    if scope_ids:
        for k in kb_rows:
            kid = k.get("kbId") or k.get("kb_id")
            if not kid or kid not in scope_ids or kid in inactive_ids:
                continue
            try:
                docs = await client.kb_get_documents(kid)
            except Exception:  # noqa: BLE001 — route is advisory
                continue
            for d in (docs.get("documents") or []) if isinstance(docs, dict) else []:
                name = d.get("name") or ""
                desc = d.get("description") or ""
                dp = _hyb_norm(d.get("path") or d.get("doc_path") or name)
                if not dp:
                    continue
                overlap = len(qtok & _hyb_tokens(name + " " + desc))
                route_rows.append({"kb_id": kid, "doc_path": dp,
                                   "name": name, "overlap": overlap})
    seen_route: dict = {}
    for r in route_rows:
        key = (r["kb_id"], r["doc_path"])
        if key not in seen_route or r["overlap"] > seen_route[key]["overlap"]:
            seen_route[key] = r
    route_sorted = sorted(seen_route.values(), key=lambda r: (-r["overlap"], r["doc_path"]))
    positive_route = [r for r in route_sorted if r["overlap"] > 0]
    route_paths = [r["doc_path"] for r in positive_route[:max(int(route_top_docs), 0)]]

    # ── 3. Chunk-level retrieval across three lanes (no Laya) ──
    errors: list[dict] = []
    if kbs_error:
        errors.append({"lane": "catalogue", "error": kbs_error})
    lanes_n: dict[str, int] = {}

    async def _collect(label: str, coro) -> list:
        try:
            data = await coro
        except Exception as exc:  # noqa: BLE001
            errors.append({"lane": label, "error": f"{type(exc).__name__}: {exc}"[:200]})
            return []
        if not isinstance(data, dict) or data.get("success") is False:
            if isinstance(data, dict):
                errors.append({"lane": label, "error": str(data.get("error") or "failed")[:200]})
            return []
        if label == "two_stage":
            return (data.get("stage2") or {}).get("results") or []
        return data.get("results") or []

    async def _retrieve(kbid: str):
        jobs = [
            ("two_stage", _collect("two_stage", client.two_stage_search(
                query, kb_id=kbid, stage1_top_k=int(stage1_top_k),
                stage2_top_k=int(stage2_top_k),
                enable_graph_expansion=enable_graph_expansion,
                score_threshold=score_threshold, balance_kbs=True))),
            ("vector", _collect("vector", client.vector_search(
                query, kb_id=kbid, top_k=max(int(top_k) * 2, 20),
                score_threshold=score_threshold, balance_kbs=True))),
        ]
        if route_paths and kbid == (scope_id or ""):
            jobs.append(("catalogue_route", _collect("catalogue_route", client.vector_search(
                query, kb_id=kbid, top_k=max(int(top_k), 5),
                score_threshold=score_threshold, balance_kbs=False,
                doc_paths=route_paths))))
        values = await asyncio.gather(*[job[1] for job in jobs])
        return [(job[0], rows) for job, rows in zip(jobs, values)]

    lane_lists = await _retrieve(scope_id)
    for label, rows in lane_lists:
        lanes_n[label] = lanes_n.get(label, 0) + len(rows)

    def _merge(lists_in: list) -> list:
        chunks: dict = {}
        for label, rows in lists_in:
            for rank, r in enumerate(rows):
                if not isinstance(r, dict):
                    continue
                dp = _hyb_norm(r.get("doc_path") or "")
                if not dp:
                    continue
                kb = r.get("kb_id") or ""
                if kb and kb in inactive_ids:
                    continue
                key = (kb, dp, r.get("chunk_index", 0))
                e = chunks.get(key)
                if e is None:
                    e = {"content": r.get("content") or "", "doc_path": dp,
                         "chunk_index": r.get("chunk_index", 0), "kb_id": kb,
                         "score": 0.0, "rrf": 0.0, "sources": [],
                         "stage1_score": r.get("stage1_score")}
                    chunks[key] = e
                try:
                    sc = float(r.get("score") or 0.0)
                except (TypeError, ValueError):
                    sc = 0.0
                if sc > e["score"]:
                    e["score"] = sc
                if (r.get("content") and
                        len(str(r.get("content"))) > len(str(e["content"] or ""))):
                    e["content"] = r["content"]
                if label not in e["sources"]:
                    e["sources"].append(label)
                e["rrf"] += 1.0 / (60.0 + rank + 1.0)
                if e.get("stage1_score") is None and r.get("stage1_score") is not None:
                    e["stage1_score"] = r.get("stage1_score")
        return list(chunks.values())

    merged = _merge(lane_lists)
    scope_fallback = "scope_not_found" if scope_not_found else None
    best = max((m["score"] for m in merged), default=0.0)
    if (not merged or best < escalate_below) and kb_scope:
        target = None
        if scope_row is not None:
            parent_id = scope_row.get("parentId") or scope_row.get("parent_id") or ""
            if parent_id and parent_id not in inactive_ids:
                target = parent_id
                scope_fallback = "parent"
        if target is None:
            target = ""
            scope_fallback = "global"
        if target != scope_id:
            extra = await _retrieve(target)
            for label, rows in extra:
                lanes_n[label + "_escalated"] = len(rows)
                lane_lists.append((label + "_escalated", rows))
            merged = _merge(lane_lists)
            best = max((m["score"] for m in merged), default=0.0)

    merged.sort(key=lambda x: (-x["rrf"], -x["score"], x["doc_path"], x["chunk_index"]))
    results = []
    for e in merged[:max(int(candidate_cap), 1)]:
        content = str(e.get("content") or "")
        if len(content) > max_chunk_chars:
            content = content[:int(max_chunk_chars)]
        item = {"content": content, "doc_path": e["doc_path"],
                "chunk_index": e["chunk_index"], "kb_id": e["kb_id"],
                "score": round(float(e["score"]), 4),
                "rrf": round(float(e["rrf"]), 6), "sources": e["sources"]}
        if e.get("stage1_score") is not None:
            item["stage1_score"] = e["stage1_score"]
        results.append(item)
    return _j({
        "success": True,
        "policy": "ghr-v1",
        "query": query,
        "scope": {"requested": kb_scope or None,
                  "resolved_id": scope_id or None,
                  "resolved_name": (scope_row or {}).get("name") if scope_row else None,
                  "descendant_ids": sorted(scope_ids) if scope_ids else None},
        "route": {
            "candidate_docs": [{"kb_id": r["kb_id"], "doc_path": r["doc_path"],
                                "overlap": r["overlap"]}
                               for r in route_sorted[:max(int(route_top_docs), 0)]],
            "selected_docs": route_paths,
            "note": "catalogue route is a soft focus set; retrieval is never restricted to it",
        },
        "retrieval": {"lanes": lanes_n, "scope_fallback": scope_fallback,
                      "degraded": bool(errors), "errors": errors,
                      "best_score": round(best, 4)},
        "results": results,
        "count": len(results),
        "citation_contract": (
            "Answer ONLY from the returned chunks; cite doc_path + chunk_index and "
            "quote the text verbatim; if no chunk answers the question, say the "
            "knowledge base does not contain the answer."),
    })


@mcp.tool()
async def kb_reindex(kb_id: str = "", force: bool = False) -> str:
    """Rebuild vector index and knowledge graph. Empty kb_id rebuilds all.

    force=True forces rebuild of all documents (including already indexed ones).

    NON-BLOCKING: returns a task_id immediately; poll with kb_task_status(task_id).
    For small KBs this finishes in seconds; for large KBs (50+ docs, force=True) it
    can take minutes (re-embedding all documents). The result includes a post-reindex
    verification that confirms the vector index is queryable.
    """
    client = _client()
    meta = {"kb_id": kb_id, "force": force}

    async def _work():
        result = await client.reindex(kb_id, force)
        # Post-reindex verification: if KB was specified and documents were processed,
        # run a quick search to confirm the index is actually usable
        processed = result.get("total_indexed") or result.get("total_docs", 0)
        if kb_id and result.get("success") and processed > 0:
            docs = await client.kb_get_documents(kb_id)
            doc_list = docs.get("documents", []) if isinstance(docs, dict) else []
            if doc_list and len(doc_list) > 0:
                first_doc = doc_list[0]
                test_query = first_doc.get("name", "").replace(".md", "").replace("-", " ")[:60]
                if test_query.strip():
                    verify = await client.vector_search(test_query, kb_id=kb_id, top_k=1)
                    if verify.get("success") and verify.get("count", 0) > 0:
                        result["_verify"] = "ok"
                    else:
                        result["_verify"] = "WARNING: vector search returned 0 results after reindex — index may be corrupted"
        return result

    task_id = task_registry.submit(_work(), "kb_reindex", meta)
    return _running_payload(task_id, "kb_reindex", {"kb_id": kb_id, "force": force},
                            message="reindex is running; call kb_task_status to get the result")


@mcp.tool()
async def kb_index_document(kb_id: str = "", doc_path: str = "", doc_id: str = "", doc_name: str = "", description: str = "", content: str = "") -> str:
    """Index a single document (vector + BM25 by default). Stores document content (or existing document) into the vector database and records vector_index in metadata.

    Graph note: the backend index_document endpoint defaults to skip_graph=True
    for this tool, so graph_stats comes back EMPTY here — the document graph is
    built at organize stage via kb_graph_build(kb_id, force=true). The
    `graph_doc_id` field in vector_index is only the prospective node id.

    Two invocation modes:
    1. Provide doc_id (document UUID) -> auto-resolves kb_id and doc_path
    2. Provide kb_id + doc_path -> direct usage

    Used to manually trigger vector index construction for a document. If content is provided, it is used directly; otherwise auto-reads from storage.
    After indexing, records vector_index information (collection, chunks, etc.) in .knowledge-base.yml for the corresponding document.
    Also rebuilds BM25 keyword index so subsequent two-stage search can locate this document.

    **Atomic**: ONLY indexes (vector + BM25 + YAML metadata writeback).
    Does NOT create or modify the document file itself.

    Args:
        kb_id: Knowledge base ID or path (optional in doc_id mode)
        doc_path: Relative path of the document within the KB (optional in doc_id mode)
        doc_id: Document UUID (from .knowledge-base.yml); when provided, auto-resolves the above two
        doc_name: Document name
        description: Document description
        content: Document body content; auto-reads from file if empty

    Returns:
        {success, vector_index: {collection, chunk_id_prefix, total_chunks, graph_doc_id}, graph_stats: {entities, relations}}
    """
    return _j(await _client().index_document(kb_id, doc_path, doc_name, description, content, doc_id))


@mcp.tool()
async def kb_batch_index(
    kb_id: str,
    doc_paths: list,
    force: bool = False,
) -> str:
    """Batch index documents (vector + graph).

    Builds vector index and knowledge graph index for multiple documents in a KB at once.
    Updates vector_index metadata in .knowledge-base.yml after indexing.

    Args:
        kb_id: Knowledge base ID or path
        doc_paths: List of relative document paths (e.g. ["doc1.md", "doc2.md"])
        force: Whether to overwrite existing index

    Returns:
        {success, indexed: [...], skipped: [...], errors: [...], total_indexed}
    """
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().batch_index_documents(kb_id, doc_paths, force))


@mcp.tool()
async def kb_search_stats(kb_id: str = "") -> str:
    """Vector index statistics. View each knowledge base's index status in the vector database.

    Args:
        kb_id: Optional, limit to specific KB; empty returns all

    Returns:
        {success, stats: {collections: [{collection, chunk_count}]}}
    """
    return _j(await _client().search_stats(kb_id))


@mcp.tool()
async def kb_cleanup_orphan_collections(dry_run: bool = True) -> str:
    """Detect and clean up orphan/duplicate vector collections (vector index residue from deleted/renamed KBs).

    Orphan collections waste space and slow down cross-KB search (observed: 27 collections vs 10 KBs).
    This tool: 1) Lists all collections in the vector store 2) Recursively identifies all KBs (top-level + sub-KBs) 3) Compares to find orphans/duplicates 4) Reports or cleans.

    ⚠️ Sub-KB safety protection: recursively reads .tree-fs.json to collect all isKnowledgeBase nodes (including sub-KBs),
    so sub-KB UUID collections are NOT misidentified as orphans. This fixes the early-version incident where polymer sub-KB vectors were accidentally deleted.

    Classification:
    - **orphan**: collection key does not match any KB (top-level or sub-KB) UUID/path/name (including test residue zzz_*/test*)
    - **duplicate**: KB has both kb_{UUID} and kb_{path} collections (historical index naming split)

    Args:
        dry_run: True=detect only (default, safe); False=execute cleanup (irreversible)

    Returns:
        dry_run=True:  {success, total_collections, top_kb_count, sub_kb_count, valid_collections, orphan_count, duplicate_count, reclaimable_chunks, orphans[], duplicates[], hint}
        dry_run=False: {success, cleaned_count, cleaned_ok, cleaned[]}
    """
    client = _client()
    # 1. All collections in vector store
    stats = await client.search_stats("")
    collections = (stats.get("stats", {}) or {}).get("collections", []) if isinstance(stats, dict) else []
    all_col_names = {c.get("collection", "") for c in collections}

    # 2. All current KBs (UUID + path + name) - recursive, includes sub-KBs to avoid accidental deletion
    kb_data = await client.kb_list()
    top_kbs = (kb_data.get("knowledgeBases", []) if isinstance(kb_data, dict) else [])
    uuid_to_kb = {}  # id -> {kbId, path, name, _sub?}
    for kb in top_kbs:
        if kb.get("kbId"):
            uuid_to_kb[kb["kbId"]] = kb
    top_kb_count = len(uuid_to_kb)

    # Recursively read .tree-fs.json, collect all isKnowledgeBase nodes (sub-KBs)
    # ⚠️ kb_list only returns top-level KBs; sub-KBs (independent isKnowledgeBase folders)
    #    use sub-KB UUID and must be included in the valid set, otherwise they are misidentified as orphans and wrongly deleted (root cause of 2026-07-13 PVA incident)
    tree = await client.fs_get_tree()
    sub_kb_count = 0
    def _collect_kb_nodes(nodes):
        nonlocal sub_kb_count
        if not isinstance(nodes, list):
            return
        for n in nodes:
            if not isinstance(n, dict):
                continue
            if n.get("isKnowledgeBase") or n.get("is_knowledge_base"):
                nid = n.get("id") or n.get("node_id")
                npath = n.get("path") or n.get("name")
                if nid and nid not in uuid_to_kb:
                    uuid_to_kb[nid] = {"kbId": nid, "path": npath, "name": npath, "_sub": True}
                    sub_kb_count += 1
            _collect_kb_nodes(n.get("children", []))
    tree_list = tree if isinstance(tree, list) else ([tree] if isinstance(tree, dict) else [])
    _collect_kb_nodes(tree_list)

    # path/name -> uuid mapping (includes sub-KBs), used for path-form collection judgment
    path_to_uuid = {}
    for uid, kb in uuid_to_kb.items():
        if kb.get("path"):
            path_to_uuid[kb["path"]] = uid
        if kb.get("name"):
            path_to_uuid[kb["name"]] = uid

    # 3. Classify (sub-KB UUIDs are now in uuid_to_kb, will not be misidentified as orphans)
    orphans = []
    duplicates = []
    for c in collections:
        name = c.get("collection", "")
        if not name.startswith("kb_"):
            continue
        key = name[3:]
        chunks = c.get("chunk_count", 0)
        if key in uuid_to_kb:
            continue  # Valid UUID collection (top-level KB or sub-KB)
        if key in path_to_uuid:
            uid = path_to_uuid[key]
            if f"kb_{uid}" in all_col_names:
                uid_chunks = next((cc.get("chunk_count", 0) for cc in collections if cc.get("collection") == f"kb_{uid}"), 0)
                duplicates.append({
                    "collection": name, "key": key, "chunk_count": chunks,
                    "is_duplicate": True,  # 删除时只删 path-named 版，绝不碰 UUID 真数据
                    "note": f"Duplicate: KB already has UUID collection kb_{uid}({uid_chunks} chunks)"
                })
            # else: path collection without UUID version, keep as valid
        else:
            kl = key.lower()
            note = "test residue" if (key.startswith("zzz_") or "test" in kl or "move_test" in kl) else "orphan: no matching KB"
            orphans.append({"collection": name, "key": key, "chunk_count": chunks, "note": note})

    total = len(collections)
    reclaimable = sum(o["chunk_count"] for o in orphans) + sum(d["chunk_count"] for d in duplicates)

    if dry_run:
        return _j({
            "success": True, "dry_run": True,
            "total_collections": total,
            "top_kb_count": top_kb_count,
            "sub_kb_count": sub_kb_count,
            "valid_collections": total - len(orphans) - len(duplicates),
            "orphan_count": len(orphans), "duplicate_count": len(duplicates),
            "reclaimable_chunks": reclaimable,
            "orphans": orphans, "duplicates": duplicates,
            "hint": "Use dry_run=False to execute cleanup (irreversible). For duplicate collections, confirm the UUID version covers its chunks before cleaning.",
        })

    # Actual cleanup
    # ⚠️ duplicate 清理只删 path-named 版（path_only=True）：库仍存在且持有 UUID
    # 真数据时，delete_kb_vectors(key) 会把 UUID 版一并删掉（2026-07-31 事故：
    # kb_Materials-Science/kb_Energy-Batteries 的 714/548 chunks 被误删）。
    cleaned = []
    for o in orphans + duplicates:
        key = o["key"]
        r = await client.delete_kb_vectors(key, path_only=bool(o.get("is_duplicate")))
        ok = bool(r.get("success")) if isinstance(r, dict) else False
        cleaned.append({"collection": o["collection"], "key": key, "note": o.get("note", ""), "deleted": ok})
    return _j({
        "success": True, "dry_run": False,
        "cleaned_count": len(cleaned),
        "cleaned_ok": sum(1 for c in cleaned if c["deleted"]),
        "reclaimed_chunks": reclaimable,
        "cleaned": cleaned,
    })


@mcp.tool()
async def kb_graph_search(keyword: str, node_type: str = "all", limit: int = 20) -> str:
    """Search nodes in the knowledge graph by keyword (name/path/label).

    Unified entry for graph node search — replaces the former
    kb_graph_search / kb_graph_search_kbs / kb_graph_search_tags trio.

    Args:
        keyword: Search term.
        node_type: "all" (default) runs document+kb+tag in parallel and merges;
                   "document", "kb", or "tag" runs a single node-type search.
        limit: Max results per node type.

    Returns:
        node_type="all": {success, keyword, documents, kbs, tags, counts}
        specific node_type: the raw backend response for that node type.
    """
    client = _client()
    if node_type == "document":
        return _j(await client.graph_search(keyword, limit))
    if node_type == "kb":
        return _j(await client.graph_search_kbs(keyword, limit))
    if node_type == "tag":
        return _j(await client.graph_search_tags(keyword, limit))
    # "all" — run all three and merge under typed keys
    docs, kbs, tags = await asyncio.gather(
        client.graph_search(keyword, limit),
        client.graph_search_kbs(keyword, limit),
        client.graph_search_tags(keyword, limit),
    )
    # Helper: extract list from backend response (backend uses type-specific keys: documents/kbs/tags)
    def _extract(resp, key):
        if isinstance(resp, list):
            return resp
        if isinstance(resp, dict):
            return resp.get(key, resp.get("results", []))
        return []

    docs_list = _extract(docs, "documents")
    kbs_list = _extract(kbs, "kbs")
    tags_list = _extract(tags, "tags")
    return _j({
        "success": True,
        "keyword": keyword,
        "documents": docs_list,
        "kbs": kbs_list,
        "tags": tags_list,
        "counts": {
            "documents": len(docs_list),
            "kbs": len(kbs_list),
            "tags": len(tags_list),
        },
    })


@mcp.tool()
async def kb_graph_stats() -> str:
    """Return knowledge graph statistics and Neo4j availability.

    Response includes node/edge counts, relationship distribution, and
    a `neo4j_available` boolean (health probe, never throws)."""
    stats = await _client().graph_stats()
    try:
        health = await _client().graph_health()
    except Exception:
        health = {"available": False}
    if isinstance(stats, dict):
        # graph_health() returns the full {"success":..., "health":{...}} envelope;
        # unwrap the inner health object to read the actual availability flag.
        inner = health.get("health", health) if isinstance(health, dict) else {}
        if not isinstance(inner, dict):
            inner = {}
        stats["neo4j_available"] = inner.get("available", False)
    return _j(stats)


@mcp.tool()
async def kb_graph_document(doc_path: str, limit: int = 50) -> str:
    """View a single document's knowledge graph: document info, tags, related documents, cross-KB connections.

    Finds all graph information for the document in Neo4j by its path.
    Returns: {document, tags, related_documents, cross_kb_links, ...}"""
    if (err := _require_param("doc_path", doc_path)): return err
    return _j(await _client().graph_document(doc_path, limit))


@mcp.tool()
async def kb_graph_document_related(doc_path: str, limit: int = 20) -> str:
    """Return documents related to a given document (based on same KB / shared tags / description similarity)."""
    if (err := _require_param("doc_path", doc_path)): return err
    return _j(await _client().graph_document_related(doc_path, limit))


@mcp.tool()
async def kb_graph_kb_overview(kb_id: str) -> str:
    """KB-level graph overview: document statistics, tag distribution, related KBs, top related documents.

    View the overall graph state of a knowledge base and discover its core documents and connections."""
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().graph_kb_overview(kb_id))


@mcp.tool()
async def kb_graph_build(kb_id: str = "", force: bool = False) -> str:
    """Build the document relationship graph for one KB (kb_id given) or all KBs (kb_id empty).

    Unified entry — replaces the former kb_graph_build_kb / kb_graph_build_all pair.
    Empty kb_id builds graphs for every KB (cross-KB shared tags form cross-KB connections);
    a specific kb_id builds only that KB.

    NON-BLOCKING: returns a task_id immediately; poll with kb_task_status(task_id).
    For small KBs this finishes in seconds; for large KBs (50+ docs) it can take a minute+.

    Iterates documents' metadata (name, description, tags) and builds RELATED_TO
    relationships via shared tags / same KB / description similarity. Does NOT read
    document content.
    force=True: clear and rebuild; force=False: incremental (skip already-indexed documents).

    Returns (per-KB): {docs_processed, docs_skipped, total_relations, errors, ...}
    Returns (all):    {total_top_kbs, kbs: [{kb_id, docs_processed, ...}], ...}

    Note: total_relations counts relations CREATED this run. When force=false and all
    docs are already indexed, total_relations is 0 but the graph IS populated — verify
    with kb_graph_document(doc_path) or kb_graph_kb_overview(kb_id).
    """
    client = _client()
    if kb_id and kb_id.strip():
        if (err := _require_kb(kb_id)): return err
    meta = {"kb_id": kb_id, "force": force}

    async def _work():
        if not kb_id or not kb_id.strip():
            return await client.graph_build_all(force)
        return await client.graph_build_kb(kb_id, force)

    task_id = task_registry.submit(_work(), "kb_graph_build", meta)
    return _running_payload(task_id, "kb_graph_build", {"kb_id": kb_id},
                            message="graph build is running; call kb_task_status to get the result")


@mcp.tool()
async def kb_graph_cross_kb_documents(min_kbs: int = 2, limit: int = 50) -> str:
    """Discover cross-knowledge-base bridge documents - documents connected to >= min_kbs different KBs.

    These documents are the backbone connecting different knowledge bases.
    Returns: {documents: [{name, path, kb_id, tags, related_kb_count}], ...}"""
    return _j(await _client().graph_cross_kb_documents(min_kbs, limit))


@mcp.tool()
async def kb_graph_document_paths(doc_a: str, doc_b: str, max_depth: int = 4) -> str:
    """Find the shortest relationship path between two documents (via RELATED_TO relationship chains).

    Shows how documents are connected through shared tags/same KB and other relationship chains.
    Returns: {paths: [{doc_path, reasons, hops}], path_count}"""
    if (err := _require_param("doc_a", doc_a)): return err
    if (err := _require_param("doc_b", doc_b)): return err
    return _j(await _client().graph_document_paths(doc_a, doc_b, max_depth))


@mcp.tool()
async def kb_graph_central_documents(kb_id: str, top_n: int = 20) -> str:
    """Find the most central documents in a KB (by RELATED_TO degree centrality).

    These are the core documents of the KB, useful for understanding the main topic structure.
    Returns: {documents: [{name, path, degree, total_weight}], ...}"""
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().graph_central_documents(kb_id, top_n))


@mcp.tool()
async def kb_graph_delete_document(doc_path: str) -> str:
    """Delete a single document's graph data (shared entities preserved, only removes this document's contribution)."""
    if (err := _require_param("doc_path", doc_path)): return err
    return _j(await _client().graph_delete_document(doc_path))


@mcp.tool()
async def kb_graph_delete_kb(kb_id: str) -> str:
    """Delete an entire KB's graph data (cross-KB shared entities preserved)."""
    if (err := _require_kb(kb_id)): return err
    return _j(await _client().graph_delete_kb(kb_id))


# ---------- Laya/Jev engine gate (librarian & hybrid retrieval lanes) ----------

_LAYA_WORKER_URL = os.environ.get("LAYA_WORKER_URL", "http://127.0.0.1:8791")


def _worker_judge(manifest: dict, timeout: float = 600.0) -> dict | None:
    """POST the manifest to the resident laya-worker. Returns the verdict dict,
    or None when the worker is unreachable (caller falls back to spawn)."""
    import urllib.request
    try:
        req = urllib.request.Request(
            f"{_LAYA_WORKER_URL}/judge",
            data=json.dumps(manifest, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 — worker down/busy → spawn fallback
        return None


def _laya_judge_impl(query: str, documents: list, criterion: str,
                     threshold: float, max_segment_chars: int,
                     max_evidence_chars: int) -> str:
    """Segment + score the supplied documents with the REAL local Laya engine.

    Shells out to the librarian's complete_recall.py under backend/.venv
    (the MinerU env hosting laya + GPU torch) — fail-closed: a missing
    interpreter/output yields status=error, never an implicit pass.
    """
    import subprocess
    import tempfile
    repo = Path(__file__).resolve().parents[1]
    py = repo / "backend" / ".venv" / "Scripts" / "python.exe"
    if not py.exists():
        py = repo / "backend" / ".venv" / "bin" / "python"
    cr = (repo / ".claude" / "skills" / "knowledgebase-librarian"
          / "scripts" / "complete_recall.py")
    if not py.exists() or not cr.exists():
        return _j({"status": "error", "real_engine": False, "survivors": [],
                   "evidence_pack": "",
                   "errors": [{"error": f"missing {'interpreter' if not py.exists() else 'complete_recall.py'}"}]})
    manifest = {"query": query, "engine": "laya", "criterion": criterion,
                "threshold": threshold, "max_segment_chars": max_segment_chars,
                "max_evidence_chars": max_evidence_chars,
                "doc_relative_margin": 0.10, "doc_top_k_floor": 3,
                "require_lexical_anchor": True,
                "knowledge_bases": [], "documents": documents}
    # ── 阶段 2：常驻 laya-worker 优先（模型常驻，单批 1-2s）──
    # worker 不可达时静默回退 spawn 模式（fail-closed 语义不变）。
    # 注意 impl 的输出契约 = run_manifest 原始 dict（status 在 jev 子键里），
    # worker 返回的就是同一 shape，原样回传即可。
    worker_verdict = _worker_judge(manifest)
    if isinstance(worker_verdict, dict) and "jev" in worker_verdict:
        return _j(worker_verdict)
    with tempfile.TemporaryDirectory() as td:
        inp = Path(td) / "manifest.json"
        outp = Path(td) / "verdict.json"
        inp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        try:
            # stdin=DEVNULL 必须: 子进程继承 MCP stdio 管道会在 Windows 上阻塞
            # (实测 900s 超时); 判卷引擎不读 stdin。
            env = dict(os.environ)
            env.setdefault("PYTHONUTF8", "1")
            proc = subprocess.run(
                [str(py), str(cr), "--input", str(inp), "--output", str(outp)],
                capture_output=True, text=True, timeout=900, cwd=str(repo),
                stdin=subprocess.DEVNULL, env=env)
        except subprocess.TimeoutExpired:
            return _j({"status": "error", "real_engine": False, "survivors": [],
                       "evidence_pack": "",
                       "errors": [{"error": "laya_judge_timeout_900s"}]})
        if not outp.exists():
            return _j({"status": "error", "real_engine": False, "survivors": [],
                       "evidence_pack": "",
                       "errors": [{"error": f"judge exited {proc.returncode}",
                                   "stderr": (proc.stderr or "")[-400:]}]})
        return outp.read_text(encoding="utf-8")


# Serialize Laya judge invocations: each call spawns a GPU torch subprocess
# (~1-2 GB commit). Measured 2026-09-28 (OMP mode-B test): an agent retry loop
# fired 5 concurrent judges → 5 torch processes → commit exhaustion
# (WinError 1455) → engine fail-closed machine-wide. One judge at a time.
_laya_judge_lock = asyncio.Lock()


@mcp.tool()
async def kb_laya_judge(query: str, documents: "list | str", criterion: str = "auto",
                        threshold: float = 0.5,
                        max_evidence_chars: int = 40000,
                        include_text: bool = False,
                        relevance_check: bool = True,
                        relevance_threshold: float = 0.45) -> str:
    """REAL Laya evidence gate for retrieval flows (librarian/hybrid lanes).

    Segments every supplied document and scores every segment with the local
    Laya engine (GPU, fail-closed): noul >= threshold survives; missing model
    or bad scores reject the candidate.

    ⭐ Reference mode (preferred — keeps document text out of the agent
    context): each documents entry may be just {"kb_id", "doc_path"} (or
    {"doc_id"}) WITHOUT content — this tool fetches every body ITSELF
    server-side, judges, and returns only survivor provenance + the merged
    evidence_pack. Full fetch failure on every reference = unavailable
    (fail-closed). Pass content explicitly only for text that did not come
    from the KB (e.g. an inline snippet).

    Args:
        query: the retrieval question.
        documents: JSON array string. Preferred entry shape: {"kb_id", "doc_path"}
                   (reference mode); legacy {"kb_id","doc_path","content"} still
                   works (content given = no fetch).
        criterion: auto (intent heuristic) | evidence (lookup/factual) | instance (enumeration).
        threshold: survival threshold, default 0.5.
        max_evidence_chars: char cap of the returned evidence_pack.
        include_text: false (default) → survivors carry provenance + score only
                   (compact, safe for thin host bridges that truncate large tool
                   results); true → survivors also carry segment text and the
                   full per-segment result_list is included.

    Returns: {status, real_engine, criterion, threshold, candidate_count,
    scored_count, survivor_count, docs_with_yes, survivors[] (provenance +
    score), evidence_pack (merged content — the ONE full-content return),
    fetch_errors[], errors[]} — the engine verdict is final. result_list
    (every scored segment, with text) only with include_text=true.
    """
    # documents accepts a native list OR a JSON-encoded array string (double
    # encoding was a measured agent trap: single-backslash Windows paths die
    # in the inner json.loads and the generic error read as "engine down").
    criterion_in = (criterion or "auto").strip().lower()
    if criterion_in not in {"auto", "evidence", "instance"}:
        return _j({"status": "bad_request", "error_kind": "bad_request",
                   "real_engine": False, "survivors": [], "evidence_pack": "",
                   "errors": [{"error": f"invalid criterion: {criterion!r}",
                               "error_kind": "bad_request",
                               "hint": "criterion must be auto, evidence, or instance"}]})
    criterion = criterion_in
    if isinstance(documents, str):
        try:
            docs = json.loads(documents)
        except Exception as exc:
            return _j({"status": "bad_request", "error_kind": "bad_request",
                       "real_engine": False, "survivors": [],
                       "evidence_pack": "",
                       "errors": [{"error": f"bad documents: {exc}",
                                   "error_kind": "bad_request",
                                   "hint": ("documents must be a JSON array of "
                                            "{kb_id, doc_path} objects; use forward "
                                            "slashes in doc_path (Windows backslashes "
                                            "are illegal JSON escapes when unescaped)")}]})
    else:
        docs = documents
    if not isinstance(docs, list):
        return _j({"status": "bad_request", "error_kind": "bad_request",
                   "real_engine": False, "survivors": [], "evidence_pack": "",
                   "errors": [{"error": "documents must be a JSON array of objects",
                               "error_kind": "bad_request"}]})
    docs = [d for d in docs if isinstance(d, dict)]
    # Normalize Windows backslash separators so the web-layer doc resolver and
    # JSON round-trips both accept the path (forward slashes resolve identically).
    for d in docs:
        if isinstance(d.get("doc_path"), str) and "\\" in d["doc_path"]:
            d["doc_path"] = d["doc_path"].replace("\\", "/")

    # ── Reference mode ──────────────────────────────────────────────────────
    # Entries may carry {kb_id, doc_path} (or doc_id) WITHOUT content: the
    # server fetches each body ITSELF so raw document text never enters the
    # calling agent's context. Only the merged evidence_pack + survivor
    # provenance come back (once, at the end). Fetch failures are fail-closed:
    # the affected document is dropped and reported in errors.
    fetch_errors: list = []
    need = [d for d in docs if not (d.get("content") or "").strip()]
    if need:
        sem = asyncio.Semaphore(4)

        async def _fetch(d: dict):
            async with sem:
                try:
                    dp = d.get("doc_path", "")
                    if dp and "/" in dp:
                        # Web layer resolves prefixed paths via `path`; the
                        # kb_id+doc_path combo 400s there (param drift, 2026-11-15).
                        # limit is lines: a huge limit lets max_chars (not the
                        # 200-line default) bound the fetched body — otherwise a
                        # long document's evidence after line 200 is never judged.
                        r = await _client().kb_doc_read(
                            path=dp, max_chars=40000, limit=100000)
                    else:
                        r = await _client().kb_doc_read(
                            kb_id=d.get("kb_id", ""), doc_path=dp,
                            doc_id=d.get("doc_id", ""), max_chars=40000, limit=100000)
                except Exception as exc:  # noqa: BLE001
                    return d, None, str(exc)[:160]
                if isinstance(r, dict) and r.get("success") and (r.get("content") or "").strip():
                    return d, r.get("content"), None
                return d, None, str((r or {}).get("error") or "empty content")[:160]

        for d, content, err in await asyncio.gather(*[_fetch(d) for d in need]):
            if content:
                d["content"] = content
            else:
                fetch_errors.append({"doc_path": d.get("doc_path") or d.get("doc_id") or "",
                                     "error": f"fetch failed: {err}"})
        docs = [d for d in docs if (d.get("content") or "").strip()]
        if not docs and fetch_errors:
            return _j({"status": "unavailable", "real_engine": False, "survivors": [],
                       "evidence_pack": "",
                       "errors": [{"error": "all reference fetches failed (fail-closed)"}] + fetch_errors})

    # ── 独立相关性预检（BGE-M3，跨语言）────────────────────────────────────
    # Laya 是单语证据模型：中文 query 对英文库会把 0.9 量级的 "yes" 洒到
    # 不相关文档（BUG-04）。这里先用平台多语向量给「库内是否存在相关文档」
    # 一个独立判定：无文档过阈值 → 直接拒答，不进入 Laya；有文档过阈值 →
    # 只用这些文档判卷，并按向量相关度重排 survivor（门控分数不再决定排序）。
    # 向量通道不可用时跳过预检（保持旧行为），响应里如实标注。
    relevance: dict[str, float] = {}
    relevance_error = ""
    if relevance_check and docs:
        paths = [str(d.get("doc_path") or "") for d in docs if d.get("doc_path")]
        kb_ids = {str(d.get("kb_id") or "") for d in docs if d.get("kb_id")}
        # doc_path 常是裸文件名（gan.md），而 Chroma 元数据是全路径；用 doc_paths
        # 过滤会全部失配（实测 relevance=空）。单一 KB 时按 kb_id 检索，再把
        # 命中同时按全路径和 basename 建索引。
        scope_kb = next(iter(kb_ids)) if len(kb_ids) == 1 else ""
        if paths:
            try:
                vr = await _client().vector_search(
                    query, kb_id=scope_kb,
                    top_k=max(20, len(paths) * 5),
                    score_threshold=0.01)
                if isinstance(vr, dict) and vr.get("success"):
                    for hit in vr.get("results") or []:
                        p = str(hit.get("doc_path") or "").replace("\\", "/")
                        if not p:
                            continue
                        score = float(hit.get("score") or 0.0)
                        relevance[p] = max(relevance.get(p, 0.0), score)
                        base = p.rsplit("/", 1)[-1]
                        relevance["@" + base] = max(relevance.get("@" + base, 0.0), score)
                else:
                    relevance_error = str((vr or {}).get("error") or "vector_search_failed")[:160]
            except Exception as exc:  # noqa: BLE001 — 预检失败不阻断 Laya
                relevance_error = str(exc)[:160]
        if relevance:
            def _rel(d: dict) -> float:
                p = str(d.get("doc_path") or "").replace("\\", "/")
                return max(relevance.get(p, 0.0),
                           relevance.get("@" + p.rsplit("/", 1)[-1], 0.0))
            relevant = [d for d in docs if _rel(d) >= relevance_threshold]
            if not relevant and len(kb_ids) == 1:
                top = sorted(((k, v) for k, v in relevance.items() if not k.startswith("@")),
                             key=lambda kv: -kv[1])[:8]
                return _j({
                    "status": "not_found", "real_engine": True,
                    "engine": "laya+bge-m3", "criterion": criterion,
                    "threshold": threshold,
                    "relevance_threshold": relevance_threshold,
                    "reason": "no_relevant_document",
                    "scored_count": 0, "survivor_count": 0, "docs_with_yes": 0,
                    "survivors": [], "evidence_pack": "",
                    "relevance": [{"doc_path": p, "score": round(s, 4)}
                                  for p, s in top],
                    "note": ("BGE-M3 found no document above relevance_threshold; "
                             "refused before Laya scoring."),
                })
            if relevant:
                # 单 KB：只用相关文档判卷；跨 KB：保留全部文档，相关度仅用于排序
                # （全局 top-k 可能没覆盖所有候选，不能据此丢弃文档）。
                if len(kb_ids) == 1:
                    docs = relevant
            for d in docs:
                d["_relevance"] = _rel(d)

    # ── 阶段 2+多任务修复：常驻 worker 优先，且**跳过机器文件锁** ──
    # worker 内部队列天然串行（多实例判卷在同一队列排队），文件锁只为
    # spawn 兜底路径存在。实测教训（2026-10-07 S6 并发测试）：持锁客户端
    # 被杀会留下孤儿锁，stale 900s 窗口内全部判卷 busy——多任务场景不可接受。
    # 锁的防显存耗尽语义由 worker 单进程 + 队列接管（2026-09-28 事故的根因
    # 是多 GPU 子进程并发，worker 模式下不存在）。
    manifest = {"query": query, "engine": "laya", "criterion": criterion,
                "threshold": threshold, "max_segment_chars": 3000,
                "max_evidence_chars": max_evidence_chars,
                # BUG-04: 文档级相对裁剪（best-0.10）只在本工具默认开启；
                # complete_recall CLI 保持旧的绝对阈值行为。
                "doc_relative_margin": 0.10, "doc_top_k_floor": 3,
                "require_lexical_anchor": True,
                "knowledge_bases": [], "documents": docs}
    worker_verdict = await asyncio.to_thread(_worker_judge, manifest)
    if isinstance(worker_verdict, dict) and "jev" in worker_verdict:
        raw = _j(worker_verdict)
    else:
        # Machine-wide guard（仅 spawn 兜底路径）: the in-process lock only
        # serializes THIS instance, but every harness session runs its own
        # kb-mcp. Two sessions judging concurrently = two GPU torch processes
        # = the commit exhaustion that fail-closed the machine on 2026-09-28.
        jlock = _lock_path(".laya_judge.lock")
        got_machine_lock = _acquire_file_lock(jlock, stale_s=900, poll_s=2, wait_s=600)
        if not got_machine_lock:
            return _j({"status": "unavailable", "real_engine": False, "survivors": [],
                       "evidence_pack": "",
                       "errors": [{"error": "laya_judge_busy: another session holds the "
                                            "machine-wide judge lock (waited 600s); "
                                            "retry once later or report the blind spot"}]})
        try:
            async with _laya_judge_lock:
                raw = await asyncio.to_thread(
                    _laya_judge_impl, query, docs, criterion, threshold, 3000, max_evidence_chars)
        finally:
            _release_file_lock(jlock)
    if not include_text:
        try:
            verdict = json.loads(raw)
        except Exception:
            return raw  # non-JSON error payload — pass through untouched
        # Success payload = complete_recall.run_manifest wrapper:
        # {jev:{status,real_engine,criterion,threshold,scores,...}, survivors[],
        #  result_list, evidence_pack, provenance, catalog, unscanned, ...}
        # (no top-level "status" — that key only exists on error payloads).
        if isinstance(verdict, dict) and isinstance(verdict.get("jev"), dict):
            jev = verdict["jev"]
            survivors_in = verdict.get("survivors") or jev.get("survivors") or []

            # 有 BGE-M3 预检时按「文档相关度 → Laya 分数」排序：Laya 只负责
            # 段落准入，不再决定文档顺序（跨语言下它的排序不可靠）。
            doc_rel = {(str(d.get("doc_path") or "")).replace("\\", "/"): float(d.get("_relevance") or 0.0)
                       for d in docs}
            if relevance:
                survivors_in = sorted(
                    survivors_in,
                    key=lambda s: (-doc_rel.get(str(s.get("doc_path") or "").replace("\\", "/"), 0.0),
                                   -float(s.get("score") or 0.0)))

            def _prov(s: dict) -> dict:
                return {k: s.get(k) for k in
                        ("kb_id", "doc_id", "doc_path", "candidate_id",
                         "part_index", "section_path", "start_line",
                         "end_line", "score") if k in s}

            survivors = [_prov(s) for s in survivors_in]
            docs_yes = {json.dumps([s.get("kb_id"), s.get("doc_path")], ensure_ascii=False)
                        for s in survivors_in}
            compact = {
                "status": jev.get("status", "ok"),
                "real_engine": jev.get("real_engine"),
                "real_jev": jev.get("real_jev"),
                "engine": verdict.get("engine") or jev.get("engine"),
                "backend": jev.get("backend"),
                "criterion": jev.get("criterion") or verdict.get("criterion"),
                "threshold": jev.get("threshold"),
                "candidate_count": verdict.get("candidate_count"),
                "scored_count": len(jev.get("scores") or []),
                "survivor_count": len(survivors),
                "docs_with_yes": len(docs_yes),
                "gate": jev.get("gate"),
                "doc_relative_cut": jev.get("doc_relative_cut"),
                "survivors": survivors,
                "evidence_pack": verdict.get("evidence_pack", ""),
                "relevance_check": bool(relevance),
                "relevance_threshold": relevance_threshold if relevance_check else None,
                "relevance_error": relevance_error or None,
                "errors": (jev.get("errors") or []) + fetch_errors,
                "note": "compact verdict (include_text=false): segment text and "
                        "per-segment result_list omitted; re-run with "
                        "include_text=true or kb_doc_read the survivors for text",
            }
            return _j(compact)
        return raw  # error payload or unknown shape — pass through untouched
    return raw


# ---------- entry ----------
def _ensure_laya_worker(timeout_s: float = 120.0) -> bool:
    """阶段 2：常驻判卷 worker 探活 + 分离拉起（plan：单批 10-12s → 1-2s）。

    worker 独立进程跑在 backend/.venv（laya SDK + torch 所在环境），端口绑定
    即单例锁。模型加载 ~10-40s 在启动预热里完成，第一批判卷即热。
    """
    import urllib.request
    try:
        with urllib.request.urlopen(f"{_LAYA_WORKER_URL}/health", timeout=2) as resp:
            if resp.status == 200:
                print(f"[kb-mcp]   laya-worker: OK ({_LAYA_WORKER_URL})", file=sys.stderr)
                return True
    except Exception:  # noqa: BLE001 — not running → launch
        pass

    py = Path(__file__).resolve().parents[1] / "backend" / ".venv" / "Scripts" / "python.exe"
    me = Path(__file__).resolve()
    if not py.exists():
        print("[kb-mcp]   laya-worker: backend/.venv missing — skip", file=sys.stderr)
        return False
    print("[kb-mcp]   laya-worker: not running → launching resident worker…", file=sys.stderr)
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    import subprocess
    subprocess.Popen(
        [str(py), str(me.parent / "laya_worker.py")],
        cwd=str(me.parent), creationflags=flags,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(3)
        try:
            with urllib.request.urlopen(f"{_LAYA_WORKER_URL}/health", timeout=2) as resp:
                if resp.status == 200:
                    print(f"[kb-mcp]   laya-worker: ready ({time.time()-deadline+timeout_s:.0f}s)", file=sys.stderr)
                    return True
        except Exception:  # noqa: BLE001
            continue
    print("[kb-mcp]   laya-worker: not ready after timeout — judges fall back to spawn", file=sys.stderr)
    return False


def main():
    _startup_health_check_and_launch()
    try:
        _ensure_laya_worker()
    except Exception as exc:  # noqa: BLE001 — worker is an accelerator, never a blocker
        print(f"[kb-mcp]   laya-worker: ensure failed ({exc}) — spawn fallback stays", file=sys.stderr)
    if "--http" in sys.argv:
        # SSE mode: port via KB_MCP_HTTP_PORT (the SDK FastMCP does not read
        # FASTMCP_PORT env, and 8000 collides with other dev services).
        port = int(os.environ.get("KB_MCP_HTTP_PORT") or 8000)
        mcp.settings.port = port
        mcp.run(transport="sse")
    else:
        mcp.run()



# ================================================================
# STARTUP HEALTH CHECK & AUTO-LAUNCH
# ================================================================

def _startup_health_check_and_launch():
    """Startup health check; silently auto-launch backend/web if down.

    Runs synchronously before the MCP server accepts connections. Probes
    backend + web; if either is unreachable, launches it HEADLESS (no console
    window, dev == prod) via project_manager, with stdout+stderr redirected to
    the shared log files (backend/logs/desktop-stdout.log,
    web/logs/desktop-stdout.log) — NOT discarded. Then waits up to ~45 s for
    HTTP readiness.
    """
    # Load .env BEFORE importing config so BACKEND_PORT etc. are visible.
    _load_dotenv()
    import config  # noqa: F401 — ensures URL constants are resolved from env

    mode = project_manager.app_mode()
    print(f"[kb-mcp] === Startup health check (mode={mode}) ===", file=sys.stderr)
    print(f"[kb-mcp]   Backend URL : {project_manager._backend_url()}", file=sys.stderr)
    print(f"[kb-mcp]   Web URL     : {project_manager._web_url()}", file=sys.stderr)

    # If the project hasn't been set up yet, warn loudly and skip auto-launch —
    # starting services on an un-set-up clone would either silently download
    # multi-GB deps or crash. Guide the user to `ragctl setup`.
    pf = project_manager.preflight()
    if not pf["ready_to_start"]:
        print("[kb-mcp] ⚠️  PROJECT NOT SET UP — services will not auto-launch.", file=sys.stderr)
        for p in pf["problems"]:
            print(f"[kb-mcp]   • {p}", file=sys.stderr)
        print(f"[kb-mcp] FIX: {pf['fix']}", file=sys.stderr)
        print(f"[kb-mcp]      → {pf['setup_command']}", file=sys.stderr)
        print("[kb-mcp] (MCP server will still start so you can run ragctl setup via Bash,", file=sys.stderr)
        print("[kb-mcp]  then restart Claude Code to reconnect.)", file=sys.stderr)
        return

    status = project_manager.project_status()
    svc = status["services"]

    if status["ready"]:
        print("[kb-mcp] All services healthy — no auto-launch needed.", file=sys.stderr)
        return

    # Cross-instance guard: when several harness sessions spawn their kb-mcp
    # at the same moment, ALL of them see "backend down" here. Without this
    # lock each one launches its own backend; the loser cannot bind the port
    # and drifts to a random one (measured 2026-09-28: :8765 + :8771). The
    # first instance launches; the others wait and re-probe.
    lock = _lock_path(".startup.lock")
    i_hold_the_lock = _acquire_file_lock(lock, stale_s=180, wait_s=0)
    if not i_hold_the_lock:
        print("[kb-mcp]   another instance is auto-launching services — waiting…", file=sys.stderr)
        waited = project_manager._wait_ready(timeout=90)
        if waited.get("ready"):
            print(f"[kb-mcp]   services ready (launched by peer, {waited.get('elapsed_s')}s).", file=sys.stderr)
            return
        print("[kb-mcp]   peer launch did not converge — retrying on my own.", file=sys.stderr)
        i_hold_the_lock = _acquire_file_lock(lock, stale_s=180, wait_s=0)

    try:
        if not i_hold_the_lock:
            print("[kb-mcp] WARNING: could not acquire the startup lock; "
                  "launching without cross-instance guard.", file=sys.stderr)
        status = project_manager.project_status()
        svc = status["services"]
        if status["ready"]:
            print("[kb-mcp] All services healthy (re-probe) — no auto-launch needed.", file=sys.stderr)
            return

        launched = []
        if not svc["backend"]["http_ok"]:
            print(f"[kb-mcp]   Backend : {svc['backend']['detail']} → launching (silent, log={svc['backend']['log_path']})", file=sys.stderr)
            launched.append(("backend", project_manager.start_service("backend", mode)))
        else:
            print("[kb-mcp]   Backend : OK", file=sys.stderr)

        if not svc["web"]["http_ok"]:
            print(f"[kb-mcp]   Web     : {svc['web']['detail']} → launching (silent, log={svc['web']['log_path']})", file=sys.stderr)
            launched.append(("web", project_manager.start_service("web", mode)))
        else:
            print("[kb-mcp]   Web     : OK", file=sys.stderr)

        if not launched:
            return

        print(f"[kb-mcp] Launched {len(launched)} service(s) headless; waiting for readiness (timeout: 45s)...", file=sys.stderr)
        waited = project_manager._wait_ready(timeout=45)
        if waited.get("ready"):
            print(f"[kb-mcp] All services ready ({waited.get('elapsed_s')}s).", file=sys.stderr)
        else:
            print(f"[kb-mcp] WARNING: services not fully ready after {waited.get('timeout_s')}s — continuing anyway.", file=sys.stderr)
            print("[kb-mcp]   Check: ragctl logs backend | ragctl logs web  (or the Tauri desktop console)", file=sys.stderr)
    finally:
        if i_hold_the_lock:
            _release_file_lock(lock)


def _load_dotenv() -> None:
    """Load `.env` from the monorepo root into ``os.environ`` if present.

    Uses ``setdefault`` so an explicitly-exported shell / .mcp.json env var
    ALWAYS wins over the file — this is the project-wide documented priority
    (shell/.mcp.json env > .env > config.yml, see kb-mcp/config.py:35).
    The previous unconditional overwrite silently clobbered intentionally-set
    env vars (e.g. BACKEND_PORT injected by .mcp.json / project_manager).
    Call this *before* any code that reads env vars (``import config``, etc.).
    """
    from pathlib import Path
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.exists():
        return
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip("\"'")
            if key:
                os.environ.setdefault(key, val)

# ================================================================
# SOUL 人格训练系统工具(16 个,薄封装 /api/v1/soul/*)
# ================================================================

_TEMPLATE_DOCS = ["soul-definition.md", "values.md", "thinking-style.md", "memory-conventions.md"]


def _soul_name_valid(name: str) -> str | None:
    """校验 soul_name;返回错误信息或 None(实现见 soul_validate.py)。"""
    from soul_validate import soul_name_valid
    return soul_name_valid(name)


def _soul_storage_root() -> Path:
    """storage/tree-file-system 根(与模板 FS 读取共用)。

    resolve_path 相对 kb-mcp 目录解析,可能返回不存在的路径;
    优先取真实存在的仓库根路径。
    """
    repo_root = Path(__file__).resolve().parent.parent
    candidates = []
    try:
        from config import resolve_path
        candidates.append(Path(resolve_path("storage/tree-file-system")))
    except Exception:
        pass
    candidates.append(repo_root / "storage" / "tree-file-system")
    for p in candidates:
        if p.exists():
            return p
    return candidates[-1]


@mcp.tool()
async def soul_ask(query: str, soul_kb_id: str = "", task_goal: str = "",
                    task_type: str = "", async_mode: bool = False,
                    context_override: str = "", conversation_id: str = "") -> str:
    """人格注入问答: 人格一致 + 知识增强 + 可溯源引用 + PAS 分。

    soul_kb_id 为空时自动路由(按 task_goal/task_type/query 匹配最适 SOUL);
    显式指定则完全跳过路由。async_mode=True 返回 task_id(kb_task_status 轮询)。

    Args:
        query: 问题(1-4000 字)
        soul_kb_id: 指定 SOUL(空=自动路由)
        task_goal: 任务目标(如"教学"/"研究"),辅助路由
        task_type: 任务类型(如"技术方案评审"),辅助路由
        async_mode: True=异步返回 task_id
        context_override: 临时背景知识(不持久化)
        conversation_id: 对话 ID(M1 no-op 文档化)

    Returns:
        {answer, citations, pas_score, persona_bundle, selected_soul, route_reason,
         route_confidence, route_candidates, route_uncertain, language_style_warning}
    """
    if not query.strip():
        return _j({"success": False, "error": "query must not be empty"})
    if async_mode:
        async def _work():
            return await _client().soul_ask(
                query, soul_kb_id, task_goal, task_type, context_override, conversation_id)
        task_id = task_registry.submit(
            _work(), "soul_ask", {"query": query[:80], "soul_kb_id": soul_kb_id})
        return _running_payload(task_id, "soul_ask", {"soul_kb_id": soul_kb_id})
    return _j(await _client().soul_ask(
        query, soul_kb_id, task_goal, task_type, context_override, conversation_id))


@mcp.tool()
async def soul_hmrs_ask(query: str, soul_kb_id: str = "", task_goal: str = "",
                        task_type: str = "", top_k: int = 5,
                        async_mode: bool = False) -> str:
    """HMRS + SOUL 组合问答: 先按 knowledgebase-search skill 流程检索知识,
    再注入人格增强回答(不是直接 soul_ask, 而是先检索后人格)。

    检索侧与 skill Step 2/2.5 对齐: 两阶段检索 → 硬阈值 0.35 → 文档级去重
    → 短内容过滤 → top_k 片段注入 context_override → 人格合成(引用+PAS)。

    Args:
        query: 问题(1-4000 字)
        soul_kb_id: 指定 SOUL(空=自动路由; 显式时按 kb_scope 限定检索)
        task_goal: 任务目标, 辅助路由
        task_type: 任务类型, 辅助路由
        top_k: 注入片段数(默认 5)
        async_mode: True=异步返回 task_id(kb_task_status 轮询)

    Returns:
        {answer, citations, pas_score, selected_soul, route_*, evidence_count}
    """
    if not query.strip():
        return _j({"success": False, "error": "query must not be empty"})
    async def _work():
        return await _client().soul_hmrs_ask(query, soul_kb_id, task_goal, task_type, top_k)
    if async_mode:
        task_id = task_registry.submit(
            _work(), "soul_hmrs_ask", {"query": query[:80], "soul_kb_id": soul_kb_id})
        return _running_payload(task_id, "soul_hmrs_ask", {"soul_kb_id": soul_kb_id})
    return _j(await _client().soul_hmrs_ask(query, soul_kb_id, task_goal, task_type, top_k))


@mcp.tool()
async def soul_qdcvr_ask(query: str, soul_kb_id: str = "", task_goal: str = "",
                         task_type: str = "", top_k: int = 5,
                         async_mode: bool = False) -> str:
    """Deprecated alias for soul_hmrs_ask, kept for existing clients."""
    return await soul_hmrs_ask(query, soul_kb_id, task_goal, task_type, top_k, async_mode)


@mcp.tool()
async def soul_status(soul_kb_id: str, summary_window: int = 30) -> str:
    """SOUL 学习指标: 草稿/记忆/缺口/判官分歧/路由统计/成本。"""
    return _j(await _client().soul_status(soul_kb_id, summary_window))


@mcp.tool()
async def soul_list() -> str:
    """列出全部 SOUL 库(排除模板)。"""
    return _j(await _client().soul_list())


@mcp.tool()
async def soul_router(query: str, task_goal: str = "", task_type: str = "") -> str:
    """独立路由工具: 返回候选 SOUL 排序(可审计入口)。"""
    return _j(await _client().soul_router(query, task_goal, task_type))


@mcp.tool()
async def soul_init(soul_name: str, template: str = "soul-template", kb_scope: list = None,
                     domain_labels: list = None, supported_task_types: list = None,
                     harness: str = "", model: str = "") -> str:
    """创建新 SOUL: 模板复制 4 文档 + soul-config + 初始 profile + 索引。

    编排层(kb-mcp): kb_create(web) → 模板 FS 读 4 文档 → kb_doc_create ×4(web)
    → POST /api/v1/soul/bootstrap(后端: soul-config/profile/meditation config)
    → 索引 4 文档(60s 内可检索)。初始化低频,多次 HTTP 可接受。

    Args:
        soul_name: SOUL 名(如 "soul-材料学")
        template: 模板库名(默认 soul-template)
        kb_scope: 学习范围(公开库 kb_id 列表;缺省/空=全库["*"];创建后可用 soul_config_update 改)
        domain_labels: 路由领域标签(中文)
        supported_task_types: 路由任务类型注册值
        harness: 训练 harness(omp|claude;空=全局默认 soul.default_harness)
        model: 训练模型(空=引擎默认)

    Returns:
        {kb_id, name, profile_summary_generated, meditation_config_created, docs_created}
    """
    import asyncio as _asyncio

    name = soul_name.strip()
    if not name.startswith("soul-"):
        name = f"soul-{name}"
    if (err := _soul_name_valid(name)):
        return _j({"success": False, "error": "invalid_soul_name", "detail": err})

    client = _client()
    # 1) 建库(web 层)
    created = await client.kb_create(name)
    kb_id = (created.get("knowledgeBase") or {}).get("id") or name
    if not created.get("success", True) and created.get("error"):
        return _j(created)

    # 2) 模板文档 FS 读取 + 逐文档创建
    storage_root = _soul_storage_root()
    template_dir = storage_root / template
    docs_created = []
    for doc in _TEMPLATE_DOCS:
        src = template_dir / doc
        if not src.exists():
            continue
        content = src.read_text(encoding="utf-8", errors="replace")
        r = await client.kb_doc_create(kb_id, doc, content)
        docs_created.append({"name": doc, "ok": bool(r.get("success", True))})

    # 3) 后端 bootstrap(soul-config + profile + meditation config)
    #    BUGFIX: async_mode=True — profile-summary 由 LLM 生成可达 30s+, 后台执行
    #    避免 MCP 30s 超时(原实现同步执行导致调用方收到超时错误但实际成功)
    #    默认 kb_scope=["*"]: 全部公开库均可参与学习/检索;
    #    需要"仅人格问答"(不学习任何公开库)时,创建后经 soul_config_update 显式设 kb_scope=[]
    boot = await client.soul_bootstrap(
        kb_id,
        kb_scope if kb_scope else ["*"],
        domain_labels or [],
        supported_task_types or [],
        harness or "",
        model or "",
        async_mode=True,
    )

    # 4) 索引 4 文档(AC25: 60s 内可检索) — 后台任务, 避免首次 embedding 加载拖慢创建
    async def _index_work(_inner: str):
        for doc in _TEMPLATE_DOCS:
            try:
                await client.index_document(kb_id, doc)
            except Exception as e:
                print(f"[soul_init] index warning {doc}: {e}", file=sys.stderr)
        return {"success": True, "indexed": _TEMPLATE_DOCS}

    index_task_id = task_registry.submit(
        _index_work, "soul_init_index", {"kb_id": kb_id})

    return _j({
        "success": True,
        "kb_id": kb_id,
        "name": name,
        "docs_created": docs_created,
        "profile_summary_generated": bool(boot.get("profile_summary_generated")),
        "profile_pending": bool(boot.get("profile_pending")),
        "profile_task_id": boot.get("profile_task_id") or "",
        "meditation_config_created": bool(boot.get("meditation_config_created")),
        "task_id": index_task_id,
        "note": "indexing and profile summary run in background; poll kb_task_status(task_id) / profile_task_id",
    })


@mcp.tool()
async def soul_config_update(soul_kb_id: str, kb_scope: list = None,
                              domain_labels: list = None,
                              supported_task_types: list = None,
                              route_weight: float = None) -> str:
    """更新 SOUL 配置(kb_scope/domain_labels/supported_task_types/route_weight)。

    scope 缩小后旧范围来源记忆标记 stale(不删)。route_weight=0 停用路由。
    """
    return _j(await _client().soul_config_update(
        soul_kb_id, kb_scope, domain_labels, supported_task_types, route_weight))


@mcp.tool()
async def soul_delete(soul_kb_id: str, purge_experiences: bool = False) -> str:
    """删除 SOUL: 先 checkpoint(快照保留)→ 删 KB(web 层)→ 清理路由缓存 + tombstone。

    purge_experiences=True 时后端另行处理共享经验关联清理。
    """
    import json as _json
    from datetime import datetime as _dt
    from pathlib import Path as _Path
    client = _client()
    pre = await client.soul_delete(soul_kb_id, purge_experiences)
    # D1 fix: 后端 REST 删除现已级联删库（deleted 字段）。已成功则复用其结果，
    # 避免对已删 KB 重复调用 web kb_delete 打 404；后端为旧版本/删除失败时回退自删。
    pre_deleted = pre.get("deleted") if isinstance(pre.get("deleted"), dict) else None
    if pre_deleted and pre_deleted.get("success"):
        deleted = pre_deleted
    else:
        deleted = await client.kb_delete(soul_kb_id)
    # tombstone 记入路由日志(可审计)
    try:
        log = _Path(__file__).resolve().parent.parent / "backend" / "app" / "data" / "router-log.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(_json.dumps({
                "timestamp": _dt.now().isoformat(), "action": "soul_delete",
                "soul_kb_id": soul_kb_id, "purged": purge_experiences,
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return _j({"success": True, "checkpoint_saved": pre.get("checkpoint_saved"),
               "deleted": deleted, "purged": purge_experiences})


@mcp.tool()
async def soul_learn(soul_kb_id: str, doc_paths: list, limit: int = 5, rounds: int = 1) -> str:
    """自主学习: 提问→带引用自答→四维自评(双判官)→蒸馏(人格记忆+知识经验)。

    异步: 立即返回 task_id,kb_task_status 轮询;入口预算检查(每轮成本超限拒绝)。

    Args:
        soul_kb_id: SOUL 库
        doc_paths: 学习文档路径列表(≤5 篇,须在 kb_scope 内)
        limit: 单次问题上限
        rounds: 固定轮数(默认 1;>1 时锁内循环多轮, 每轮独立预算基线+增量扫描)
    """
    async def _work(inner_task_id: str):
        # 后端异步执行(async_mode=True 返回后端 task_id), 轮询其进度
        # 并镜像到本层 task_registry, 使 kb_task_status 可追踪中间进度
        r = await _client().soul_learn(soul_kb_id, doc_paths, limit, rounds, async_mode=True)
        backend_tid = r.get("task_id") if r.get("success") else None
        if not backend_tid:
            return r
        # P1-3: 记录后端 task_id, 进程重启后仍可直连后端轮询
        task_registry.update_meta(inner_task_id, {"backend_task_id": backend_tid})
        while True:
            await asyncio.sleep(5)
            view = await _client().soul_task_status(backend_tid)
            st = view.get("status", "running")
            if view.get("progress"):
                task_registry.update_progress(inner_task_id, view["progress"])
            if st == "done":
                return view.get("result") or {}
            if st == "error":
                return {"success": False, "error": view.get("error", "backend_task_failed")}
    task_id = task_registry.submit(
        _work, "soul_learn", {"soul_kb_id": soul_kb_id, "doc_paths": len(doc_paths), "rounds": rounds})
    return _running_payload(task_id, "soul_learn", {"soul_kb_id": soul_kb_id})


@mcp.tool()
async def soul_eval(soul_kb_id: str, question: str, answer: str,
                     evidence_paths: list) -> str:
    """单条四维自评(接地性/完整性/思维一致/信息增益)。"""
    return _j(await _client().soul_eval(soul_kb_id, question, answer, evidence_paths))


@mcp.tool()
async def soul_checkpoint(soul_kb_id: str) -> str:
    """生成时间戳快照(5 人格文档 + soul-config SHA256 + memories/drafts 清单+hash)。"""
    return _j(await _client().soul_checkpoint(soul_kb_id))


@mcp.tool()
async def soul_review_drafts(soul_kb_id: str, draft_type: str = "memory",
                              action: str = "list", draft_ids: list = None,
                              force: bool = False) -> str:
    """草稿审批闭环: list/approve/reject 人格记忆或认知草稿。

    approve 后自动注册为 KB 文档并索引(60s 内可检索);接地性<3 或均分<3 需 force=True。

    Args:
        soul_kb_id: SOUL 库
        draft_type: memory|cognition
        action: list|approve|reject
        draft_ids: approve/reject 的草稿 id 列表(逐条审批,批量串行)
        force: 低分审批强制标记
    """
    if action in ("approve", "reject") and draft_ids:
        # 批量审批 → 后端异步任务(单条 ~20s 索引, 串行同步会超 MCP 30s)
        async def _work(inner_task_id: str):
            r = await _client().soul_review_drafts_batch(
                soul_kb_id, draft_type, action, list(draft_ids), force, async_mode=True)
            if not r.get("success") or not r.get("task_id"):
                return r
            # P1-3: 记录后端 task_id, 进程重启后仍可直连后端轮询
            task_registry.update_meta(inner_task_id, {"backend_task_id": r["task_id"]})
            while True:
                await asyncio.sleep(3)
                view = await _client().soul_task_status(r["task_id"])
                st = view.get("status", "running")
                if view.get("progress"):
                    task_registry.update_progress(inner_task_id, view["progress"])
                if st == "done":
                    return view.get("result") or {}
                if st == "error":
                    return {"success": False, "error": view.get("error", "backend_review_failed")}
        task_id = task_registry.submit(
            _work, "soul_review",
            {"soul_kb_id": soul_kb_id, "action": action, "draft_ids": len(draft_ids)})
        return _running_payload(task_id, "soul_review", {"soul_kb_id": soul_kb_id, "action": action})
    draft_id = (draft_ids or [""])[0] if draft_ids else ""
    return _j(await _client().soul_review_drafts(
        soul_kb_id, draft_type, action, draft_id, force))


@mcp.tool()
async def soul_calibrate(soul_kb_id: str) -> str:
    """校准: 对校准集重跑自评,输出漂移报告;提示词变更自动全量重跑。"""
    return _j(await _client().soul_calibrate(soul_kb_id))


@mcp.tool()
async def soul_learn_all(soul_kb_id: str = "", max_docs: int = 20,
                          dry_run: bool = False, rounds: int = 1) -> str:
    """全库自举: 遍历全部 SOUL × kb_scope 批量增量学习。

    dry_run=True 返回预估统计(不执行);文档级 content SHA256 全局去重防跨 SOUL 重复学习。

    Args:
        soul_kb_id: 指定单 SOUL(空=全部)
        max_docs: 单次最大文档数
        dry_run: 只估算不执行
        rounds: 固定轮数(每 SOUL 锁内循环轮次, 每轮学一批增量; 默认 1)
    """
    async def _work(inner_task_id: str):
        r = await _client().soul_learn_all(soul_kb_id, max_docs, dry_run, rounds, async_mode=True)
        backend_tid = r.get("task_id") if r.get("success") else None
        if not backend_tid:
            return r
        # P1-3: 记录后端 task_id, 进程重启后仍可直连后端轮询
        task_registry.update_meta(inner_task_id, {"backend_task_id": backend_tid})
        while True:
            await asyncio.sleep(5)
            view = await _client().soul_task_status(backend_tid)
            st = view.get("status", "running")
            if view.get("progress"):
                task_registry.update_progress(inner_task_id, view["progress"])
            if st == "done":
                return view.get("result") or {}
            if st == "error":
                return {"success": False, "error": view.get("error", "backend_task_failed")}
    if dry_run:
        return _j(await _client().soul_learn_all(soul_kb_id, max_docs, True, rounds))
    task_id = task_registry.submit(
        _work, "soul_learn_all", {"soul_kb_id": soul_kb_id, "max_docs": max_docs, "rounds": rounds})
    return _running_payload(task_id, "soul_learn_all", {"soul_kb_id": soul_kb_id or "*"})


@mcp.tool()
async def soul_reflect(soul_kb_id: str) -> str:
    """反思: 认知草稿 vs 人格定义结构化 diff 报告(先自动 checkpoint)。"""
    return _j(await _client().soul_reflect(soul_kb_id))


@mcp.tool()
async def soul_train_rl(soul_kb_id: str, rounds: int = 1) -> str:
    """RL 统一强化训练(三角色 DRL: Actor × Critic × Updater) — 唯一训练入口。

    统一训练: 自动集成知识学习 + 自我进化 + 全局优化, 一个高效 RL 循环。

    每轮六阶段:
      Phase 1 ACTOR(执行者):   并行批处理知识学习 — 好奇心问题→检索自答→蒸馏记忆
        (提速 4-5x, 收敛态自动减半问题数聚焦深化)
      Phase 2 CRITIC(评价者):  六维评价 + 收敛检测 — 身份/价值观/思维/语言/知识掌握/
        自我一致性(中位数平滑), 输出奖励信号 reward
      Phase 3 UPDATER(更新者): 生成认知草稿(status=active) — 只积累不污染人格定义
      Phase 4 APPROVE:         自动批准高质量记忆(groundedness≥3.5 → 索引 → 问答可检索)
      Phase 5 DISTILL:         跨记忆知识蒸馏(经验总结 → knowledge-synthesis.md)
      Phase 6 GLOBAL OPTIMIZE: 全局人格优化 — 当认知积累≥3/reward下降/收敛固化时,
        读取全部上下文(4宪法文档+active认知+记忆+知识综合), LLM 做完整的、连贯的
        全局重写(替换旧内容, 非碎片追加), 消化认知草稿为applied。checkpoint 保护。
      Phase REWARD:            进化曲线记录(reward-history.jsonl)

    三角色心智模型:
    - Actor「权重」= memories/*.md(知识掌握度)
    - Critic = 六维评分(奖励信号 + 收敛检测)
    - Updater 认知草稿 = 梯度方向(全局优化时统一消化, 非碎片追加)

    异步: 返回 task_id → kb_task_status 轮询(progress 含 phase:
    actor|critic|updater|approve|distill|optimize|reward, reward 分数,
    converged 收敛态, global_optimized 全局优化是否执行,
    cognitions_absorbed 消化认知数)。
    """
    async def _work(inner_task_id: str):
        r = await _client().soul_train_rl(soul_kb_id, rounds, async_mode=True)
        backend_tid = r.get("task_id") if r.get("success") else None
        if not backend_tid:
            return r
        # P1-3: 记录后端 task_id, 进程重启后仍可直连后端轮询
        task_registry.update_meta(inner_task_id, {"backend_task_id": backend_tid})
        while True:
            await asyncio.sleep(5)
            view = await _client().soul_task_status(backend_tid)
            st = view.get("status", "running")
            if view.get("progress"):
                task_registry.update_progress(inner_task_id, view["progress"])
            if st == "done":
                return view.get("result") or {}
            if st == "error":
                return {"success": False, "error": view.get("error", "backend_task_failed")}
    task_id = task_registry.submit(
        _work, "soul_train_rl", {"soul_kb_id": soul_kb_id, "rounds": rounds})
    return _running_payload(task_id, "soul_train_rl", {"soul_kb_id": soul_kb_id, "rounds": rounds})


@mcp.tool()
async def soul_evaluate(soul_kb_id: str) -> str:
    """评价 Agent 四维人格评分(RL 奖励信号): identity/values/thinking/language + overall。

    独立调用可评估当前人格表现; train_rl 内部每轮调用。"""
    return _j(await _client().soul_evaluate(soul_kb_id))


@mcp.tool()
async def soul_gen_cognition_drafts(soul_kb_id: str) -> str:
    """生成认知草稿(策略更新建议): 即时评价后, 低分维度产出优化行 → cognition-drafts/。

    审批: soul_review_drafts(soul_kb_id, draft_type=cognition, action=approve,
    draft_ids=[...]) → 合并入 soul-definition.md 对应章节。

    异步: 返回 task_id → kb_task_status 轮询(progress: {created, skipped})。
    """
    async def _work(inner_task_id: str):
        r = await _client().soul_gen_cognition_drafts(soul_kb_id, async_mode=True)
        backend_tid = r.get("task_id") if r.get("success") else None
        if not backend_tid:
            return r
        # P1-3: 记录后端 task_id, 进程重启后仍可直连后端轮询
        task_registry.update_meta(inner_task_id, {"backend_task_id": backend_tid})
        while True:
            await asyncio.sleep(3)
            view = await _client().soul_task_status(backend_tid)
            st = view.get("status", "running")
            if st == "done":
                return view.get("result") or {}
            if st == "error":
                return {"success": False, "error": view.get("error", "backend_task_failed")}
    task_id = task_registry.submit(
        _work, "soul_cognition", {"soul_kb_id": soul_kb_id})
    return _running_payload(task_id, "soul_cognition", {"soul_kb_id": soul_kb_id})


@mcp.tool()
async def soul_rollback(soul_kb_id: str, checkpoint_id: str) -> str:
    """回滚到检查点(memories/ + cognition-drafts/;宪法层永不回滚)。"""
    return _j(await _client().soul_rollback(soul_kb_id, checkpoint_id))


@mcp.tool()
async def soul_export(soul_kb_id: str, min_score: float = 4.0, limit: int = 1000) -> str:
    """导出训练数据 JSONL(供 LoRA/DPO): question/evidence_paths/answer/scores/persona。"""
    return _j(await _client().soul_export(soul_kb_id, min_score, limit))


if __name__ == "__main__":
    main()
