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
from starlette.requests import Request
from starlette.responses import JSONResponse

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
# Every harness session spawns its OWN kb-mcp instance (stdio transport).
# Service auto-launch must be guarded ACROSS instances, not just in-process:
# concurrent spawns racing "backend is down" each start a backend; the loser
# cannot bind the port and drifts (measured 2026-09-28: duplicate backends on
# :8765 + :8771).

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
    # save_parsed wrote new documents: drop the cached catalogue so GHR sees them.
    _invalidate_catalog()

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
    data = None
    top_error = None
    for _attempt in range(4):
        try:
            candidate = await client.kb_list()
            if not isinstance(candidate, dict):
                raise RuntimeError("non-object catalog response")
            if candidate.get("success") is False:
                raise RuntimeError(str(candidate.get("error") or "catalog read failed")[:160])
            if not isinstance(candidate.get("knowledgeBases"), list):
                candidate["knowledgeBases"] = candidate.get("catalog") or []
            # An empty top-level list can be a transient read of an in-flight
            # metadata write; retry briefly before returning it as real.
            if not candidate["knowledgeBases"] and _attempt < 3:
                await asyncio.sleep(0.25 * (_attempt + 1))
                continue
            data = candidate
            top_error = None
            break
        except Exception as exc:  # noqa: BLE001 — transient web read failure
            top_error = f"{type(exc).__name__}: {exc}"[:200]
            if _attempt < 3:
                await asyncio.sleep(0.25 * (_attempt + 1))
    if data is None:
        return _j({"success": False, "error": "catalog_unavailable",
                   "detail": top_error})
    top_kbs = data.get("knowledgeBases", [])

    def _pid(e: dict) -> str:
        v = e.get("parent_id") or e.get("parentId") or ""
        return v if isinstance(v, str) else str(v or "")

    # Fetch sub-KBs from the full tree (kb_list alone returns only root KBs).
    # A transient tree-read failure used to be swallowed, returning a partial
    # catalogue (top-level KBs only) that looked like a valid success. Retry
    # and surface the error instead of silently dropping nested KBs.
    sub_kbs = []
    sub_kbs_error = None
    tree = None
    for _attempt in range(4):
        try:
            candidate_tree = await client.fs_get_tree()
            if isinstance(candidate_tree, dict) and candidate_tree.get("success") is False:
                raise RuntimeError(str(candidate_tree.get("error") or "tree read failed")[:160])
            tree = candidate_tree
            sub_kbs_error = None
            break
        except Exception as exc:  # noqa: BLE001 — retry transient web/MCP failures
            sub_kbs_error = f"{type(exc).__name__}: {exc}"[:200]
            if _attempt < 3:
                await asyncio.sleep(0.25 * (_attempt + 1))
    if tree is not None:
        tree_data = tree.get("tree") if isinstance(tree, dict) and "tree" in tree else tree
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
        tree_list = tree_data if isinstance(tree_data, list) else ([tree_data] if isinstance(tree_data, dict) else [])
        _collect_kb_nodes(tree_list)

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
        payload = {"success": True, "count": len(catalog),
                   "parent_filter": parent_id or "all", "catalog": catalog}
        if sub_kbs_error:
            payload["partial"] = True
            payload["subcatalog_error"] = sub_kbs_error
        return _j(payload)

    if isinstance(data, dict) and "knowledgeBases" in data:
        for skb in sub_kbs:
            data["knowledgeBases"].append(skb)
        data["knowledgeBases"] = _dedup_by_kb_id(data["knowledgeBases"])
        if parent_id:
            want_root = parent_id == KB_ROOT_SENTINEL
            data["knowledgeBases"] = [kb for kb in data["knowledgeBases"]
                                      if (_pid(kb) == "" if want_root else _pid(kb) == parent_id)]
        data["count"] = len(data["knowledgeBases"])
        if sub_kbs_error:
            data["partial"] = True
            data["subcatalog_error"] = sub_kbs_error
    return _j(data)


@mcp.tool()
async def kb_create(name: str, description: str = "", parent_id: str = "") -> str:
    """Create a new knowledge base. parent_id is an optional tree folder UUID for nesting (omit for root). Returns knowledgeBase with id (UUID) and path -- both work as kb_id in other tools."""
    result = await _client().kb_create(name, description, parent_id)
    _invalidate_catalog()
    return _j(result)


@mcp.tool()
async def kb_update(kb_id: str, name: str = "", description: str = "") -> str:
    """Update a knowledge base's name and/or description. kb_id accepts path or UUID."""
    if (err := _require_kb(kb_id)): return err
    result = await _client().kb_update(kb_id, name, description)
    _invalidate_catalog()
    return _j(result)


@mcp.tool()
async def kb_delete(kb_id: str) -> str:
    """Delete an entire knowledge base and all its contents (irreversible). kb_id accepts either the path string or the UUID returned by kb_create."""
    if (err := _require_kb(kb_id)): return err
    result = await _client().kb_delete(kb_id)
    _invalidate_catalog()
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
    _invalidate_catalog()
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
    result = await _client().kb_doc_update_meta(kb_id, doc_path, name, description)
    _invalidate_catalog()
    return _j(result)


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
    _invalidate_catalog()
    # Fire-and-forget: clean up graph + vectors (don't block the response)
    asyncio.create_task(_auto_unindex_doc(kb_id, full_path))
    return _j(result)


@mcp.tool()
async def kb_doc_batch_delete(kb_id: str, doc_paths: list) -> str:
    """Delete multiple documents at once."""
    client = _client()
    full_paths = [await _resolve_doc_full_path(client, kb_id, str(dp)) for dp in doc_paths]
    result = await client.kb_doc_batch_delete(kb_id, doc_paths)
    _invalidate_catalog()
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
    result = await _client().kb_doc_move(doc_path, target_kb_id)
    _invalidate_catalog()
    return _j(result)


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
    result = await _client().fs_upload_file(file_path, parent_id, description)
    _invalidate_catalog()
    return _j(result)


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
    result = await _client().kb_doc_update_tags(kb_id, doc_path, tags)
    _invalidate_catalog()
    return _j(result)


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
              full chunk; use it for screening, then kb_search_two_stage /
              kb_doc_read / kb_hier_search for full evidence text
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
    allow_scope_fallback: bool = True,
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
        slim: true → stage2 hits carry only a 240-char snippet; keep false to return full chunk content for citation
        graph_budget_ms/vector_budget_ms: Optional backend stage budgets (milliseconds); omitted values use backend defaults of 1000/5000ms. Not hard request deadlines.
        supplement_budget_ms: Maximum wait for optional cross-KB vector supplement in milliseconds.
        response_budget_ms: Approximate MCP HTTP wait budget; supplement only receives the remaining time after primary retrieval.
        allow_scope_fallback: When a leaf-scoped search is empty/weak, search the
            parent subtree once (default True, recorded in retrieval.scope_fallback).
            Set False to keep the requested leaf scope strict (GHR manages its own
            guarded escalation and disables this lane-local fallback).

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
                    allow_scope_fallback=allow_scope_fallback,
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
# fetch, merge+cap, deterministic doc-level cut, top reads —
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
                           candidate_cap: int = 12, read_top: int = 5,
                           score_threshold: float = 0.35) -> str:
    """One-call dual-lane hybrid retrieval: vector lane + catalog lane → merge+cap
    → deterministic doc cut → top reads. Returns the full evidence structure.

    No passage-level admission gate: the merged candidates are kept in rank order
    (both-lane docs first, then vector top8, then catalog top4) and the top
    candidates are read. This avoids the recall loss of a hard evidence gate.

    Args:
        query: user question
        kb_scope: optional kb_id/path/name to restrict both lanes
        top_k: vector lane wide-net size (default 30)
        candidate_cap: merged candidates cap (both-lane docs always kept, then
            vector top8, then catalog top4; pre_filtered count is reported —
            never a silent drop)
        read_top: how many top kept docs get a kb_doc_read (≤2000 chars)
        score_threshold: vector lane threshold (default 0.35)

    Returns:
        {success, lanes:{vector_docs,catalog_docs}, merge:{merged,from_both,
        from_vector_only,from_catalog_only,pre_filtered}, cut:{kept:[{doc_path,
        kb_id,score}],dropped}, reads:[{doc_path,content}], elapsed_s, report}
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
    kb_rows = []
    try:
        full_cat = json.loads(await kb_list(lightweight=True))
        kb_rows = full_cat.get("catalog") or full_cat.get("knowledgeBases") or []
    except Exception:  # noqa: BLE001
        try:
            kbs = await client.kb_list()
            kb_rows = kbs.get("knowledgeBases") or kbs.get("catalog") or []
        except Exception:  # noqa: BLE001
            kb_rows = []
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

    # ── P4b deterministic doc-level cut (no passage gate) ──
    # Keep the lane-merge order (both-lane docs first, then vector top8, then
    # catalog top4) up to candidate_cap.
    kept_docs, low_docs, dropped = {}, {}, []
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
                        f"(both {n_both}/vec {n_vec}/cat {n_cat}) → candidates {len(kept)} → "
                        f"kept {len(kept_docs)}, dropped {len(dropped)} "
                        f"→ read top {len(reads)}; pre_filtered {pre_filtered}")
    return _j(result)


_GHR_STOP = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "these", "those", "into",
    "onto", "over", "under", "about", "after", "before", "between", "during",
    "which", "what", "when", "where", "who", "whom", "whose", "why", "how",
    "are", "was", "were", "been", "being", "has", "have", "had", "does", "did",
    "doing", "will", "would", "could", "should", "can", "may", "might", "must",
    "not", "but", "all", "any", "each", "both", "other", "some", "such", "than",
    "then", "there", "their", "they", "its", "it", "of", "to", "in", "on", "at",
    "by", "as", "is", "be", "or", "an", "a", "if", "so", "we", "you", "your",
    "our", "i", "me", "my", "please", "tell", "explain", "describe", "give",
})


def _ghr_tokens(text: str) -> set:
    """Query/catalogue tokens: _hyb_tokens + light suffix normalization + stopwords."""
    raw = _hyb_tokens(text)
    out = set()
    for tok in raw:
        if tok in _GHR_STOP:
            continue
        out.add(tok)
        if tok.isascii() and len(tok) > 3:
            for suf in ("ings", "ing", "ed", "es", "s"):
                if tok.endswith(suf) and len(tok) - len(suf) >= 3:
                    out.add(tok[:-len(suf)])
    return out


_GHR_PART_RE = re.compile(r"\s*\(part\s+\d+\s+of\s+\d+\)(?=\.[A-Za-z0-9]+$)", re.I)


def _ghr_source_name(name: str) -> str:
    """Strip the production split-part suffix so all parts share one card."""
    return _GHR_PART_RE.sub("", str(name or "").strip())


def _ghr_source_key(kb_id: str, doc_path: str) -> tuple:
    base = str(doc_path or "").replace("\\", "/").rsplit("/", 1)[-1]
    return (str(kb_id or ""), _ghr_source_name(base))


# ── GHR v2.4: metadata cache, tenant ACL, scope discovery, gate helpers ────────
#
# Everything below is shared by the MCP tool `kb_hier_search` and the loopback
# `/internal/ghr` route, so the Web UI and MCP callers run the same algorithm
# under the same access rules.

_GHR_META_TTL = float(os.environ.get("KB_GHR_META_TTL", "10"))
_ghr_meta_cache: dict = {}


def _invalidate_catalog() -> None:
    """Drop every cached view of the KB catalogue (existence + GHR metadata).

    Called by the kb-mcp mutation tools (KB CRUD, document create/update/
    delete/move, uploads) so the next GHR search sees the new tree at once;
    changes made outside kb-mcp become visible after `_GHR_META_TTL` seconds.
    """
    _kb_exists_cache_clear()
    _ghr_meta_cache.clear()


async def _ghr_cached(key: str, producer):
    """Short-TTL cache for catalogue / document-metadata reads.

    Returns (value, cache_hit). A producer returning None (failed read) is
    never cached.
    """
    hit = _ghr_meta_cache.get(key)
    if hit and time.time() - hit[0] < _GHR_META_TTL:
        return hit[1], True
    value = await producer()
    if value is not None:
        _ghr_meta_cache[key] = (time.time(), value)
        if len(_ghr_meta_cache) > 512:
            for old in sorted(_ghr_meta_cache, key=lambda k: _ghr_meta_cache[k][0])[:256]:
                _ghr_meta_cache.pop(old, None)
    return value, False


async def _ghr_catalog_rows(errors: list | None = None):
    """Lightweight catalogue rows via the public kb_list tool (None on failure)."""
    try:
        full = json.loads(await kb_list(lightweight=True))
    except Exception as exc:  # noqa: BLE001
        if errors is not None:
            errors.append({"lane": "catalogue", "error": f"{type(exc).__name__}: {exc}"[:200]})
        return None
    if not isinstance(full, dict) or full.get("success") is False:
        if errors is not None:
            errors.append({"lane": "catalogue",
                           "error": str((full or {}).get("error") or "failed")[:160]})
        return None
    return {"rows": full.get("catalog") or full.get("knowledgeBases") or []}


def _kid(k: dict) -> str:
    return k.get("kbId") or k.get("kb_id") or ""


def _kparent(k: dict) -> str:
    return k.get("parentId") or k.get("parent_id") or ""


def _kb_descendants(kb_rows: list, seeds: set) -> set:
    """Seeds plus every transitive child (by parentId links)."""
    out = {s for s in seeds if s}
    changed = True
    while changed:
        changed = False
        for k in kb_rows:
            kid = _kid(k)
            if kid and kid not in out and _kparent(k) in out:
                out.add(kid)
                changed = True
    return out


def _kb_ancestors(kb_rows: list, kid: str) -> set:
    parent_of = {_kid(k): _kparent(k) for k in kb_rows if _kid(k)}
    out: set = set()
    cur = parent_of.get(kid, "")
    while cur and cur not in out:
        out.add(cur)
        cur = parent_of.get(cur, "")
    return out


# ── Tenant ACL ────────────────────────────────────────────────────────────────
#
# Registry: storage/tree-file-system/.kb-acl.json (next to .kb-states.json)
#   {"enabled": true,
#    "tenants": {"acme": {"label": "Acme Corp", "roots": ["<kb_id | path | name>"]}},
#    "bindings": {"role:admin": ["*"], "username:alice": ["acme"], "default": []}}
# A principal (resolved from its access token by the backend auth service) may
# search the union of its tenants' subtrees. No matching binding and no default
# => denied (fail closed). Missing/disabled registry => platform-wide as before.

_ACL_PATH = Path(__file__).resolve().parents[1] / "storage" / "tree-file-system" / ".kb-acl.json"
_ANON = {"id": "anonymous", "username": "anonymous", "role": "anonymous"}
_principal_cache: dict = {}
_PRINCIPAL_TTL = 60.0


def _acl_read() -> dict | None:
    """Load the tenant registry; None when absent, unreadable or disabled."""
    try:
        if not _ACL_PATH.exists():
            return None
        reg = json.loads(_ACL_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a broken registry must never crash retrieval
        return None
    if (not isinstance(reg, dict) or not reg.get("enabled")
            or not isinstance(reg.get("tenants"), dict)
            or not isinstance(reg.get("bindings"), dict)):
        return None
    return reg


def _acl_write(reg: dict) -> None:
    _ACL_PATH.parent.mkdir(parents=True, exist_ok=True)
    _ACL_PATH.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    _principal_cache.clear()


def _acl_validate(reg: dict) -> str | None:
    """Return the first validation error, or None when the registry is well-formed."""
    if not isinstance(reg.get("tenants"), dict) or not isinstance(reg.get("bindings"), dict):
        return "tenants and bindings must be JSON objects"
    for key, tenant in reg["tenants"].items():
        roots = tenant.get("roots") if isinstance(tenant, dict) else None
        if not isinstance(roots, list) or not roots or not all(
                isinstance(r, str) and r.strip() for r in roots):
            return f"tenant {key!r} needs a non-empty roots list of KB id/path/name"
    for key, tenants in reg["bindings"].items():
        kind, _, name = str(key).partition(":")
        if key != "default" and (kind not in ("id", "username", "role") or not name.strip()):
            return (f"binding key {key!r} must be 'default', 'id:<id>', "
                    "'username:<name>' or 'role:<role>'")
        if not isinstance(tenants, list) or not tenants:
            return f"binding {key!r} must be a non-empty list of tenant keys or ['*']"
        for t in tenants:
            if t != "*" and t not in reg["tenants"]:
                return f"binding {key!r} references unknown tenant {t!r}"
    return None


def _acl_allowed_tenants(reg: dict, principal: dict) -> list | None:
    """Tenant keys the principal may search; None = unrestricted ('*')."""
    bindings = reg.get("bindings") or {}
    allowed: list = []
    for key in (f"id:{principal.get('id', '')}", f"username:{principal.get('username', '')}",
                f"role:{principal.get('role', '')}"):
        val = bindings.get(key)
        if isinstance(val, list):
            allowed.extend(str(v) for v in val)
    if not allowed:
        val = bindings.get("default")
        if not isinstance(val, list):
            return []  # enabled registry without any matching binding: deny
        allowed = [str(v) for v in val]
    if "*" in allowed:
        return None
    seen: list = []
    for t in allowed:
        if t in (reg.get("tenants") or {}) and t not in seen:
            seen.append(t)
    return seen


def _acl_tenant_kb_ids(reg: dict, kb_rows: list, tenant_keys: list) -> set:
    """All KB ids inside the given tenants (roots + descendants)."""
    seeds: set = set()
    for key in tenant_keys:
        for ref in ((reg.get("tenants") or {}).get(key) or {}).get("roots") or []:
            ref = str(ref or "").strip()
            if not ref:
                continue
            for k in kb_rows:
                kid = _kid(k)
                if kid and ref in (kid, k.get("path"), k.get("name")):
                    seeds.add(kid)
    return _kb_descendants(kb_rows, seeds)


def _mcp_service_token() -> str:
    return (os.environ.get("MCP_AUTH_TOKEN") or os.environ.get("KB_AUTH_TOKEN") or "").strip()


async def _resolve_principal(token: str) -> dict:
    """Access token -> {id, username, role}; anonymous when absent or invalid.

    The token is sent only in the JSON body of the backend verify endpoint and
    is never logged.
    """
    token = (token or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        return dict(_ANON)
    cached = _principal_cache.get(token)
    if cached and time.time() - cached[0] < _PRINCIPAL_TTL:
        return dict(cached[1])
    principal = dict(_ANON)
    try:
        data = await _client().auth_verify(token)
        user = data.get("user") if isinstance(data, dict) else None
        if isinstance(data, dict) and data.get("valid") and isinstance(user, dict):
            principal = {"id": str(user.get("id") or ""),
                         "username": str(user.get("username") or ""),
                         "role": str(user.get("role") or "")}
    except Exception:  # noqa: BLE001 — identity service down => least privilege
        pass
    _principal_cache[token] = (time.time(), dict(principal))
    if len(_principal_cache) > 256:
        _principal_cache.pop(next(iter(_principal_cache)))
    return principal


async def _mcp_principal() -> dict:
    """Identity of MCP callers: the service account behind the MCP token."""
    return await _resolve_principal(_mcp_service_token())


async def _acl_snapshot(reg: dict) -> dict:
    """Registry + resolved tenant roots (for the management tools / Web panel)."""
    errors: list = []
    rows, _ = await _ghr_cached("catalog", lambda: _ghr_catalog_rows(errors))
    kb_rows = (rows or {}).get("rows") or []
    resolved = {}
    for key, tenant in (reg.get("tenants") or {}).items():
        roots = []
        for ref in tenant.get("roots") or []:
            hit = next((k for k in kb_rows
                        if ref in (_kid(k), k.get("path"), k.get("name"))), None)
            roots.append({"ref": ref, "kb_id": _kid(hit) if hit else None,
                          "name": (hit or {}).get("name")})
        resolved[key] = {"label": tenant.get("label") or key, "roots": roots,
                         "kb_count": len(_acl_tenant_kb_ids(reg, kb_rows, [key]))}
    return {"success": True,
            "acl": {"enabled": bool(reg.get("enabled")),
                    "tenants": reg.get("tenants") or {},
                    "bindings": reg.get("bindings") or {}},
            "resolved": resolved,
            "catalog_error": errors[0]["error"] if errors else None}


async def _acl_update(enabled: bool | None = None, tenants: dict | None = None,
                      bindings: dict | None = None) -> dict:
    """Replace the provided registry sections after validating the merged result."""
    reg = _acl_read() or {}
    merged = {"enabled": bool(reg.get("enabled")) if enabled is None else bool(enabled),
              "tenants": tenants if tenants is not None else (reg.get("tenants") or {}),
              "bindings": bindings if bindings is not None else (reg.get("bindings") or {})}
    err = _acl_validate(merged)
    if err:
        return {"success": False, "status": 400, "error": f"invalid_acl_registry: {err}"}
    merged["tenants"] = {str(k): dict(v) for k, v in merged["tenants"].items()}
    merged["bindings"] = {str(k): list(v) for k, v in merged["bindings"].items()}
    merged["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _acl_write(merged)
    snap = await _acl_snapshot(merged)
    if (merged["enabled"] and "role:service" not in merged["bindings"]
            and "default" not in merged["bindings"]):
        snap["warnings"] = [
            "The MCP service identity has no binding: MCP retrieval is denied until "
            "'role:service' (or a 'default' entry) is bound to a tenant or ['*']."]
    return snap


# ── Query-only scope discovery ────────────────────────────────────────────────


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


# Discovery qualification: (signal, "abs" | "rel", margin). A KB qualifies when
# any signal places it within the margin of the best KB for that signal.
_DISCOVER_MARGINS = (("content", "abs", 0.10), ("dense", "abs", 0.05),
                     ("lexical", "rel", 0.50), ("metadata", "rel", 0.50))
# "auto" probes chunk content only inside the top-K KBs of the catalogue ranking.
_DISCOVER_PROBE_SHORTLIST = 8


async def _ghr_discover(client, query: str, qtok: set, kb_rows: list, inactive_ids: set,
                        mode: str, top_n: int, score_threshold: float, probe_k: int):
    """Rank KBs for an unscoped query and pick the best disjoint subtrees.

    Signals (rank-fused, RRF): query<->card dense similarity, IDF-weighted card
    overlap, metadata keyword hits, and — for mode="auto" — a platform-wide
    balanced content probe (best chunk cosine per KB). Mode "meta" uses the
    catalogue only. Returns (discovery, selected_scope_ids, errors).
    """
    errors: list = []
    rows = [k for k in kb_rows if _kid(k) and _kid(k) not in inactive_ids]
    empty = {"mode": mode, "selected_ids": [], "fallback": "platform",
             "kb_candidates": [], "searched_kb_count": 0, "signals": {}, "ms": 0}
    if not rows:
        return empty, [], errors
    t0 = time.perf_counter()
    children_of: dict = {}
    for k in rows:
        p = _kparent(k)
        if p:
            children_of.setdefault(p, set()).add(_kid(k))
    cards = []
    for k in rows:
        name = str(k.get("name") or "")
        path = str(k.get("path") or "")
        desc = str(k.get("description") or "")
        cards.append({
            "kb_id": _kid(k), "name": name, "path": path,
            "doc_count": int(k.get("doc_count") or k.get("documentCount") or 0),
            "leaf": _kid(k) not in children_of,
            "card_tokens": _ghr_tokens(" ".join([name, path.replace("/", " "), desc])),
            "name_tokens": _ghr_tokens(name),
            "text": f"{name}. {path.replace('/', ' > ')}. {desc}"[:600],
            "lexical": 0.0, "metadata": 0.0, "dense": 0.0, "content": 0.0, "score": 0.0})
    allowed = {c["kb_id"] for c in cards}

    freq: dict = {}
    for c in cards:
        for tok in c["card_tokens"]:
            freq[tok] = freq.get(tok, 0) + 1
    n_cards = len(cards)

    def _idf(tok: str) -> float:
        return math.log((n_cards + 1.0) / (freq.get(tok, 0) + 1.0)) + 1.0

    for c in cards:
        c["lexical"] = round(
            sum(_idf(t) for t in qtok & c["card_tokens"])
            + 2.0 * sum(_idf(t) for t in qtok & c["name_tokens"]), 3)

    meta_query = (query if _has_cjk(query)
                  else " ".join(sorted(t for t in qtok if t.isascii() and len(t) >= 2))[:400] or query)

    async def _meta():
        try:
            ms = await client.kb_search(meta_query, top_k=30, kb_id="")
            return (ms.get("hits") or []) if isinstance(ms, dict) and ms.get("success") else []
        except Exception as exc:  # noqa: BLE001
            errors.append({"lane": "discovery_metadata",
                           "error": f"{type(exc).__name__}: {exc}"[:160]})
            return []

    async def _dense():
        try:
            emb = await client.embed_texts([query] + [c["text"] for c in cards])
            if not isinstance(emb, dict) or emb.get("success") is False:
                errors.append({"lane": "discovery_dense", "error": str(
                    (emb.get("error") if isinstance(emb, dict) else None) or "embed_failed")[:160]})
                return None
            vecs = emb.get("embeddings")
            if not isinstance(vecs, list) or len(vecs) != len(cards) + 1:
                errors.append({"lane": "discovery_dense", "error": "unexpected embedding shape"})
                return None
            return vecs
        except Exception as exc:  # noqa: BLE001
            errors.append({"lane": "discovery_dense",
                           "error": f"{type(exc).__name__}: {exc}"[:160]})
            return None

    meta_hits, vecs = await asyncio.gather(_meta(), _dense())
    by_id = {c["kb_id"]: c for c in cards}
    for h in meta_hits:
        if not isinstance(h, dict):
            continue
        kid = h.get("kbId") or h.get("kb_id") or ""
        if kid in allowed:
            try:
                sc = float(h.get("score") or 0.0)
            except (TypeError, ValueError):
                sc = 0.0
            by_id[kid]["metadata"] = max(by_id[kid]["metadata"], min(sc, 20.0))
    if vecs is not None:
        qv = [float(x) for x in vecs[0]]
        qn = math.sqrt(sum(x * x for x in qv)) or 1.0
        for i, c in enumerate(cards):
            cv = [float(x) for x in vecs[i + 1]]
            cn = math.sqrt(sum(x * x for x in cv)) or 1.0
            c["dense"] = round(max(0.0, min(1.0, sum(a * b for a, b in zip(qv, cv)) / (qn * cn))), 4)

    def _rrf(signal_names: tuple) -> None:
        """Add each signal's reciprocal-rank credit to every card's score."""
        for sig in signal_names:
            ranked = sorted((c for c in cards if c[sig] > 0), key=lambda c: (-c[sig], c["path"]))
            for rank, c in enumerate(ranked):
                c["score"] += 1.0 / (60.0 + rank + 1.0)

    probed: list = []
    if mode == "auto":
        # Phase 1: the catalogue alone picks a shortlist; phase 2 probes content
        # only inside it. A platform-wide content probe would touch every
        # tenant's index and cost seconds on a large catalogue (measured
        # 2026-12-19: 6-28 s on 50-247 collections).
        for c in cards:
            c["score"] = 0.0
        _rrf(("dense", "lexical", "metadata"))
        shortlist = [c for c in sorted(cards, key=lambda c: (-c["score"], c["path"]))
                     if c["score"] > 0][:_DISCOVER_PROBE_SHORTLIST]
        probed = [c["kb_id"] for c in shortlist]

        async def _probe_one(c: dict):
            try:
                vs = await client.vector_search(query, kb_id=c["kb_id"], top_k=3,
                                                score_threshold=score_threshold, balance_kbs=True)
                rows = ((vs.get("results") or []) if isinstance(vs, dict)
                        and vs.get("success") else [])
            except Exception as exc:  # noqa: BLE001
                errors.append({"lane": "discovery_probe",
                               "error": f"{c['kb_id'][:8]}: {type(exc).__name__}: {exc}"[:160]})
                rows = []
            best = 0.0
            for r in rows:
                if isinstance(r, dict):
                    try:
                        best = max(best, float(r.get("score") or 0.0))
                    except (TypeError, ValueError):
                        pass
            c["content"] = round(best, 4)

        await asyncio.gather(*[_probe_one(c) for c in shortlist])
        for c in cards:
            c["score"] = 0.0
        _rrf(("content", "dense", "lexical", "metadata"))
    else:
        for c in cards:
            c["score"] = 0.0
        _rrf(("dense", "lexical", "metadata"))

    signals = {}
    for sig in ("content", "dense", "lexical", "metadata"):
        ranked = sorted((c for c in cards if c[sig] > 0), key=lambda c: (-c[sig], c["path"]))
        signals[sig] = {"max": round(ranked[0][sig], 4) if ranked else 0.0, "kbs": len(ranked)}

    # A KB is only a real candidate when at least one signal puts it close to
    # the best KB on that signal; otherwise a weak second tenant would always
    # be searched (dense similarity alone is positive for every KB).
    qualifies: set = set()
    for sig, kind, margin in _DISCOVER_MARGINS:
        best = signals[sig]["max"]
        if best <= 0:
            continue
        for c in cards:
            v = c[sig]
            if v <= 0:
                continue
            if (v >= best - margin) if kind == "abs" else (v >= best * margin):
                qualifies.add(c["kb_id"])

    order = sorted(cards, key=lambda c: (-c["score"], c["path"]))
    selected: list = []
    covered: set = set()
    for c in order:
        if c["score"] <= 0 or c["kb_id"] not in qualifies:
            continue
        kid = c["kb_id"]
        if kid in covered:
            continue
        pick = c
        # Prefer the more specific node when a descendant scores nearly as well.
        descendants = [d for d in order
                       if d["score"] > 0 and kid in _kb_ancestors(rows, d["kb_id"])]
        if descendants and descendants[0]["score"] >= 0.8 * c["score"]:
            pick = descendants[0]
        if pick["kb_id"] in covered:
            continue
        selected.append(pick["kb_id"])
        covered |= (_kb_descendants(rows, {pick["kb_id"]})
                    | _kb_ancestors(rows, pick["kb_id"]))
        if len(selected) >= max(int(top_n), 1):
            break

    disc = {"mode": mode, "selected_ids": selected,
            "fallback": None if selected else "platform",
            "kb_candidates": [dict(
                {k: (round(v, 4) if isinstance(v, float) else v) for k, v in c.items()
                 if k not in ("card_tokens", "name_tokens", "text")},
                selected=c["kb_id"] in selected) for c in order[:10]],
            "searched_kb_count": len(_kb_descendants(rows, set(selected))) if selected else 0,
            "signals": signals,
            "probed": probed,
            "qualifying_kbs": len(qualifies),
            "ms": round((time.perf_counter() - t0) * 1000.0, 1)}
    if not selected:
        errors.append({"lane": "discovery",
                       "error": "no scope candidate qualified; searched the whole allowed platform"})
    return disc, selected, errors


# ── Adaptive content gate + chunk answerability ───────────────────────────────

_ADAPT_CLAMP_LOW = 0.40
_ADAPT_CLAMP_HIGH = 0.62
# R9 fix (P-07): the top selected chunk must have at least some lexical
# grounding in the query (specific-term coverage / answer-type / lexical
# overlap). A top chunk whose answerability is exactly zero is an embedding
# neighbour only — flag low confidence / abstain even if it clears the cosine
# floor (e.g. off-topic query "量子色动力学..." -> 0.5491 with answerability 0).
_GHR_ANSWERABILITY_FLOOR = 0.05

_GHR_ANSWER_CUES = [
    ("time",
     re.compile(r"何时|什么时候|哪[一二三四五六七八九十\d]*[年月日]|几[年月日]|截止|期限|时长|多久|多长|日期|时间"
                r"|\bwhen\b|\bwhich (year|month|date|quarter)\b|\bwhat (year|month|date|deadline)\b"
                r"|\bhow long\b|\bdeadline\b|\btime ?frame\b|\bturnaround\b", re.I),
     re.compile(r"\d{4}|\b\d{1,2}[/.-]\d{1,2}\b|\d{1,2}\s*月\s*\d{1,2}\s*[日号]?|\d{1,2}\s*日"
                r"|\b\d{1,2}\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b"
                r"|\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}\b"
                r"|\d+\s*(工作日|营业日|日历日|小时|天|周|星期|个月|年|days?|weeks?|months?|years?|hours?)\b"
                r"|第[一二三四五六七八九十\d]+[季周月]", re.I)),
    ("quantity",
     re.compile(r"多少|几个|几家|几份|数量|总额|金额|占比|比例|百分比|几分之"
                r"|\bhow (many|much)\b|\bnumber of\b|\bwhat (number|amount|percentage|rate|portion|share)\b"
                r"|\bcount\b|\btotal\b|\bcost\b|\bbudget\b|\bpercentage\b|\bratio\b", re.I),
     re.compile(r"\d")),
    ("person",
     re.compile(r"谁|哪[位名家些]|负责(人|人是谁)|\bwho\b|\bwhich (author|researcher|person|team|company|vendor|owner)\b",
                re.I), None),
]

_GHR_SPECIFIC_RE = re.compile(
    r"\d+(?:[.,]\d+)*%?|[A-Za-z][A-Za-z0-9_\-]{2,}|\"[^\"]{2,40}\"|[\u4e00-\u9fff]+")
_GHR_CJK_FUNC = set("的了吗呢是在和与及或有无不很都也就而等其之对从被把给让向于以为这那哪什么怎样如何多少几谁请问个们来去说道要会能还且但并")
_GHR_LATIN_GENERIC = _GHR_STOP | {"document", "documents", "policy", "policies", "section",
                                  "chapter", "describe", "describes", "mentioned"}


def _ghr_specific_terms(text: str) -> set:
    """Specific query/content terms: numbers, long Latin terms, quoted strings,
    and CJK content bigrams (function-character bigrams dropped)."""
    out: set = set()
    for m in _GHR_SPECIFIC_RE.finditer(text or ""):
        tok = m.group(0)
        if tok[0].isdigit():
            out.add(tok)
        elif tok[0].isascii():
            low = tok.lower().strip('"')
            if len(low) >= 4 and low not in _GHR_LATIN_GENERIC and not low.startswith('"'):
                out.add(low)
        else:
            run = tok.strip()
            if len(run) <= 2:
                if not any(ch in _GHR_CJK_FUNC for ch in run):
                    out.add(run)
            else:
                out.update(run[i:i + 2] for i in range(len(run) - 1)
                           if not any(ch in _GHR_CJK_FUNC for ch in run[i:i + 2]))
    return out


def _ghr_answerability(query: str, content: str, lexical_overlap: float) -> tuple:
    """Heuristic (query, chunk) answerability in [0, 1] plus the answer-type flag.

    Specific-term coverage (numbers, long Latin terms, quoted strings, CJK
    content bigrams) and an answer-type check: a question asking for a
    quantity/time needs a chunk that actually contains a number/date. Returns
    (score, question_type, type_match) where type_match is None when the
    question carries no verifiable type cue.
    """
    terms = _ghr_specific_terms(query)
    qtype, type_ok = None, None
    for name, cue, evidence in _GHR_ANSWER_CUES:
        if cue.search(query):
            qtype = name
            type_ok = bool(evidence.search(content)) if evidence is not None else None
            break
    coverage = 0.0
    if terms:
        coverage = len(terms & _ghr_specific_terms(content)) / len(terms)
    type_part = type_ok if type_ok is not None else lexical_overlap
    return round(0.6 * coverage + 0.4 * float(type_part), 4), qtype, type_ok


def _ghr_pool_stats(values: list) -> dict:
    """Robust stats of the candidate-pool similarities (null-distribution proxy)."""
    if not values:
        return {"n": 0, "median": 0.0, "mad": 0.0, "q25": 0.0, "q75": 0.0, "min": 0.0, "max": 0.0}
    s = sorted(float(v) for v in values)

    def _quantile(p: float) -> float:
        if len(s) == 1:
            return s[0]
        pos = p * (len(s) - 1)
        lo = int(math.floor(pos))
        hi = min(lo + 1, len(s) - 1)
        return s[lo] + (s[hi] - s[lo]) * (pos - lo)

    med = _quantile(0.5)
    mad = 1.4826 * (lambda d: sorted(d)[len(d) // 2] if len(d) % 2 else
                    0.5 * (sorted(d)[len(d) // 2 - 1] + sorted(d)[len(d) // 2]))(
                        [abs(v - med) for v in s])
    return {"n": len(s), "median": round(med, 4), "mad": round(mad, 4),
            "q25": round(_quantile(0.25), 4), "q75": round(_quantile(0.75), 4),
            "min": round(s[0], 4), "max": round(s[-1], 4)}


async def _ghr_search_impl(query: str, kb_scope: str = "", top_k: int = 12,
                         candidate_cap: int = 12, stage1_top_k: int = 20,
                         stage2_top_k: int = 5, score_threshold: float = 0.35,
                         enable_graph_expansion: bool = True,
                         route_top_docs: int = 5,
                         escalate_below: float = 0.45,
                         enable_escalation: bool = False,
                         max_chunk_chars: int = 2000,
                         result_relative_cutoff: float = 0.60,
                         result_min_score: float = 0.48,
                         scope_policy: str = "strict",
                         secondary_doc_chunk_cap: int = 2,
                         confidence_threshold: float = 0.50,
                         scope_discovery: str = "meta",
                         discovery_top_k: int = 8,
                         gate_mode: str = "fixed",
                         adaptive_k: float = 3.0,
                         adaptive_z_min: float = 3.0,
                         answerability_weight: float = 0.0,
                         rerank: bool = False,
                         rerank_min_score: float = 0.0,
                         principal: dict | None = None) -> str:
    """Governed Hierarchical Retrieval (GHR v2.4, content-first fusion): scope-aware
    evidence allocation over the KB management tree with tenant access control,
    query-only scope discovery, a governed source budget and a content gate.

    Defaults were calibrated on the dev half of the 2026-12-19 governance arena
    (see review/governance-arena-v24-20261219/calibration.json): the optional
    stages stay opt-in because they did not improve the held-out metrics.

    Pipeline:
      1. Identity + ACL: the caller is resolved from its access token (MCP: the
         service account; Web: the logged-in user). When a tenant registry is
         enabled, a scope outside the caller's tenants is refused (403
         `scope_forbidden`) and unscoped queries only search allowed tenants.
      2. Scope: resolve `kb_scope` (UUID/path/name) and EVERY descendant KB.
         Explicit scopes are STRICT by default (an unresolvable scope returns no
         evidence instead of searching the platform); `scope_policy="guarded"`
         (or legacy `enable_escalation=True`) opts into parent/root escalation.
         Without `kb_scope`, scope discovery ranks KBs by catalogue cards
         (dense + lexical + metadata) and searches only the top
         `discovery_top_k` disjoint subtrees; `scope_discovery="auto"` adds a
         content probe inside the catalogue shortlist (more accurate but
         slower), `"off"` is the legacy whole-platform search.
      3. Content lanes (`two_stage_search` + `vector_search`) run per selected
         scope; catalogue/document metadata is loaded lazily (only KBs that
         contributed content or metadata hits) behind a short-TTL cache, and is
         only a weak prior on chunks the content lanes actually found.
      4. Rank by cosine + small route/lexical priors (+ optional answerability
         bonus); allocate across source documents with a hard
         `secondary_doc_chunk_cap` for every non-primary source doc.
      5. Content gate: `fixed` drops chunks below
         `max(result_min_score, result_relative_cutoff * top_sim)`; `adaptive`
         derives the absolute floor from the candidate pool's own similarity
         distribution (median + k*MAD, clamped) and flags low z-scores. The top
         chunk is always preserved and marked `low_confidence` /
         `abstain_recommended` when evidence is weak.
      6. Optional cross-encoder `rerank` of the kept chunks (backend service;
         the pre-rerank order is kept when the reranker is unavailable).
      7. Return a verbatim citation contract, per-result provenance and a
         `trace` (steps, scope boundary, gate pool, dropped items).

    Args:
        query: user question
        kb_scope: optional kb_id / path / name; parent scopes include child KBs
        top_k: chunk result target (default 12)
        candidate_cap: maximum chunks returned (default 12)
        stage1_top_k / stage2_top_k: two-stage coarse/fine sizes
        score_threshold: vector/two-stage similarity threshold (default 0.35)
        enable_graph_expansion: pass through to two_stage_search
        route_top_docs: maximum catalogue source-doc groups used as a weak
            prior (0 disables the route prior; ablation knob)
        escalate_below: best cosine threshold under which guarded escalation runs
        enable_escalation: legacy opt-in for guarded parent/global escalation
            (default False; explicit True also enables guarded escalation)
        max_chunk_chars: per-chunk content cap (default 2000)
        result_relative_cutoff: content-gate ratio applied to the selected top
            cosine (default 0.60; 0 disables the relative gate)
        result_min_score: absolute content-gate cosine floor (default 0.48;
            0 disables the absolute floor)
        scope_policy: "strict" (default; never leave the requested scope) or
            "guarded" (allow parent/root escalation when evidence is weak)
        secondary_doc_chunk_cap: hard chunk budget per non-primary source
            document (default 2; must be >= 1)
        confidence_threshold: top-similarity floor below which the response is
            flagged low-confidence / abstain_recommended (default 0.50)
        scope_discovery: behaviour without kb_scope: "meta" (default: catalogue
            cards only), "auto" (catalogue + shortlisted content probe),
            "off" (legacy whole-platform search)
        discovery_top_k: max disjoint subtrees searched after discovery (default 8)
        gate_mode: "fixed" (default) or "adaptive" (pool-derived absolute floor)
        adaptive_k: adaptive absolute floor = pool median + k * MAD (default 3.0)
        adaptive_z_min: top-chunk z-score below which evidence is low-confidence
            in adaptive mode (default 3.0)
        answerability_weight: weight of the answerability bonus in the fused
            score, 0..0.1 (default 0 = off)
        rerank: cross-encoder rerank of the kept chunks (default False)
        rerank_min_score: drop reranked chunks below this rerank score
            (default 0 = reorder only)
        principal: resolved caller identity (internal; set by the entry points)
    """
    if not query.strip():
        return _j({"success": False, "error": "query must not be empty"})
    policy = str(scope_policy or "strict").strip().lower()
    if policy not in ("strict", "guarded"):
        return _j({"success": False, "status": 400,
                   "error": "scope_policy must be 'strict' or 'guarded'"})
    numeric = {"top_k": top_k, "candidate_cap": candidate_cap,
               "stage1_top_k": stage1_top_k, "stage2_top_k": stage2_top_k,
               "score_threshold": score_threshold, "route_top_docs": route_top_docs,
               "escalate_below": escalate_below, "max_chunk_chars": max_chunk_chars,
               "result_relative_cutoff": result_relative_cutoff,
               "result_min_score": result_min_score,
               "secondary_doc_chunk_cap": secondary_doc_chunk_cap,
               "confidence_threshold": confidence_threshold,
               "discovery_top_k": discovery_top_k, "adaptive_k": adaptive_k,
               "adaptive_z_min": adaptive_z_min,
               "answerability_weight": answerability_weight,
               "rerank_min_score": rerank_min_score}
    for name, value in numeric.items():
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            return _j({"success": False, "status": 400,
                       "error": f"{name} must be a finite non-negative number"})
    if int(secondary_doc_chunk_cap) < 1:
        return _j({"success": False, "status": 400,
                   "error": "secondary_doc_chunk_cap must be >= 1"})
    secondary_cap = int(secondary_doc_chunk_cap)
    escalation_allowed = bool(enable_escalation) or policy == "guarded"
    effective_scope_policy = "guarded" if escalation_allowed else "strict"
    discovery_mode = str(scope_discovery or "meta").strip().lower()
    if discovery_mode not in ("auto", "meta", "off"):
        return _j({"success": False, "status": 400,
                   "error": "scope_discovery must be 'auto', 'meta' or 'off'"})
    gmode = str(gate_mode or "fixed").strip().lower()
    if gmode not in ("fixed", "adaptive"):
        return _j({"success": False, "status": 400,
                   "error": "gate_mode must be 'fixed' or 'adaptive'"})
    if int(discovery_top_k) < 1:
        return _j({"success": False, "status": 400, "error": "discovery_top_k must be >= 1"})
    disc_top = int(discovery_top_k)
    ans_w = float(answerability_weight)
    if ans_w > 0.1:
        return _j({"success": False, "status": 400,
                   "error": "answerability_weight must be <= 0.1"})
    principal = principal or dict(_ANON)
    t_start = time.perf_counter()
    client = _client()
    qtok = _ghr_tokens(query)
    inactive_ids = _kb_inactive_ids()
    _, question_type, _ = _ghr_answerability(query, "", 0.0)
    timing = {"catalog_ms": 0.0, "discovery_ms": 0.0, "content_ms": 0.0, "docs_ms": 0.0,
              "rerank_ms": 0.0, "total_ms": 0.0, "catalog_cache_hit": False,
              "doc_cache_hits": 0, "doc_fetches": 0}
    steps: list[dict] = []

    def _step(name: str, t0: float, detail: str = "") -> None:
        steps.append({"step": name, "ms": round((time.perf_counter() - t0) * 1000.0, 1),
                      "detail": detail})

    # ── 1. Tree-aware catalogue (short-TTL cache) + tenant ACL + scope ──
    errors: list[dict] = []
    t_cat = time.perf_counter()
    catalog, cat_hit = await _ghr_cached("catalog", lambda: _ghr_catalog_rows(errors))
    timing["catalog_cache_hit"] = bool(cat_hit)
    kb_rows = list((catalog or {}).get("rows") or [])
    if catalog is None:
        try:
            kbs = await client.kb_list()
            kb_rows = kbs.get("knowledgeBases") or kbs.get("catalog") or []
        except Exception:  # noqa: BLE001
            kb_rows = []
    timing["catalog_ms"] = round((time.perf_counter() - t_cat) * 1000.0, 1)
    _step("scope_resolve", t_cat, f"rows={len(kb_rows)} cache={bool(cat_hit)}")
    kb_by_id = {_kid(k): k for k in kb_rows if _kid(k)}

    # Tenant ACL: with an enabled registry the searchable tree is the union of
    # the caller's tenants; "*" keeps the whole platform (admins / service).
    acl_reg = _acl_read()
    allowed_ids: set | None = None
    acl_info = {"enforced": False,
                "principal": {k: principal.get(k, "") for k in ("id", "username", "role")},
                "allowed_tenants": None, "scope_tenants": [], "allowed_kb_count": None}
    if acl_reg:
        tenants = _acl_allowed_tenants(acl_reg, principal)
        if tenants is None:
            acl_info.update(enforced=True, allowed_tenants=["*"])
        else:
            allowed_ids = _acl_tenant_kb_ids(acl_reg, kb_rows, tenants)
            acl_info.update(enforced=True, allowed_tenants=tenants,
                            allowed_kb_count=len(allowed_ids))
            kb_rows = [k for k in kb_rows if _kid(k) in allowed_ids]

    scope_row = None
    scope_ids: set[str] = set()
    if kb_scope:
        scope_row = next((k for k in kb_rows
                          if kb_scope in (k.get("kbId") or k.get("kb_id"),
                                          k.get("path"), k.get("name"))), None)
        if scope_row is not None:
            scope_ids = _kb_descendants(kb_rows, {_kid(scope_row)})
    scope_not_found = bool(kb_scope) and scope_row is None
    acl_restricted = acl_info["enforced"] and acl_info["allowed_tenants"] != ["*"]
    if scope_not_found and acl_restricted:
        # "Outside my tenants" and "does not exist" are indistinguishable to the
        # caller: an enforced registry must not leak catalogue enumeration.
        return _j({"success": False, "status": 403, "error": "scope_forbidden",
                   "detail": "requested scope is outside the caller's allowed tenants",
                   "scope": {"requested": kb_scope, "policy": effective_scope_policy,
                             "acl": acl_info}})
    if scope_row is not None and acl_restricted:
        sid = _kid(scope_row)
        acl_info["scope_tenants"] = [
            t for t in acl_info["allowed_tenants"] if sid in _acl_tenant_kb_ids(acl_reg, kb_rows, [t])]
    # A scope that cannot be resolved must never widen into a platform search:
    # strict returns no evidence; only guarded callers keep the legacy fallback.
    scope_unresolved = scope_not_found and not escalation_allowed
    scope_id = ("" if scope_row is None else
                (scope_row.get("kbId") or scope_row.get("kb_id")
                 or scope_row.get("path") or kb_scope))

    # ── Content lanes start immediately; catalogue/metadata work overlaps ──
    # route_top_docs>0 keeps the legacy lane key for observability (count 0):
    # catalogue routing is a weak prior now, not a separate vector lane.
    route_top = max(int(route_top_docs), 0)
    lanes_n: dict[str, int] = {"catalogue_route": 0} if route_top > 0 else {}
    two_stage_fallback_dropped = 0

    async def _collect(label: str, coro) -> list:
        nonlocal two_stage_fallback_dropped
        try:
            data = await coro
        except Exception as exc:  # noqa: BLE001
            errors.append({"lane": label, "error": f"{type(exc).__name__}: {exc}"[:200]})
            return []
        if not isinstance(data, dict) or data.get("success") is False:
            if isinstance(data, dict):
                errors.append({"lane": label, "error": str(data.get("error") or "failed")[:200]})
            return []
        if label.startswith("two_stage"):
            raw = (data.get("stage2") or {}).get("results") or []
            good = []
            for r in raw:
                if not isinstance(r, dict):
                    continue
                # Stage1 fallback previews (500-char chunk_index=0 rows scaled by
                # BM25/weight) are not chunk evidence; never fuse them.
                if str(r.get("score_source") or "") == "stage1":
                    two_stage_fallback_dropped += 1
                    continue
                try:
                    sc = float(r.get("score") or 0.0)
                except (TypeError, ValueError):
                    sc = 0.0
                if not math.isfinite(sc) or sc <= 0.0 or sc > 1.2:
                    two_stage_fallback_dropped += 1
                    continue
                good.append(r)
            return good
        return data.get("results") or []

    async def _retrieve(kbid: str):
        jobs = [
            ("two_stage", _collect("two_stage", client.two_stage_search(
                query, kb_id=kbid, stage1_top_k=int(stage1_top_k),
                stage2_top_k=int(stage2_top_k),
                enable_graph_expansion=enable_graph_expansion,
                score_threshold=score_threshold, balance_kbs=True,
                allow_scope_fallback=False))),
            ("vector", _collect("vector", client.vector_search(
                query, kb_id=kbid, top_k=max(int(top_k) * 3, 36),
                score_threshold=score_threshold, balance_kbs=True))),
        ]
        values = await asyncio.gather(*[job[1] for job in jobs])
        return [(job[0], rows) for job, rows in zip(jobs, values)]

    # Unscoped queries: discover the candidate subtrees first (catalogue cards
    # + optional content probe), then search only inside them.
    discovery = None
    disc_scopes: list = []
    if not kb_scope and discovery_mode != "off" and not scope_unresolved:
        t_disc = time.perf_counter()
        discovery, disc_scopes, disc_errors = await _ghr_discover(
            client, query, qtok, kb_rows, inactive_ids, discovery_mode, disc_top,
            score_threshold, max(int(top_k) * 3, 36))
        errors.extend(disc_errors)
        timing["discovery_ms"] = round((time.perf_counter() - t_disc) * 1000.0, 1)
        _step("discovery", t_disc, f"mode={discovery_mode} selected={len(disc_scopes)} "
                                   f"fallback={discovery.get('fallback')}")
        for kid in disc_scopes:
            scope_ids |= _kb_descendants(kb_rows, {kid})

    async def _retrieve_many(kbids: list):
        """Content lanes over several disjoint scopes concurrently."""
        if not kbids:
            return await _retrieve("")
        lists = await asyncio.gather(*[_retrieve(k) for k in kbids])
        return [lane for lanes in lists for lane in lanes]

    async def _no_content():
        return []

    if scope_unresolved:
        content_task = asyncio.create_task(_no_content())
    elif kb_scope:
        content_task = asyncio.create_task(_retrieve(scope_id))
    else:
        # discovery fallback ("platform") and mode "off" search every allowed KB
        content_task = asyncio.create_task(_retrieve_many(disc_scopes))

    # Defence in depth, enforced again when lanes are merged: under a restricted
    # identity every chunk must come from an allowed KB, and a strict explicit
    # scope only from its own subtree (a backend lane can never widen it).
    kb_filter: set | None = None
    if acl_restricted:
        kb_filter = allowed_ids or set()
    elif scope_ids and not escalation_allowed:
        kb_filter = scope_ids

    def _kb_context_text(kid: str) -> str:
        # Route cards use KB/folder NAMES only, never ancestor descriptions:
        # a parent description that mentions a sub-KB (e.g. "RAG, CRAG") would
        # otherwise make every document under that parent match those tokens.
        parts, seen = [], set()
        cur = kb_by_id.get(kid)
        while cur and (cur.get("kbId") or cur.get("kb_id")) not in seen:
            cid = cur.get("kbId") or cur.get("kb_id")
            seen.add(cid)
            parts.append(str(cur.get("name") or ""))
            pid = cur.get("parentId") or cur.get("parent_id") or ""
            cur = kb_by_id.get(pid) if pid else None
        return " ".join(parts)

    # ── 2. Catalogue route: metadata keyword scan (weak prior only) ──
    # Content retrieval is already running in `content_task`. The metadata scan
    # runs in parallel; document metadata is loaded lazily once the content
    # lanes are back (see below), so only KBs that actually contributed pay.
    t_content0 = time.perf_counter()
    doc_meta: dict = {}

    def _scope_hint(kid: str) -> str:
        return str((kb_by_id.get(kid) or {}).get("path") or kid or "")

    meta_targets = ([((scope_row or {}).get("path") or scope_id or "")]
                    if kb_scope and not scope_unresolved
                    else ([] if kb_scope else ([_scope_hint(k) for k in disc_scopes] or [""])))

    async def _metadata_scan():
        hits: list = []
        err = None
        try:
            # Feed the metadata scan only stopword-filtered query terms for Latin
            # queries; the raw natural-language question lets "the/are/what" match
            # nearly every document description and swamp the route score. CJK
            # queries stay raw because the metadata service tokenizes CJK runs.
            if _has_cjk(query):
                meta_query = query
            else:
                meta_query = " ".join(sorted(t for t in qtok if t.isascii() and len(t) >= 2))[:400] or query
            scans = await asyncio.gather(*[
                client.kb_search(meta_query, top_k=max(int(route_top_docs) * 2, 10), kb_id=t)
                for t in meta_targets])
            for ms in scans:
                if isinstance(ms, dict) and ms.get("success"):
                    hits.extend(ms.get("hits") or [])
                elif isinstance(ms, dict) and err is None:
                    err = str(ms.get("error") or "failed")[:160]
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"[:160]
        return hits, err

    meta_task = asyncio.create_task(_metadata_scan())

    async def _fetch_docs(kid: str):
        """Document metadata of one KB behind the short-TTL cache.

        Failed reads return (kid, None, error) and are never cached."""
        err_box: list = []

        async def _load():
            try:
                data = await client.kb_get_documents(kid)
            except Exception as exc:  # noqa: BLE001 — route is advisory
                err_box.append(f"{type(exc).__name__}: {exc}"[:180])
                return None
            if (not isinstance(data, dict) or "documents" not in data
                    or data.get("success") is False):
                msg = (data.get("error") if isinstance(data, dict) else None) or "failed"
                err_box.append(str(msg)[:180])
                return None
            return {"documents": [d for d in (data.get("documents") or [])
                                  if isinstance(d, dict)]}

        data, hit = await _ghr_cached(f"docs:{kid}", _load)
        if hit:
            timing["doc_cache_hits"] += 1
        else:
            timing["doc_fetches"] += 1
        return kid, data, (err_box[0] if err_box else None)

    lane_lists = await content_task
    for label, rows in lane_lists:
        lanes_n[label] = lanes_n.get(label, 0) + len(rows)
    timing["content_ms"] = round((time.perf_counter() - t_content0) * 1000.0, 1)
    _step("content", t_content0, f"chunks={sum(len(r) for _, r in lane_lists)}")
    meta_hits, meta_error = await meta_task

    # Lazy metadata: only KBs that contributed content or a metadata hit pay the
    # document-metadata round trip (root scopes no longer fan out to every
    # descendant KB).
    need_kbs = {r.get("kb_id") or "" for _, rows in lane_lists
                for r in rows if isinstance(r, dict)}
    need_kbs |= {(h.get("kbId") or h.get("kb_id") or "")
                 for h in meta_hits if isinstance(h, dict)}
    need_kbs.discard("")
    need_kbs = {k for k in need_kbs if k not in inactive_ids}
    if kb_scope and scope_ids:
        need_kbs &= scope_ids
    fetched_docs = []
    t_docs = time.perf_counter()
    if need_kbs:
        doc_sem = asyncio.Semaphore(6)

        async def _fetch_limited(kid: str):
            async with doc_sem:
                return await _fetch_docs(kid)

        fetched_docs = await asyncio.gather(*[_fetch_limited(kid) for kid in sorted(need_kbs)])
        for kid, docs, err in fetched_docs:
            if err:
                errors.append({"lane": "catalogue_docs", "error": f"{kid[:8]}: {err}"[:180]})
                continue
            for d in (docs.get("documents") or []):
                name = d.get("name") or ""
                dp = _hyb_norm(d.get("path") or d.get("doc_path") or name)
                if not dp:
                    continue
                tags = d.get("tags") or []
                if isinstance(tags, (list, tuple)):
                    tags_txt = " ".join(str(t) for t in tags)
                else:
                    tags_txt = str(tags)
                desc = d.get("description") or ""
                card = f"{name} {desc} {tags_txt} {_kb_context_text(kid)}"
                doc_meta[(kid, dp)] = {
                    "kb_id": kid, "doc_path": dp, "name": name,
                    "card_tokens": _ghr_tokens(card),
                    "name_tokens": _ghr_tokens(_ghr_source_name(name)),
                    "tag_tokens": _ghr_tokens(tags_txt),
                    "description": desc,
                }
    timing["docs_ms"] = round((time.perf_counter() - t_docs) * 1000.0, 1)
    _step("metadata", t_docs, f"kbs={len(need_kbs)} fetches={timing['doc_fetches']} "
                              f"cache_hits={timing['doc_cache_hits']}")
    meta_paths: dict = {}
    for h in meta_hits:
        if not isinstance(h, dict):
            continue
        dp = _hyb_norm(h.get("path") or h.get("doc_path") or "")
        kid = h.get("kbId") or h.get("kb_id") or ""
        if dp:
            meta_paths[(kid, dp)] = float(h.get("score") or 0.0)
            if (kid, dp) not in doc_meta:
                hname = h.get("docName") or h.get("name") or ""
                hkb = h.get("kbName") or ""
                hdesc = h.get("description") or ""
                card = f"{hname} {hdesc} {hkb} {_kb_context_text(kid)}"
                doc_meta[(kid, dp)] = {
                    "kb_id": kid, "doc_path": dp, "name": hname,
                    "card_tokens": _ghr_tokens(card),
                    "name_tokens": _ghr_tokens(_ghr_source_name(hname)),
                    "tag_tokens": set(),
                    "description": hdesc,
                }
    # Group split parts of the same source document (e.g. "book (part 3 of 23).md")
    # so one long document cannot occupy every route slot; route cards become
    # source-document cards, and route becomes a weak prior on content chunks.
    path_group: dict = {}
    groups: dict = {}
    for (kid, dp), d in doc_meta.items():
        gk = _ghr_source_key(kid, dp)
        path_group[(kid, dp)] = gk
        g = groups.get(gk)
        if g is None:
            g = {"kb_id": kid, "source_key": gk[1], "doc_paths": [],
                 "name": _ghr_source_name(d["name"]), "card_tokens": set(),
                 "name_tokens": set(d["name_tokens"]), "tag_tokens": set(),
                 "description": d.get("description") or "", "doc_path": dp}
            groups[gk] = g
        g["doc_paths"].append(dp)
        g["card_tokens"] |= d["card_tokens"]
        g["tag_tokens"] |= d["tag_tokens"]
        if dp < g["doc_path"]:
            g["doc_path"] = dp

    meta_group_score: dict = {}
    for (kid, dp), sc in meta_paths.items():
        gk = path_group.get((kid, dp)) or _ghr_source_key(kid, dp)
        meta_group_score[gk] = max(meta_group_score.get(gk, 0.0), float(sc or 0.0))

    group_freq: dict[str, int] = {}
    for g in groups.values():
        for tok in (g["card_tokens"] | g["name_tokens"] | g["tag_tokens"]):
            group_freq[tok] = group_freq.get(tok, 0) + 1
    n_groups = max(len(groups), 1)

    def _route_idf(tok: str) -> float:
        return math.log((n_groups + 1.0) / (group_freq.get(tok, 0) + 1.0)) + 1.0

    route_rows = []
    for gk, g in groups.items():
        card_hits = qtok & g["card_tokens"]
        name_hits = qtok & g["name_tokens"]
        tag_hits = qtok & g["tag_tokens"]
        meta_score = meta_group_score.get(gk, 0.0)
        if not card_hits and meta_score <= 0:
            continue
        overlap = round(
            sum(_route_idf(t) for t in card_hits)
            + 2.0 * sum(_route_idf(t) for t in name_hits)
            + sum(_route_idf(t) for t in tag_hits), 3)
        score = float(overlap) + min(meta_score, 20.0) * 0.25
        route_rows.append({
            "kb_id": g["kb_id"], "doc_path": g["doc_path"], "name": g["name"],
            "source_key": g["source_key"], "doc_paths": sorted(g["doc_paths"]),
            "overlap": round(score, 3), "lexical_overlap": overlap,
            "metadata_score": round(meta_score, 3),
            "matched_terms": sorted(card_hits)[:12],
        })
    route_sorted = sorted(route_rows, key=lambda r: (-r["overlap"], r["doc_path"]))
    positive_route = [r for r in route_sorted if r["overlap"] > 0]
    selected_route = positive_route[:route_top] if route_top else []
    route_paths = [r["doc_path"] for r in selected_route]
    route_confidence = "low"
    if positive_route:
        top = positive_route[0]["overlap"]
        second = positive_route[1]["overlap"] if len(positive_route) > 1 else 0.0
        if top >= 3.0 or (top >= 1.0 and top - second >= 1.0):
            route_confidence = "high"
        else:
            route_confidence = "medium"
    route_prior: dict = {}
    if route_top and positive_route:
        max_overlap = max(r["overlap"] for r in positive_route) or 1.0
        for r in positive_route:
            route_prior[(r["kb_id"], r["source_key"])] = min(
                1.0, max(0.0, float(r["overlap"]) / max_overlap))

    # ── 3. Content lanes (two-stage + scope-wide vector), already awaited above ──

    def _merge(lists_in: list) -> list:
        nonlocal two_stage_fallback_dropped
        chunks: dict = {}
        for label, rows in lists_in:
            base_label = label.replace("_escalated", "")
            weight = 0.9 if label.endswith("_escalated") else 1.0
            for rank, r in enumerate(rows):
                if not isinstance(r, dict):
                    continue
                if base_label == "two_stage" and str(r.get("score_source") or "") == "stage1":
                    two_stage_fallback_dropped += 1
                    continue
                dp = _hyb_norm(r.get("doc_path") or "")
                if not dp:
                    continue
                kb = r.get("kb_id") or ""
                if kb and kb in inactive_ids:
                    continue
                if kb_filter is not None and kb not in kb_filter:
                    continue
                try:
                    sc = float(r.get("score") or 0.0)
                except (TypeError, ValueError):
                    sc = 0.0
                if not math.isfinite(sc) or sc > 1.2:
                    two_stage_fallback_dropped += 1
                    continue
                if sc < 0.0:
                    sc = 0.0
                key = (kb, dp, r.get("chunk_index", 0))
                e = chunks.get(key)
                if e is None:
                    meta = doc_meta.get((kb, dp)) or {}
                    gk = path_group.get((kb, dp)) or _ghr_source_key(kb, dp)
                    content = str(r.get("content") or "")
                    lexical_ratio = (
                        len(qtok & _ghr_tokens(content)) / max(len(qtok), 1)
                        if qtok else 0.0)
                    ans_score, _, ans_type_ok = _ghr_answerability(query, content, lexical_ratio)
                    e = {"content": content, "doc_path": dp,
                         "doc_name": meta.get("name") or "",
                         "chunk_index": r.get("chunk_index", 0), "kb_id": kb,
                         "similarity": 0.0, "score": 0.0, "fused_score": 0.0,
                         "rrf": 0.0, "sources": [],
                         "stage1_score": r.get("stage1_score"),
                         "source_group": gk,
                         "route_prior": route_prior.get(gk, 0.0),
                         "lexical_overlap": round(lexical_ratio, 3),
                         "answerability": ans_score,
                         "answer_type_match": ans_type_ok}
                    chunks[key] = e
                if sc > e["similarity"]:
                    e["similarity"] = sc
                if (r.get("content") and
                        len(str(r.get("content"))) > len(str(e["content"] or ""))):
                    e["content"] = r["content"]
                if label not in e["sources"]:
                    e["sources"].append(label)
                e["rrf"] += weight / (60.0 + rank + 1.0)
                if e.get("stage1_score") is None and r.get("stage1_score") is not None:
                    e["stage1_score"] = r["stage1_score"]
        out = []
        for e in chunks.values():
            sim = min(max(float(e.get("similarity") or 0.0), 0.0), 1.0)
            e["similarity"] = round(sim, 4)
            e["score"] = round(sim, 4)
            e["fused_score"] = round(
                sim + 0.04 * float(e.get("route_prior") or 0.0)
                + 0.03 * float(e.get("lexical_overlap") or 0.0)
                + ans_w * float(e.get("answerability") or 0.0), 6)
            e["rrf"] = round(float(e["rrf"]), 6)
            out.append(e)
        return out

    def _select_top(merged_rows: list, cap: int) -> list:
        if not merged_rows:
            return []
        cap = max(int(cap), 1)
        ranked = sorted(
            merged_rows,
            key=lambda x: (-x["fused_score"], -x["similarity"],
                           x["doc_path"], x["chunk_index"]))
        by_group: dict = {}
        for c in ranked:
            by_group.setdefault(c["source_group"], []).append(c)
        group_order = sorted(
            by_group.items(),
            key=lambda kv: (-kv[1][0]["fused_score"], -kv[1][0]["similarity"], str(kv[0])))
        primary_group = group_order[0][0] if group_order else None
        top_sim = max((c["similarity"] for c in ranked), default=0.0)
        cutoff = max(0.35, top_sim * 0.85)
        secondary = [
            g for g, cs in group_order[1:]
            if cs and cs[0]["similarity"] >= cutoff
        ]
        reserves = []
        max_secondary = 1
        for g in secondary[:max_secondary]:
            reserves.extend(by_group[g][:min(2, secondary_cap)])
        if cap >= 4:
            reserves = reserves[:max(2, cap // 2)]
        selected = []
        seen = set()

        def _key(c):
            return (c["kb_id"], c["doc_path"], c["chunk_index"])

        def _add(c):
            k = _key(c)
            if k in seen:
                return False
            seen.add(k)
            selected.append(c)
            return True

        for c in reserves:
            if len(selected) >= cap:
                break
            _add(c)
        group_count: dict = {}
        for c in selected:
            group_count[c["source_group"]] = group_count.get(c["source_group"], 0) + 1

        def _secondary_allowed(c) -> bool:
            g = c["source_group"]
            return g == primary_group or group_count.get(g, 0) < secondary_cap

        for c in ranked:
            if len(selected) >= cap:
                break
            if _key(c) in seen or not _secondary_allowed(c):
                continue
            if _add(c):
                group_count[c["source_group"]] = group_count.get(c["source_group"], 0) + 1
        if len(selected) < cap:
            for c in ranked:
                if len(selected) >= cap:
                    break
                if _key(c) in seen or not _secondary_allowed(c):
                    continue
                _add(c)
        selected.sort(
            key=lambda x: (-x["fused_score"], -x["similarity"],
                           x["doc_path"], x["chunk_index"]))
        return selected

    merged = _merge(lane_lists)
    fallback_steps: list[str] = []
    scope_fallback = "scope_not_found" if scope_not_found else None
    best = max((m["similarity"] for m in merged), default=0.0)

    # ── 4. Guarded escalation: parent -> repository root when scoped evidence is weak ──
    # "Global" must mean the root ancestor of this scope, never an empty kb_id:
    # an empty kb_id searches every KB on the platform (other projects/tenants).
    def _scope_root(kid: str) -> str:
        cur = kb_by_id.get(kid)
        seen: set[str] = set()
        while cur and kid not in seen:
            seen.add(kid)
            pid = cur.get("parentId") or cur.get("parent_id") or ""
            if not pid or pid in inactive_ids or pid not in kb_by_id:
                break
            kid = pid
            cur = kb_by_id.get(kid)
        return kid or scope_id

    if (not merged or best < escalate_below) and escalation_allowed and kb_scope and not scope_not_found:
        targets: list[tuple[str, str]] = []
        target_ids: set[str] = set()
        if scope_row is not None:
            parent_id = scope_row.get("parentId") or scope_row.get("parent_id") or ""
            if parent_id and parent_id not in inactive_ids and parent_id != scope_id:
                targets.append(("parent", parent_id))
                target_ids.add(parent_id)
        root_target = _scope_root(scope_id)
        if (root_target and root_target != scope_id and root_target not in inactive_ids
                and root_target not in target_ids):
            targets.append(("global", root_target))
        for label, target in targets:
            if target == scope_id:
                continue
            fallback_steps.append(label)
            extra = await _retrieve(target)
            for lane, rows in extra:
                lanes_n[f"{lane}_escalated"] = len(rows)
                lane_lists.append((f"{lane}_escalated", rows))
            merged = _merge(lane_lists)
            best = max((m["similarity"] for m in merged), default=0.0)
            if merged and best >= escalate_below:
                break
        if fallback_steps:
            scope_fallback = "+".join(fallback_steps)

    out_cap = max(int(candidate_cap), 1)
    t_sel = time.perf_counter()
    chosen = _select_top(merged, out_cap)
    gate_ratio = float(result_relative_cutoff)
    gate_min = float(result_min_score)
    conf_threshold = float(confidence_threshold)
    selected_before_gate = len(chosen)
    top_selected = max((float(c.get("similarity") or 0.0) for c in chosen), default=0.0)

    def _kb_label(kid: str) -> dict:
        row = kb_by_id.get(kid) or {}
        return {"kb_name": str(row.get("name") or ""), "kb_path": str(row.get("path") or "")}

    # Candidate-pool similarity distribution = the scope's own null model.
    pool = _ghr_pool_stats([float(m.get("similarity") or 0.0) for m in merged])
    gated = gate_ratio > 0.0 or gate_min > 0.0 or gmode == "adaptive"
    abs_floor = gate_min
    adaptive_info = None
    z_top = None
    if gmode == "adaptive" and pool.get("n"):
        sigma = max(float(pool.get("mad") or 0.0), 0.01)
        abs_floor = min(max(float(pool["median"]) + float(adaptive_k) * sigma,
                            _ADAPT_CLAMP_LOW), _ADAPT_CLAMP_HIGH)
        if chosen:
            z_top = (top_selected - float(pool["median"])) / sigma
        adaptive_info = {"k": float(adaptive_k), "z_min": float(adaptive_z_min),
                         "z_top": round(z_top, 2) if z_top is not None else None,
                         "abs_floor": round(abs_floor, 4),
                         "clamp_low": _ADAPT_CLAMP_LOW, "clamp_high": _ADAPT_CLAMP_HIGH}
    gate_floor = 0.0
    gate_dropped = 0
    dropped_items: list = []
    if chosen and gated:
        gate_floor = max(abs_floor, top_selected * gate_ratio)
        kept = [c for c in chosen if float(c.get("similarity") or 0.0) >= gate_floor]
        if not kept:
            kept = [chosen[0]]
        gate_dropped = len(chosen) - len(kept)
        kept_ids = {id(c) for c in kept}
        dropped_items = [
            {"kb_id": c["kb_id"], **_kb_label(c["kb_id"]), "doc_path": c["doc_path"],
             "doc_name": c.get("doc_name") or "", "chunk_index": c["chunk_index"],
             "score": round(float(c["similarity"]), 4)}
            for c in chosen if id(c) not in kept_ids]
        chosen = kept
    confidence_limit = max(conf_threshold, abs_floor)
    # P-07: lexical grounding of the top-ranked selected chunk (chosen is
    # sorted by fused_score desc). Zero answerability => not evidence.
    top_answerability = float(chosen[0].get("answerability") or 0.0) if chosen else 0.0
    answerability_low = bool(chosen) and top_answerability < _GHR_ANSWERABILITY_FLOOR
    low_reasons: list = []
    if chosen:
        if top_selected < confidence_limit:
            low_reasons.append("top_similarity_below_threshold")
        if z_top is not None and z_top < float(adaptive_z_min):
            low_reasons.append("adaptive_z_below_min")
        if answerability_low:
            low_reasons.append("answerability_below_floor")
    low_confidence = bool(chosen) and bool(low_reasons)
    abstain_recommended = (not chosen) or low_confidence
    if not chosen:
        confidence_level = "none"
    elif low_confidence:
        confidence_level = "low"
    elif top_selected < 0.65:
        confidence_level = "medium"
    else:
        confidence_level = "high"
    _step("select_gate", t_sel, f"candidates={selected_before_gate} kept={len(chosen)} "
                                f"floor={round(gate_floor, 4)} mode={gmode if gated else 'ungated'}")

    # ── 5. Optional cross-encoder rerank of the kept chunks (graceful degrade) ──
    rerank_info = None
    if rerank:
        t_rr = time.perf_counter()
        rerank_info = {"model": "backend:/api/v1/search/rerank", "applied": False,
                       "dropped": 0, "error": None, "ms": 0.0}
        if chosen:
            try:
                rr = await client.rerank(query, [str(c.get("content") or "")[:2000] for c in chosen])
                scores = rr.get("scores") if isinstance(rr, dict) else None
                if (isinstance(rr, dict) and rr.get("success")
                        and isinstance(scores, list) and len(scores) == len(chosen)):
                    rr_scores = [float(s) for s in scores]
                    rerank_info["model"] = f"backend:{rr.get('model') or 'cross-encoder'}"
                    for c, s in zip(chosen, rr_scores):
                        c["rerank_score"] = s
                    order = sorted(range(len(chosen)),
                                   key=lambda i: (-rr_scores[i], -chosen[i]["fused_score"], i))
                    keep = [i for i in order if rr_scores[i] >= float(rerank_min_score)]
                    if not keep:
                        keep = [order[0]]
                    rerank_info.update(applied=True, dropped=len(chosen) - len(keep))
                    chosen = [chosen[i] for i in keep]
                else:
                    rerank_info["error"] = str(
                        (rr or {}).get("error") if isinstance(rr, dict) else "rerank_failed"
                    )[:160]
            except Exception as exc:  # noqa: BLE001 — rerank is optional
                rerank_info["error"] = f"{type(exc).__name__}: {exc}"[:160]
        rerank_info["ms"] = round((time.perf_counter() - t_rr) * 1000.0, 1)
        timing["rerank_ms"] = rerank_info["ms"]
        _step("rerank", t_rr, f"applied={rerank_info['applied']} dropped={rerank_info['dropped']}")

    selected_group_counts: dict = {}
    for e in chosen:
        g = e.get("source_group")
        selected_group_counts[g] = selected_group_counts.get(g, 0) + 1
    primary_group = chosen[0].get("source_group") if chosen else None

    def _group_label(g) -> dict:
        return {"kb_id": g[0] if g else "", "source": g[1] if g else ""}

    secondary_sources = [
        {**_group_label(g), "chunks": n}
        for g, n in sorted(selected_group_counts.items(),
                           key=lambda kv: (-kv[1], str(kv[0])))
        if g != primary_group
    ]
    results = []
    for e in chosen:
        content = str(e.get("content") or "")
        if len(content) > max_chunk_chars:
            content = content[:int(max_chunk_chars)]
        label = _kb_label(e["kb_id"])
        item = {"content": content, "doc_path": e["doc_path"],
                "doc_name": e.get("doc_name") or "",
                "chunk_index": e["chunk_index"], "kb_id": e["kb_id"],
                "kb_name": label["kb_name"], "kb_path": label["kb_path"],
                "score": round(float(e["similarity"]), 4),
                "fused_score": round(float(e["fused_score"]), 4),
                "rrf": round(float(e["rrf"]), 6), "sources": e["sources"],
                "route_prior": round(float(e.get("route_prior") or 0.0), 3),
                "lexical_overlap": e.get("lexical_overlap"),
                "answerability": e.get("answerability"),
                "answer_type_match": e.get("answer_type_match")}
        if e.get("stage1_score") is not None:
            item["stage1_score"] = e["stage1_score"]
        if e.get("rerank_score") is not None:
            item["rerank_score"] = round(float(e["rerank_score"]), 4)
        results.append(item)
    fusion_label = ("ghr-v2.4-governed-content-gate" if gated
                    else "ghr-v2.4-governed-ungated")
    if gated and gmode == "adaptive":
        fusion_label += "-adaptive"
    if discovery is not None:
        fusion_label += f"-discovery-{discovery_mode}"
    if rerank_info and rerank_info.get("applied"):
        fusion_label += "-rerank"
    citation_contract = (
        "Answer ONLY from the returned chunks; cite doc_path (+ chunk_index, doc_name) "
        "and quote the text verbatim; if no chunk answers the question, say the "
        "knowledge base does not contain the answer.")
    if abstain_recommended:
        citation_contract += (
            " Retrieval confidence is low or empty: state that the active scope does "
            "not provide sufficient evidence; do not answer from weak or out-of-scope chunks.")
    if scope_unresolved:
        errors.append({"lane": "scope",
                       "error": f"scope not found; no evidence returned: {kb_scope}"[:160]})
    timing["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 1)
    scope_block = {"requested": kb_scope or None,
                   "resolved_id": scope_id or None,
                   "resolved_name": (scope_row or {}).get("name") if scope_row else None,
                   "descendant_ids": sorted(scope_ids) if scope_ids else None,
                   "descendant_count": len(scope_ids),
                   "policy": effective_scope_policy,
                   "escalation_allowed": bool(escalation_allowed),
                   "strict": not escalation_allowed,
                   "unresolved": bool(scope_unresolved),
                   "acl": acl_info,
                   "discovery": discovery}
    gate_block = {"relative_cutoff": gate_ratio,
                  "min_score": gate_min,
                  "absolute_floor": round(abs_floor, 4),
                  "floor": round(gate_floor, 4),
                  "candidates": selected_before_gate,
                  "kept": len(results),
                  "dropped": gate_dropped,
                  "top_similarity": round(top_selected, 4),
                  "low_confidence": bool(low_confidence),
                  "low_confidence_reasons": low_reasons,
                  "answerability_top": round(top_answerability, 4),
                  "answerability_floor": _GHR_ANSWERABILITY_FLOOR,
                  "abstain_recommended": bool(abstain_recommended),
                  "mode": gmode if gated else "ungated",
                  "pool": pool,
                  "adaptive": adaptive_info,
                  "dropped_items": dropped_items}
    confidence_block = {"level": confidence_level,
                        "top_similarity": round(top_selected, 4),
                        "threshold": round(confidence_limit, 4),
                        "answerability_top": round(top_answerability, 4),
                        "low_confidence_reasons": low_reasons}
    trace = {"version": "ghr-v2.4", "fusion": fusion_label, "query": query,
             "scope": scope_block,
             "searched": {"platform_wide": not scope_ids,
                          "kb_ids": sorted(scope_ids),
                          "kb_names": [str((kb_by_id.get(k) or {}).get("name") or "")
                                       for k in sorted(scope_ids)]},
             "steps": steps, "timing": timing, "lanes": lanes_n,
             "content_gate": gate_block, "confidence": confidence_block,
             "count": len(results), "abstain_recommended": bool(abstain_recommended),
             "errors": errors}
    return _j({
        "success": True,
        "policy": "ghr-v2",
        "fusion": fusion_label,
        "query": query,
        "scope": scope_block,
        "route": {
            "candidate_docs": [{"kb_id": r["kb_id"], "doc_path": r["doc_path"],
                                "name": r["name"], "score": r["overlap"],
                                "lexical_overlap": r["lexical_overlap"],
                                "metadata_score": r["metadata_score"],
                                "matched_terms": r["matched_terms"],
                                "doc_paths": r["doc_paths"]}
                               for r in route_sorted[:route_top]],
            "selected_docs": route_paths,
            "confidence": route_confidence,
            "metadata_hits": len(meta_hits),
            "metadata_error": meta_error,
            "prior_groups": len(route_prior),
            "note": ("catalogue route is a weak metadata prior on content-retrieved "
                     "source-document groups; it is never a retrieval restriction"),
        },
        "retrieval": {"lanes": lanes_n, "scope_fallback": scope_fallback,
                      "fallback_steps": fallback_steps,
                      "scope_policy": effective_scope_policy,
                      "escalation_enabled": bool(escalation_allowed),
                      "secondary_doc_chunk_cap": secondary_cap,
                      "degraded": bool(errors), "errors": errors,
                      "best_score": round(best, 4),
                      "two_stage_fallback_dropped": two_stage_fallback_dropped,
                      "fusion": "content-first (cosine + small route/lexical prior)",
                      "timing": timing,
                      "content_gate": gate_block,
                      "answerability": {
                          "weight": ans_w, "question_type": question_type,
                          "mean_selected": round(
                              sum(float(r.get("answerability") or 0.0) for r in results)
                              / len(results), 4) if results else 0.0},
                      "rerank": rerank_info,
                      "diversity": {"primary_source": _group_label(primary_group),
                                    "secondary_sources": secondary_sources,
                                    "secondary_chunk_cap": secondary_cap,
                                    "returned_groups": len(selected_group_counts),
                                    "note": ("best secondary source-doc reserve (85% cutoff, "
                                             "2 chunks) + hard per-secondary-doc chunk cap")}},
        "confidence": confidence_block,
        "abstain_recommended": bool(abstain_recommended),
        "results": results,
        "count": len(results),
        "citation_contract": citation_contract,
        "trace": trace,
    })


async def _kb_hier_search_tool(query: str, kb_scope: str = "", top_k: int = 12,
                               candidate_cap: int = 12, stage1_top_k: int = 20,
                               stage2_top_k: int = 5, score_threshold: float = 0.35,
                               enable_graph_expansion: bool = True,
                               route_top_docs: int = 5,
                               escalate_below: float = 0.45,
                               enable_escalation: bool = False,
                               max_chunk_chars: int = 2000,
                               result_relative_cutoff: float = 0.60,
                               result_min_score: float = 0.48,
                               scope_policy: str = "strict",
                               secondary_doc_chunk_cap: int = 2,
                               confidence_threshold: float = 0.50,
                               scope_discovery: str = "meta",
                               discovery_top_k: int = 8,
                               gate_mode: str = "fixed",
                               adaptive_k: float = 3.0,
                               adaptive_z_min: float = 3.0,
                               answerability_weight: float = 0.0,
                               rerank: bool = False,
                               rerank_min_score: float = 0.0) -> str:
    # MCP entry point: the caller is the service account behind the MCP token
    # (never a tool argument, so a caller cannot forge an identity).
    return await _ghr_search_impl(
        query=query, kb_scope=kb_scope, top_k=top_k, candidate_cap=candidate_cap,
        stage1_top_k=stage1_top_k, stage2_top_k=stage2_top_k,
        score_threshold=score_threshold,
        enable_graph_expansion=enable_graph_expansion, route_top_docs=route_top_docs,
        escalate_below=escalate_below, enable_escalation=enable_escalation,
        max_chunk_chars=max_chunk_chars,
        result_relative_cutoff=result_relative_cutoff, result_min_score=result_min_score,
        scope_policy=scope_policy, secondary_doc_chunk_cap=secondary_doc_chunk_cap,
        confidence_threshold=confidence_threshold, scope_discovery=scope_discovery,
        discovery_top_k=discovery_top_k, gate_mode=gate_mode, adaptive_k=adaptive_k,
        adaptive_z_min=adaptive_z_min, answerability_weight=answerability_weight,
        rerank=rerank, rerank_min_score=rerank_min_score,
        principal=await _mcp_principal())


_kb_hier_search_tool.__doc__ = _ghr_search_impl.__doc__
kb_hier_search = mcp.tool(name="kb_hier_search")(_kb_hier_search_tool)


def _acl_admin(principal: dict) -> bool:
    return principal.get("role") in ("admin", "service")


@mcp.tool()
async def kb_acl_list() -> str:
    """List the tenant/ACL registry used by kb_hier_search.

    Returns `acl` ({enabled, tenants: {key: {label, roots}}, bindings: {principal:
    tenants}}) plus `resolved` tenant roots (KB id / name / covered KB count).
    With the registry enabled, kb_hier_search refuses a scope outside the
    caller's tenants (403 scope_forbidden) and confines unscoped queries to the
    allowed tenants; with it disabled or absent retrieval is platform-wide.
    Use kb_acl_update to change it."""
    reg = _acl_read() or {"enabled": False, "tenants": {}, "bindings": {}}
    snap = await _acl_snapshot(reg)
    snap["service_principal"] = await _mcp_principal()
    return _j(snap)


@mcp.tool()
async def kb_acl_update(enabled: bool | None = None, tenants: dict | None = None,
                        bindings: dict | None = None) -> str:
    """Create or replace the tenant/ACL registry (admin operation).

    Only the provided sections change; omitted sections keep their current value.
    - tenants: {key: {"label": str, "roots": [kb_id | path | name, ...]}}
    - bindings: {"id:<user-id>" | "username:<name>" | "role:<role>" | "default":
      [tenant key, ...] or ["*"]}; a principal gets the union of its matching
      entries; with no match and no "default" entry access is DENIED (fail closed).
    - enabled: false = retrieval is platform-wide again (registry is kept).
    Requires the MCP service identity or an admin; callers cannot pass an identity."""
    if enabled is None and tenants is None and bindings is None:
        return _j({"success": False, "status": 400,
                   "error": "provide at least one of: enabled, tenants, bindings"})
    if not _acl_admin(await _mcp_principal()):
        return _j({"success": False, "status": 403, "error": "acl_admin_required",
                   "detail": "tenant ACL management requires an admin or the MCP service identity"})
    return _j(await _acl_update(enabled, tenants, bindings))


@mcp.custom_route("/internal/ghr", methods=["POST"])
async def internal_ghr(request: Request) -> JSONResponse:
    """Internal HTTP surface for the Web knowledge-search page.

    The public MCP surface exposes only kb_hier_search for retrieval. The Web
    app calls this loopback-only route (127.0.0.1:8000) so the UI executes the
    exact same GHR v2 implementation as MCP callers instead of duplicating the
    algorithm or exposing retired vector/two-stage/hybrid choices.
    """
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"success": False, "error": f"invalid JSON: {exc}"[:200]},
                            status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "error": "JSON object expected"},
                            status_code=400)
    query = str(body.get("query") or "").strip()
    if not query:
        return JSONResponse({"success": False, "error": "query must not be empty"},
                            status_code=400)
    allowed = {
        "kb_scope", "top_k", "candidate_cap", "stage1_top_k", "stage2_top_k",
        "score_threshold", "enable_graph_expansion", "route_top_docs",
        "escalate_below", "enable_escalation", "max_chunk_chars",
        "result_relative_cutoff", "result_min_score", "scope_policy",
        "secondary_doc_chunk_cap", "confidence_threshold",
        "scope_discovery", "discovery_top_k", "gate_mode", "adaptive_k",
        "adaptive_z_min", "answerability_weight", "rerank", "rerank_min_score",
    }
    kwargs = {"query": query}
    for key in allowed:
        if key in body and body[key] is not None:
            kwargs[key] = body[key]
    # The caller's identity travels in x-kb-auth / x-kb-token (the Web layer
    # forwards the user's Authorization header) and is verified against the
    # backend auth service — never trusted as a plain argument.
    token = (request.headers.get("x-kb-auth") or request.headers.get("x-kb-token") or "").strip()
    try:
        principal = await _resolve_principal(token)
        payload = json.loads(await _ghr_search_impl(principal=principal, **kwargs))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"success": False, "error": f"{type(exc).__name__}: {exc}"[:300]},
                            status_code=500)
    # Validation errors keep the legacy HTTP 200 + success=false contract; only
    # an access decision is surfaced as a real HTTP status.
    status = 403 if isinstance(payload, dict) and payload.get("status") == 403 else 200
    return JSONResponse(payload, status_code=status)


@mcp.custom_route("/internal/ghr/health", methods=["GET"])
async def internal_ghr_health(request: Request) -> JSONResponse:
    """Lightweight GHR liveness probe for the stack watchdog / health checks.

    Returns a plain 200 JSON payload when the kb-mcp process is alive and the
    HTTP surface accepts connections. This is a liveness check only — it does
    not run a retrieval — so it must not 404 or return an HTML page.
    """
    return JSONResponse({"success": True, "component": "ghr", "alive": True})


def _request_principal(request: Request) -> str:
    return (request.headers.get("x-kb-auth") or request.headers.get("x-kb-token") or "").strip()


@mcp.custom_route("/internal/acl", methods=["GET"])
async def internal_acl_get(request: Request) -> JSONResponse:
    """Tenant registry for the Web admin panel (loopback-only, admin/service identity)."""
    principal = await _resolve_principal(_request_principal(request))
    if not _acl_admin(principal):
        return JSONResponse({"success": False, "status": 403, "error": "acl_admin_required",
                             "detail": "tenant ACL management requires an admin identity"},
                            status_code=403)
    reg = _acl_read() or {"enabled": False, "tenants": {}, "bindings": {}}
    snap = await _acl_snapshot(reg)
    snap["principal"] = principal
    return JSONResponse(snap)


@mcp.custom_route("/internal/acl", methods=["PUT"])
async def internal_acl_put(request: Request) -> JSONResponse:
    """Replace the provided tenant-registry sections (loopback-only, admin/service)."""
    principal = await _resolve_principal(_request_principal(request))
    if not _acl_admin(principal):
        return JSONResponse({"success": False, "status": 403, "error": "acl_admin_required",
                             "detail": "tenant ACL management requires an admin identity"},
                            status_code=403)
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"success": False, "error": f"invalid JSON: {exc}"[:200]},
                            status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "error": "JSON object expected"},
                            status_code=400)
    result = await _acl_update(enabled=body.get("enabled"), tenants=body.get("tenants"),
                               bindings=body.get("bindings"))
    status = 400 if isinstance(result, dict) and result.get("status") == 400 else 200
    return JSONResponse(result, status_code=status)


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


# ---------- entry ----------
def main():
    _startup_health_check_and_launch()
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


# GHR-only public retrieval surface (2026-12-16): GHR v2 (`kb_hier_search`) is the
# single exposed retrieval policy. The vector/two-stage/catalogue lanes and the
# metadata scan remain internal implementation details of GHR (KbClient /
# backend services); they are not registered MCP tools, UI modes, or skill
# affordances. Remove the legacy registrations from FastMCP's tool manager.
for _retired_tool in ("kb_search", "kb_search_vector", "kb_search_two_stage",
                      "kb_hybrid_search"):
    try:
        mcp.remove_tool(_retired_tool)
    except Exception:  # noqa: BLE001 — already absent / manager API drift
        pass


if __name__ == "__main__":
    main()
