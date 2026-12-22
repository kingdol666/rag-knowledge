# -*- coding: utf-8 -*-
"""KbClient - async HTTP client for the RAG Knowledge Platform API.

Every method maps 1:1 to a web API endpoint. Returns plain dicts.
This module has ZERO MCP dependencies - it is a pure HTTP client
that can be reused by the MCP server, test scripts, or any tool.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, List

import httpx

DEFAULT_WEB_URL = ""  # set by caller via config.WEB_URL
DEFAULT_BACKEND_URL = ""  # set by caller via config.BACKEND_URL
HTTP_TIMEOUT = int(os.environ.get("MCP_HTTP_TIMEOUT", "30"))  # seconds — general API calls
# Parse/upload calls can take minutes (MinerU OCR on large PDFs). 900s ceiling;
# the earlier 5000 (seconds ≈ 83min) was a units slip that let a hung parse
# pin a background task for over an hour. The 300s value was too short for
# multi-page OCR PDFs: parse_doc consumed a ReadTimeout while MinerU was still
# running (measured 2026-12-14: 3 of 3 arXiv PDFs hit the client timeout at
# 300s, MinerU finished them later; the parse result was lost). 900s matches
# the benchmark ingestion scripts' own wait ceiling. Override via MCP_PARSE_TIMEOUT.
PARSE_TIMEOUT = int(os.environ.get("MCP_PARSE_TIMEOUT", "900"))  # seconds
INDEX_TIMEOUT = int(os.environ.get("MCP_INDEX_TIMEOUT", "600"))  # seconds — large-doc CPU embedding
MEDITATION_TIMEOUT = int(os.environ.get("MCP_MEDITATION_TIMEOUT", "1800"))  # seconds — meditation/learn_incremental (omp/claude) may run 10+ min on multi-doc soul runs
SOUL_TIMEOUT = int(os.environ.get("MCP_SOUL_TIMEOUT", "720"))  # seconds — soul_ask sync synthesis; must cover backend SYNTHESIS_TIMEOUT_SECONDS=600 (P0-1, was 240 and cut off before the LLM finished)


class KbClient:
    """Thin async wrapper around the knowledge-base REST API.

    Holds a persistent httpx.AsyncClient for connection pooling.
    Call aclose() when done, or use as an async context manager.
    """

    # ---- parameter validation helpers ----

    @staticmethod
    def _require_kb_id(kb_id: str) -> dict | None:
        """Return error dict if kb_id is empty/blank; None otherwise.

        Prevents double-slash URLs (/api/.../{empty}//...) that cause HTTP 404.
        Call at the top of any method that places kb_id in the URL path.
        """
        if not kb_id or not kb_id.strip():
            return {"success": False, "error": "kb_id is required (cannot be empty)", "status": 400}
        return None

    @staticmethod
    def _require_exp_id(exp_id: str) -> dict | None:
        """Return error dict if exp_id is empty/blank; None otherwise."""
        if not exp_id or not exp_id.strip():
            return {"success": False, "error": "exp_id is required (cannot be empty)", "status": 400}
        return None

    def __init__(self, web_url=DEFAULT_WEB_URL, backend_url=DEFAULT_BACKEND_URL, timeout=HTTP_TIMEOUT):
        self.web_url = web_url.rstrip("/")
        self.backend_url = backend_url.rstrip("/")
        self.timeout = timeout
        self._client = None

    # ---- lifecycle ----

    async def _ensure_client(self):
        if self._client is None or self._client.is_closed:
            # Read the auth token LIVE at (re)creation time instead of freezing
            # the module global at import. When the token lives only in
            # .env (the documented setup), the import-time capture ran BEFORE
            # config._load_dotenv() populated os.environ, so the header was
            # never attached and every request 401'd once backend auth enabled.
            # Also rebuild when the token changes so a runtime .env reload is
            # picked up on the next request (cheap — clients are pooled).
            # 2026-09-09: MCP_AUTH_TOKEN (dedicated service token, auto-written
            # to .env by backend startup) takes precedence over the legacy
            # shared KB_AUTH_TOKEN.
            token = (os.environ.get("MCP_AUTH_TOKEN")
                     or os.environ.get("KB_AUTH_TOKEN") or "").strip()
            headers = {}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            self._client = httpx.AsyncClient(
                timeout=self.timeout, trust_env=False, headers=headers
            )
        return self._client

    async def aclose(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    # ---- low-level HTTP ----

    async def _request(self, method, endpoint, base=None, **kwargs):
        """Send an HTTP request and return parsed JSON (or error dict).

        Transparently retries HTTP 429 (Too Many Requests) up to 3 attempts,
        respecting the Retry-After header (capped at 30 s)."""
        import asyncio
        import logging
        _logger = logging.getLogger("kb_client")
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            client = await self._ensure_client()
            url = f"{base or self.web_url}{endpoint}"
            try:
                resp = await client.request(method, url, **kwargs)
                if resp.status_code == 429:
                    retry_after = 5  # default
                    try:
                        ra_header = resp.headers.get("Retry-After", "")
                        if ra_header:
                            retry_after = min(int(ra_header), 30)
                    except (ValueError, TypeError):
                        pass
                    try:
                        body = resp.json()
                        ra_body = body.get("retry_after_sec") or body.get("retry_after")
                        if ra_body is not None:
                            retry_after = min(int(ra_body), 30)
                    except Exception:
                        pass
                    if attempt < max_attempts:
                        _logger.warning(
                            "HTTP 429 from %s %s (attempt %d/%d), retrying in %ds",
                            method, url, attempt, max_attempts, retry_after)
                        await asyncio.sleep(retry_after)
                        continue
                if resp.status_code >= 400:
                    # FastAPI 的 503 detail 是结构化 JSON（vector_unavailable /
                    # index_timeout …）。原样返回 text 会把结构化原因埋进字符串，
                    # 调用方无法区分「失败」与「空结果」。
                    payload: dict = {"success": False, "error": resp.text[:500],
                                     "status": resp.status_code}
                    try:
                        detail = resp.json()
                    except Exception:
                        detail = None
                    if isinstance(detail, dict):
                        inner = detail.get("detail")
                        if isinstance(inner, dict):
                            payload.update({k: v for k, v in inner.items()
                                            if k not in payload})
                            payload["error"] = inner.get("error") or payload["error"]
                        elif isinstance(inner, str):
                            payload["error"] = inner[:500]
                        if isinstance(detail.get("retrieval"), dict):
                            payload["retrieval"] = detail["retrieval"]
                    return payload
                ct = resp.headers.get("content-type", "")
                if "json" in ct:
                    return resp.json()
                return {"success": True, "content_type": ct, "content_length": len(resp.content)}
            except httpx.TimeoutException as e:
                # Preserve timeout identity across the client boundary. MCP
                # callers need to distinguish an HTTP deadline from an empty
                # result or an ordinary request failure; do not expose the URL
                # or arbitrary exception text in this response.
                return {
                    "success": False,
                    "error": "HTTP request timed out",
                    "status": 504,
                    "error_kind": "timeout",
                    "timeout_type": type(e).__name__,
                }
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {e}"}
        return {"success": False, "error": "429 rate limit exceeded after retries", "status": 429}

    async def _get(self, endpoint, **params):
        return await self._request("GET", endpoint, params=params)

    async def _post_json(self, endpoint, body):
        return await self._request("POST", endpoint, json=body)

    async def _put_json(self, endpoint, body):
        return await self._request("PUT", endpoint, json=body)

    async def _patch_json(self, endpoint, body):
        return await self._request("PATCH", endpoint, json=body)

    async def _delete_json(self, endpoint, body):
        return await self._request("DELETE", endpoint, json=body)

    async def _post_file(self, endpoint, file_path, data=None, timeout=None):
        """Upload a file via multipart form-data."""
        fp = Path(file_path)
        if not fp.exists():
            return {"success": False, "error": f"file not found: {file_path}"}
        client = await self._ensure_client()
        try:
            with open(fp, "rb") as f:
                resp = await client.post(
                    f"{self.web_url}{endpoint}",
                    files={"file": (fp.name, f)},
                    data=data or {},
                    timeout=timeout or PARSE_TIMEOUT,
                )
            if resp.status_code >= 400:
                return {"success": False, "error": resp.text[:500], "status": resp.status_code}
            return resp.json()
        except Exception as e:
            return {"success": False, "error": f"{type(e).__name__}: {e}"}

    # ================================================================
    # HEALTH
    # ================================================================

    async def health_check(self):
        """Check health of backend, MinerU, and web services.
        Uses the shared client for connection pooling and auth consistency."""
        client = await self._ensure_client()
        status = {"backend": False, "mineru": False, "web": False, "errors": []}
        for name, url in [
            ("backend", f"{self.backend_url}/api/v1/health"),
            ("web", f"{self.web_url}/api/kb/catalog"),
        ]:
            try:
                r = await client.get(url)
                status[name] = r.status_code == 200
            except Exception as e:
                status["errors"].append(f"{name}: {e}")
        # MinerU status — call the backend's /api/v1/mineru/status endpoint
        try:
            r = await client.get(f"{self.backend_url}/api/v1/mineru/status")
            if r.status_code == 200:
                data = r.json()
                status["mineru"] = bool(data.get("running", False))
            else:
                status["errors"].append(f"mineru: HTTP {r.status_code}")
        except Exception as e:
            status["errors"].append(f"mineru: {e}")
        status["all_ok"] = status["backend"] and status["web"]
        return status

    # ================================================================
    # KNOWLEDGE BASE MANAGEMENT (CRUD)
    # ================================================================

    async def kb_list(self):
        """List all knowledge bases."""
        return await self._get("/api/kb/catalog")

    async def kb_create(self, name, description="", parent_id=""):
        """Create a new knowledge base."""
        body = {"name": name, "description": description}
        if parent_id:
            body["parentId"] = parent_id
        return await self._post_json("/api/kb/create", body)

    async def kb_update(self, kb_id, name="", description=""):
        """Update a knowledge base's name and/or description."""
        body = {"kbId": kb_id}
        if name:
            body["name"] = name
        if description:
            body["description"] = description
        return await self._put_json("/api/kb/update", body)

    async def kb_delete(self, kb_id):
        """Delete an entire knowledge base and all its contents."""
        return await self._delete_json("/api/kb/delete", {"kbId": kb_id})

    async def kb_search(self, query, top_k=10, kb_id=""):
        """Search knowledge bases by keyword. kb_id restricts to that KB + descendants."""
        params = {"query": query, "top_k": top_k}
        if kb_id:
            params["kb_id"] = kb_id
        return await self._get("/api/kb/search", **params)

    async def kb_get_documents(self, kb_id):
        """List all documents inside a knowledge base."""
        return await self._get("/api/kb/documents", kb_id=kb_id)

    # ================================================================
    # DOCUMENT MANAGEMENT (CRUD)
    # ================================================================

    async def kb_doc_read(self, kb_id="", doc_path="", path="", max_chars=20000, offset=0, limit=200, doc_id=""):
        """Read the content of a document (paginated).

        Accepts doc_id, kb_id+doc_path, or path alone. When doc_id is provided,
        it is resolved to a path via the web API. When kb_id and doc_path
        are provided, doc_path is resolved relative to the KB.

        Path normalization: backslashes (Windows) are auto-converted to
        forward slashes so callers don't need to worry about platform differences."""
        # Normalize path separators: backslash → forward slash
        path = path.replace("\\", "/") if path else path
        doc_path = doc_path.replace("\\", "/") if doc_path else doc_path
        # A standalone doc_path containing a path separator is a full relative
        # path (e.g. "KB/sub/doc.md") — treat it as `path` so it resolves without
        # requiring a matching kb_id. Bare filenames still need kb_id+doc_path.
        if not path and doc_path and ("/" in doc_path or kb_id == "") and not any([doc_id, kb_id]):
            path = doc_path
            doc_path = ""
        if not any([doc_id, path, kb_id, doc_path]):
            return {"success": False, "error": "At least one of doc_id, path, or kb_id+doc_path is required", "status": 400}
        params = {"max_chars": max_chars, "offset": offset, "limit": limit}
        if doc_id:
            params["doc_id"] = doc_id
        elif path:
            params["path"] = path
        else:
            params["kb_id"] = kb_id
            params["doc_path"] = doc_path
        return await self._get("/api/kb/document", **params)


    async def kb_doc_create(self, kb_id, name, content, description=""):
        """Create a new Markdown document. Auto-dedup on name collision.
        Tags are applied via kb_doc_update_tags by the MCP layer when provided."""
        body = {"kbId": kb_id, "name": name, "content": content, "description": description}
        return await self._post_json("/api/kb/documents/create", body)

    async def kb_doc_update_meta(self, kb_id, doc_path, name="", description=""):
        """Update a document's metadata (name, description)."""
        body = {"kbId": kb_id, "docPath": doc_path}
        if name:
            body["name"] = name
        if description:
            body["description"] = description
        return await self._patch_json("/api/kb/documents/update", body)

    async def kb_doc_update_content(self, kb_id, doc_path, content):
        """Overwrite a document's content."""
        body = {"kbId": kb_id, "docPath": doc_path, "content": content}
        return await self._put_json("/api/kb/documents/content", body)

    async def kb_doc_delete(self, kb_id, doc_path):
        """Delete a single document."""
        return await self._delete_json("/api/kb/documents/delete", {"kbId": kb_id, "docPath": doc_path})

    async def kb_doc_batch_delete(self, kb_id, doc_paths):
        """Delete multiple documents at once."""
        return await self._post_json("/api/kb/documents/batch-delete", {"kbId": kb_id, "docPaths": doc_paths})

    async def kb_doc_move(self, doc_path, target_kb_id):
        """Move a document to a different knowledge base."""
        return await self._post_json("/api/kb/documents/move", {"docPath": doc_path, "targetKbId": target_kb_id})

    # ================================================================
    # FILE SYSTEM OPERATIONS
    # ================================================================

    async def fs_get_tree(self):
        """Get the full file system tree."""
        return await self._get("/api/filesystem")

    async def fs_get_children(self, parent_id=""):
        """Get immediate children of a folder."""
        return await self._get("/api/filesystem", action="children", parentId=parent_id)

    async def fs_get_node(self, node_id):
        """Get a single node by its id."""
        return await self._get("/api/filesystem", action="node", id=node_id)

    async def fs_get_count(self):
        """Get total folder, file, and combined counts."""
        return await self._get("/api/filesystem", action="count")

    async def fs_create_folder(self, name, parent_id="", description="", is_knowledge_base=False):
        """Create a new folder (optionally as a knowledge base)."""
        body = {"type": "folder", "name": name, "description": description, "isKnowledgeBase": is_knowledge_base}
        if parent_id:
            body["parentId"] = parent_id
        return await self._post_json("/api/filesystem/nodes", body)

    async def fs_create_file(self, name, parent_id="", description=""):
        """Create a new file node (metadata only)."""
        body = {"type": "file", "name": name, "description": description}
        if parent_id:
            body["parentId"] = parent_id
        return await self._post_json("/api/filesystem/nodes", body)

    async def fs_update_node(self, node_id, name="", description=""):
        """Update a node's name and/or description."""
        body = {}
        if name:
            body["name"] = name
        if description:
            body["description"] = description
        return await self._patch_json(f"/api/filesystem/nodes/{node_id}", body)

    async def fs_delete_node(self, node_id):
        """Delete a node (recursively for folders)."""
        return await self._request("DELETE", f"/api/filesystem/nodes/{node_id}")

    async def fs_upload_file(self, file_path, parent_id="", description=""):
        """Upload a local file into the file system tree."""
        data = {"description": description}
        if parent_id:
            data["parentId"] = parent_id
        return await self._post_file("/api/filesystem/upload", file_path, data)

    async def save_parsed_files(self, parent_id, results):
        """Save parsed markdown files (with images) into the file system tree.

        Calls the Nuxt /api/parse/save-parsed-files endpoint which:
        - Writes the FULL markdown content to disk (not truncated)
        - Copies all parsed images to the KB's images/ folder
        - Writes .tree-fs.json + .knowledge-base.yml with file UUID + image metadata
        - Does NOT index (call kb_index_document separately)

        Args:
            parent_id: Target KB/folder UUID
            results: List of parse result dicts, each with:
                - markdown: full parsed markdown content (string)
                - markdown_path: path to .md file on disk (fallback if markdown is empty)
                - images_dir: path to parsed images directory
                - source_filename: original filename (e.g. "paper.pdf")
                - filename: alternative filename
                - description: document description (optional)
                - success: must be True
                - parse_method: parse method used (optional)
                - recoveryReceipt: opaque Web bearer receipt for retrying the
                  identical failed item (optional; never log it)

        Returns:
            {success, savedCount, failedCount, files, items}. A failed item
            may contain partial files and an opaque recoveryReceipt; a deduped
            file without a receipt is not proof of a complete save. Receipts
            expire after one hour, are process-local, and are consumed on success.
        """
        body = {
            "parentId": parent_id,
            "results": results,
        }
        return await self._post_json("/api/parse/save-parsed-files", body)

    # ================================================================
    # PREVIEW
    # ================================================================

    async def preview_file(self, node_id="", path=""):
        """Preview or download a file by node id or relative path."""
        if node_id:
            return await self._get("/api/preview/file", id=node_id)
        if path:
            return await self._get("/api/preview/file", path=path)
        return {"success": False, "error": "Either node_id or path is required"}

    # ================================================================
    # DOCUMENT PARSING  (PDF / Word / Image — all via MinerU)
    # ================================================================

    async def parse_doc(self, file_path, use_ocr=True):
        """Parse a document (PDF/Image/Word/Excel) and return the markdown result.

        **Atomic**: ONLY parses. Does NOT save to KB, does NOT index.
        Supported: .pdf .png .jpg .jpeg .docx .xlsx."""
        data = {"use_ocr": str(use_ocr).lower()}
        return await self._post_file("/api/parse/file-vt", file_path, data, timeout=PARSE_TIMEOUT)

    async def parse_doc_batch(self, file_paths, use_ocr=True):
        """Batch: parse multiple documents (PDF/Image/Word/Excel).

        **Atomic**: ONLY parses. Does NOT save to KB, does NOT index.
        Files are parsed sequentially. Returns an aggregate
        {total, successful, results} so callers can see which files failed.
        Supported: .pdf .png .jpg .jpeg .docx .xlsx."""

        results = []
        for i, fp in enumerate(file_paths):
            p = Path(fp)
            if not p.exists():
                results.append({"success": False, "file": fp, "error": "file not found"})
                continue
            try:
                payload = {"use_ocr": str(use_ocr).lower()}
                r = await self._post_file(
                    "/api/parse/file-vt", fp,
                    payload,
                    timeout=PARSE_TIMEOUT,
                )
                if isinstance(r, dict):
                    r = {**r, "file": fp}
                results.append(r)
            except Exception as e:
                results.append({"success": False, "file": fp, "error": f"{type(e).__name__}: {e}"})
        successful = sum(1 for r in results if isinstance(r, dict) and r.get("success"))
        return {"total": len(results), "successful": successful, "results": results}

    # ================================================================
    # TAGS MANAGEMENT
    # ================================================================

    async def kb_tags_list(self, live=False, include_garbage=False):
        """List all registered tags.
        live=True rebuilds from documents first (purges orphans + garbage).
        include_garbage=True returns raw registry including test-residue tags."""
        params = {}
        if live:
            params["live"] = "true"
        if include_garbage:
            params["include_garbage"] = "true"
        return await self._get("/api/kb/tags", **params)

    async def kb_tag_create(self, tag):
        """Register a new tag (dedup)."""
        return await self._post_json("/api/kb/tags", {"tag": tag})

    async def kb_tag_remove(self, tag):
        """Remove a single tag from the registry."""
        return await self._request("DELETE", "/api/kb/tags", params={"tag": tag})

    async def kb_tags_cleanup_orphans(self):
        """Remove ALL orphan (unreferenced) + garbage tags in one call."""
        return await self._request("DELETE", "/api/kb/tags", params={"cleanup_orphans": "true"})
    async def kb_tags_analysis(self):
        """One-pass orphan analysis (dry-run) — single HTTP call.
        Replaces the N-probe pattern of calling kb_doc_get_by_tag per tag."""
        return await self._get("/api/kb/tags/analysis")


    async def kb_doc_update_tags(self, kb_id, doc_path, tags):
        """Update a document's tags (string[])."""
        return await self._patch_json("/api/kb/documents/tags", {
            "kbId": kb_id, "docPath": doc_path, "tags": tags
        })

    async def kb_doc_get_by_tag(self, tag, kb_id=""):
        """Find documents by tag across all KBs (or one KB if kb_id given)."""
        params = {"tag": tag}
        if kb_id:
            params["kb_id"] = kb_id
        return await self._get("/api/kb/documents/by-tag", **params)

    # ================================================================
    # BACKEND STATUS
    # ================================================================

    async def backend_status(self):
        """Get backend service health and MinerU OCR engine status."""
        results = {}
        for name, endpoint in [
            ("backend_health", "/api/v1/health"),
            ("mineru_status", "/api/v1/mineru/status"),
        ]:
            try:
                results[name] = await self._request("GET", endpoint, base=self.backend_url, timeout=5)
            except Exception as e:
                results[name] = {"error": str(e)}
        return results

    # ================================================================
    # BACKEND POST/GET (allows MCP tools to call backend search/graph APIs)
    # ================================================================

    async def _post_backend_json(self, endpoint, body, timeout=None):
        """POST JSON to backend (base=self.backend_url). timeout=None uses client default; index calls pass INDEX_TIMEOUT."""
        kwargs = {"json": body}
        if timeout:
            kwargs["timeout"] = timeout
        return await self._request("POST", endpoint, base=self.backend_url, **kwargs)

    async def _put_backend_json(self, endpoint, body, timeout=None):
        """PUT JSON to backend (base=self.backend_url)."""
        return await self._request("PUT", endpoint, base=self.backend_url,
                                   json=body, timeout=timeout)

    async def _get_backend(self, endpoint, **params):
        """GET backend endpoint."""
        return await self._request("GET", endpoint, base=self.backend_url, params=params)

    # ================================================================
    # VECTOR & TWO-STAGE SEARCH
    # ================================================================

    async def vector_search(self, query, kb_id="", top_k=5, score_threshold=0.0,
                            balance_kbs=False, timeout=None, wait_budget_ms=None,
                            doc_paths=None):
        """Vector semantic search. score_threshold<=0 uses backend default.
        balance_kbs=True balances across KBs to prevent large-KB dominance.
        doc_paths optionally restricts the search to those document paths.
        timeout is an optional per-request HTTP timeout in seconds."""
        body = {"query": query, "top_k": top_k}
        if kb_id:
            body["kb_id"] = kb_id
        if score_threshold and score_threshold > 0:
            body["score_threshold"] = score_threshold
        if balance_kbs:
            body["balance_kbs"] = True
        if wait_budget_ms is not None:
            body["wait_budget_ms"] = wait_budget_ms
        if doc_paths:
            body["doc_paths"] = list(doc_paths)
        return await self._post_backend_json("/api/v1/search/vector", body, timeout=timeout)

    async def batch_vector_search(self, query_doc_paths, kb_id="", top_k=5, score_threshold=0.3):
        """Batch vector similarity query: find similar documents for multiple source documents."""
        body = {
            "query_doc_paths": query_doc_paths,
            "top_k": top_k,
            "score_threshold": score_threshold,
        }
        if kb_id:
            body["kb_id"] = kb_id
        return await self._post_backend_json("/api/v1/search/batch-vector", body)

    async def two_stage_search(self, query, kb_id="", stage1_top_k=20,
                                stage2_top_k=5, enable_graph_expansion=True,
                                score_threshold=0.0, balance_kbs=False,
                                graph_budget_ms=None, vector_budget_ms=None,
                                timeout=None, allow_scope_fallback=True):
        """Two-stage search with optional stage wait budgets and HTTP timeout.

        Stage budgets are milliseconds and do not cancel backend synchronous
        work. timeout applies only to this MCP client's HTTP request.
        """
        body = {
            "query": query,
            "stage1_top_k": stage1_top_k,
            "stage2_top_k": stage2_top_k,
            "enable_graph_expansion": enable_graph_expansion,
            "allow_scope_fallback": bool(allow_scope_fallback),
        }
        if kb_id:
            body["kb_id"] = kb_id
        if score_threshold and score_threshold > 0:
            body["score_threshold"] = score_threshold
        if balance_kbs:
            body["balance_kbs"] = True
        if graph_budget_ms is not None:
            body["graph_budget_ms"] = graph_budget_ms
        if vector_budget_ms is not None:
            body["vector_budget_ms"] = vector_budget_ms
        return await self._post_backend_json("/api/v1/search/two-stage", body, timeout=timeout)

    async def rerank(self, query, texts, top_n=None, timeout=None):
        """Cross-encoder reranking. `scores[i]` corresponds to `texts[i]`."""
        body = {"query": query, "candidates": [str(t) for t in (texts or [])]}
        if top_n:
            body["top_n"] = int(top_n)
        return await self._post_backend_json("/api/v1/search/rerank", body, timeout=timeout)

    async def embed_texts(self, texts, timeout=None):
        """Embed arbitrary texts with the index embedding model (L2-normalized)."""
        return await self._post_backend_json("/api/v1/search/embed",
                                             {"texts": [str(t) for t in (texts or [])]},
                                             timeout=timeout)

    async def auth_verify(self, token: str):
        """Resolve an access token to its user via the backend auth service.

        The token travels in the JSON body of the public verify endpoint; it is
        never logged and never placed in a URL.
        """
        if not token:
            return {"valid": False}
        return await self._post_backend_json("/api/v1/auth/verify", {"token": token})

    async def reindex(self, kb_id="", force=False):
        """Rebuild index."""
        body = {"force": force}
        if kb_id:
            body["kb_id"] = kb_id
        return await self._post_backend_json("/api/v1/search/reindex", body, timeout=INDEX_TIMEOUT)

    async def index_document(self, kb_id, doc_path, doc_name="", description="", content="", doc_id=""):
        """Index a single document: vector + graph. Stores vectors and records vector_index in metadata.

        Supports two modes:
        1. doc_id mode: provide doc_id, auto-resolves kb_id and doc_path
        2. Legacy mode: provide kb_id + doc_path
        """
        body = {
            "kb_id": kb_id,
            "doc_path": doc_path,
            "doc_name": doc_name,
            "description": description,
            "content": content,
        }
        if doc_id:
            body["doc_id"] = doc_id
        return await self._post_backend_json("/api/v1/search/index-document", body, timeout=INDEX_TIMEOUT)

    async def batch_index_documents(self, kb_id, doc_paths, force=False):
        """Batch document vector indexing."""
        body = {
            "kb_id": kb_id,
            "doc_paths": doc_paths,
            "force": force,
        }
        return await self._post_backend_json("/api/v1/search/batch-index", body, timeout=INDEX_TIMEOUT)

    async def search_stats(self, kb_id=""):
        """Vector index statistics."""
        return await self._get_backend("/api/v1/search/stats", kb_id=kb_id)

    async def delete_kb_vectors(self, kb_id: str, kb_path: str = "", path_only: bool = False):
        """Delete an entire KB's vector collection (backend DELETE /api/v1/search/kb/{kb_id}).

        Backend auto-cleans both kb_{uuid} and kb_{path} naming conventions,
        silently handling non-existent collections. Used for orphan collection cleanup.
        kb_path is optional; when passed, also cleans the path-named collection.
        path_only=True: delete ONLY the raw path/name-named collection, never the
        UUID one — for duplicate cleanup where the KB still owns real UUID vectors.
        """
        params = {"kb_path": kb_path} if kb_path else {}
        if path_only:
            params["path_only"] = "true"
        return await self._request(
            "DELETE", f"/api/v1/search/kb/{kb_id}",
            base=self.backend_url, params=params,
        )

    async def delete_document_vectors(self, kb_id: str, doc_path: str) -> dict:
        """Delete a single document's vector chunks (backend DELETE /api/v1/search/document).

        Called on document delete/move to clean up stale vectors. Backend
        silently handles non-existent chunks. Returns {success, kb_id, doc_path, cleaned}.
        """
        return await self._request(
            "DELETE", "/api/v1/search/document",
            base=self.backend_url, params={"kb_id": kb_id, "doc_path": doc_path},
        )

    async def graph_search(self, keyword, limit=20):
        """Graph document search (by name/path)."""
        return await self._get_backend(
            "/api/v1/graph/search/documents", keyword=keyword, limit=limit
        )

    async def graph_search_kbs(self, keyword, limit=20):
        """Graph KB search."""
        return await self._get_backend(
            "/api/v1/graph/search/kbs", keyword=keyword, limit=limit
        )

    async def graph_search_tags(self, keyword, limit=20):
        """Graph tag search."""
        return await self._get_backend(
            "/api/v1/graph/search/tags", keyword=keyword, limit=limit
        )

    async def graph_neighbors(self, node_id, node_type="document", depth=1):
        """Graph neighbor subgraph (document/KB/tag)."""
        return await self._get_backend(
            "/api/v1/graph/neighbors", node_id=node_id, node_type=node_type, depth=depth
        )

    async def graph_stats(self):
        """Graph statistics."""
        return await self._get_backend("/api/v1/graph/stats")

    # ──────────────────────────────────────────────────────────────
    # GRAPH v3 (document/KB/tag centric, no NER)
    # ──────────────────────────────────────────────────────────────

    async def graph_health(self) -> dict:
        """Graph health probe (Neo4j availability)."""
        return await self._get_backend("/api/v1/graph/health")

    async def graph_document(self, doc_path: str, limit: int = 50) -> dict:
        """Single document graph view: doc info + tags + related docs + cross-KB connections."""
        if not doc_path or not doc_path.strip():
            return {"success": False, "error": "doc_path is required (cannot be empty)", "status": 400}
        return await self._get_backend("/api/v1/graph/document",
                                       doc_path=doc_path, limit=limit)

    async def graph_document_related(self, doc_path: str, limit: int = 20) -> dict:
        """Document's related document list (quality-filtered)."""
        if not doc_path or not doc_path.strip():
            return {"success": False, "error": "doc_path is required (cannot be empty)", "status": 400}
        return await self._get_backend("/api/v1/graph/document/related",
                                       doc_path=doc_path, limit=limit)

    async def graph_documents_by_tag(self, tag_name: str, limit: int = 50) -> dict:
        """Find documents by tag."""
        if not tag_name or not tag_name.strip():
            return {"success": False, "error": "tag_name is required (cannot be empty)", "status": 400}
        return await self._get_backend("/api/v1/graph/documents-by-tag",
                                       tag_name=tag_name, limit=limit)

    async def graph_kb_overview(self, kb_id: str) -> dict:
        """KB graph overview: doc stats + tag distribution + related KBs + top docs."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._get_backend("/api/v1/graph/kb-overview", kb_id=kb_id)

    async def graph_build_kb(self, kb_id: str, force: bool = False) -> dict:
        """Build document relationship graph for an entire KB (based on metadata)."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._post_backend_json(
            "/api/v1/graph/build-kb",
            {"kb_id": kb_id, "force": force}, timeout=INDEX_TIMEOUT,
        )

    async def graph_build_all(self, force: bool = False) -> dict:
        """Build document relationship graph for all KBs."""
        return await self._post_backend_json(
            "/api/v1/graph/build-all",
            {"force": force}, timeout=INDEX_TIMEOUT,
        )

    async def graph_cross_kb_documents(self, min_kbs: int = 2, limit: int = 50) -> dict:
        """Cross-KB bridge documents."""
        return await self._get_backend(
            "/api/v1/graph/cross-kb-documents", min_kbs=min_kbs, limit=limit,
        )

    async def graph_document_paths(self, doc_a: str, doc_b: str,
                                    max_depth: int = 4) -> dict:
        """Shortest path between two documents."""
        if not doc_a or not doc_a.strip():
            return {"success": False, "error": "doc_a is required (cannot be empty)", "status": 400}
        if not doc_b or not doc_b.strip():
            return {"success": False, "error": "doc_b is required (cannot be empty)", "status": 400}
        return await self._get_backend(
            "/api/v1/graph/document-paths",
            doc_a=doc_a, doc_b=doc_b, max_depth=max_depth,
        )

    async def graph_central_documents(self, kb_id: str, top_n: int = 20) -> dict:
        """Most connected documents within a KB."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._get_backend(
            "/api/v1/graph/central-documents", kb_id=kb_id, top_n=top_n,
        )

    async def graph_delete_document(self, doc_path: str) -> dict:
        """Delete graph data for a single document."""
        if not doc_path or not doc_path.strip():
            return {"success": False, "error": "doc_path is required (cannot be empty)", "status": 400}
        return await self._request(
            "DELETE", "/api/v1/graph/document",
            base=self.backend_url, params={"doc_path": doc_path},
        )

    async def graph_delete_kb(self, kb_id: str) -> dict:
        """Delete all graph data for an entire KB."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._request(
            "DELETE", f"/api/v1/graph/kb/{kb_id}", base=self.backend_url,
        )

    # ================================================================
    # EXPERIENCE MANAGEMENT
    # ================================================================

    async def experience_init(self, kb_id: str) -> dict:
        """Initialize the experience folder."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._post_backend_json(f"/api/v1/experience/{kb_id}/init", {})

    async def experience_create(self, kb_id: str, title: str,
        scenario: str = "", category: str = "tip", problem: str = "",
        solution: str = "", result: str = "success",
        key_lessons: list = None, tags: list = None,
        severity: str = "normal", related_docs: list = None,
        prerequisites: list = None, metrics: dict = None,
        source_questions: list = None) -> dict:
        """Create a new experience record."""
        if (err := self._require_kb_id(kb_id)): return err
        body = {
            "title": title, "scenario": scenario, "category": category,
            "problem": problem, "solution": solution, "result": result,
            "key_lessons": key_lessons or [], "tags": tags or [],
            "severity": severity, "related_docs": related_docs or [],
            "prerequisites": prerequisites or [], "metrics": metrics or {},
            "source_questions": source_questions or [],
        }
        return await self._post_backend_json(f"/api/v1/experience/{kb_id}", body)

    async def experience_reindex(self, kb_id: str, exp_id: str = None) -> dict:
        """Reindex experience into vector store. exp_id=None reindexes all experiences in the KB."""
        if (err := self._require_kb_id(kb_id)): return err
        body = {}
        if exp_id:
            body["exp_id"] = exp_id
        return await self._post_backend_json(f"/api/v1/experience/{kb_id}/reindex", body)

    async def experience_read(self, kb_id: str, exp_id: str) -> dict:
        """Read experience metadata and content."""
        if (err := self._require_kb_id(kb_id)): return err
        if (err := self._require_exp_id(exp_id)): return err
        return await self._get_backend(f"/api/v1/experience/{kb_id}/{exp_id}")

    async def experience_list(self, kb_id: str, scenario: str = "",
        category: str = "", tag: str = "") -> dict:
        """List experiences, optionally filtered by scenario/category/tag."""
        if (err := self._require_kb_id(kb_id)): return err
        params = {}
        if scenario: params["scenario"] = scenario
        if category: params["category"] = category
        if tag: params["tag"] = tag
        return await self._get_backend(f"/api/v1/experience/{kb_id}", **params)

    async def experience_update(self, kb_id: str, exp_id: str, **kwargs) -> dict:
        """Update experience. Pass only the fields to update."""
        if (err := self._require_kb_id(kb_id)): return err
        if (err := self._require_exp_id(exp_id)): return err
        body = {k: v for k, v in kwargs.items() if v is not None and v != ""}
        return await self._request("PUT", f"/api/v1/experience/{kb_id}/{exp_id}",
                                   base=self.backend_url, json=body)

    async def experience_delete(self, kb_id: str, exp_id: str) -> dict:
        """Permanently delete an experience."""
        if (err := self._require_kb_id(kb_id)): return err
        if (err := self._require_exp_id(exp_id)): return err
        return await self._request("DELETE", f"/api/v1/experience/{kb_id}/{exp_id}",
                                   base=self.backend_url)

    async def experience_apply(self, kb_id: str, exp_id: str,
        user: str = "", context: str = "", result: str = "", notes: str = "") -> dict:
        """Mark an experience as applied."""
        if (err := self._require_kb_id(kb_id)): return err
        if (err := self._require_exp_id(exp_id)): return err
        body = {"user": user, "context": context, "result": result, "notes": notes}
        return await self._post_backend_json(
            f"/api/v1/experience/{kb_id}/{exp_id}/apply", body)

    async def experience_review(self, kb_id: str, exp_id: str,
        reviewer: str = "", rating: float = 5.0, comment: str = "") -> dict:
        """Review an experience (rating)."""
        if (err := self._require_kb_id(kb_id)): return err
        if (err := self._require_exp_id(exp_id)): return err
        body = {"reviewer": reviewer, "rating": rating, "comment": comment}
        return await self._post_backend_json(
            f"/api/v1/experience/{kb_id}/{exp_id}/review", body)

    async def experience_summary(self, kb_id: str) -> dict:
        """Get experience statistics summary."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._get_backend(f"/api/v1/experience/{kb_id}/summary")

    async def experience_search(self, kb_id: str, query: str, top_k: int = 10) -> dict:
        """Metadata search for experiences.
        NOTE: When kb_id is empty, the MCP tool layer (server.py) should
        automatically fall back to experience_search_global before calling this method.
        """
        if (err := self._require_kb_id(kb_id)): return err
        body = {"query": query, "top_k": top_k}
        return await self._post_backend_json(f"/api/v1/experience/{kb_id}/search", body)

    async def experience_search_vector(self, kb_id: str, query: str, top_k: int = 5) -> dict:
        """Vector semantic search for experiences.
        NOTE: When kb_id is empty, the MCP tool layer (server.py) should
        automatically fall back to experience_search_global before calling this method.
        """
        if (err := self._require_kb_id(kb_id)): return err
        body = {"query": query, "top_k": top_k}
        return await self._post_backend_json(f"/api/v1/experience/{kb_id}/vector-search", body)

    async def experience_search_global(self, query: str, top_k: int = 10,
                                        score_threshold: float = None,
                                        verify_content: bool = True) -> dict:
        """Cross-KB global experience search — HMRS pipeline (vector + content verification)."""
        body: dict = {"query": query, "top_k": top_k, "verify_content": verify_content}
        if score_threshold is not None:
            body["score_threshold"] = score_threshold
        return await self._post_backend_json("/api/v1/experience/global-search", body)

    async def experience_search_smart(self, query: str, top_k: int = 10,
                                       score_threshold: float = None,
                                       verify_content: bool = True) -> dict:
        """Smart experience search: delegates to experience_search_global.
        The MCP tool layer adds query understanding, adaptive thresholds,
        multi-round retrieval, and transparency metadata."""
        return await self.experience_search_global(
            query, top_k, score_threshold=score_threshold, verify_content=verify_content)

    # ── E0/E1: Experience extraction (heuristic + task bundle) ──

    async def experience_extract(self, kb_id: str, doc_paths: list = None,
                                  dry_run: bool = True, mode: str = "heuristic") -> dict:
        """E0/E1: Experience extraction. mode=prepare returns task bundle; heuristic for heuristic extraction.
        dry_run=True returns candidates only; False writes to draft pool."""
        if (err := self._require_kb_id(kb_id)): return err
        body = {"dry_run": dry_run, "mode": mode}
        if doc_paths is not None:
            body["doc_paths"] = doc_paths
        return await self._post_backend_json(f"/api/v1/experience/{kb_id}/extract", body)

    # ── E3: Draft pool ──

    async def experience_drafts_list(self, kb_id: str) -> dict:
        """List draft pool."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._get_backend(f"/api/v1/experience/{kb_id}/drafts")

    async def experience_draft_read(self, kb_id: str, draft_id: str) -> dict:
        """Read draft details."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._get_backend(f"/api/v1/experience/{kb_id}/drafts/{draft_id}")

    async def experience_draft_approve(self, kb_id: str, draft_id: str, edits: dict = None) -> dict:
        """Approve draft -> formal experience. edits can override fields."""
        if (err := self._require_kb_id(kb_id)): return err
        body = {"edits": edits} if edits else {}
        return await self._post_backend_json(
            f"/api/v1/experience/{kb_id}/drafts/{draft_id}/approve", body)

    async def experience_draft_reject(self, kb_id: str, draft_id: str, reason: str = "") -> dict:
        """Reject a draft."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._post_backend_json(
            f"/api/v1/experience/{kb_id}/drafts/{draft_id}/reject", {"reason": reason})

    # ── E6: Sync / stale ──

    async def experience_check_stale(self, kb_id: str) -> dict:
        """Check KB experience-document consistency."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._get_backend(f"/api/v1/experience/{kb_id}/stale")

    async def experience_check_stale_global(self) -> dict:
        """Global stale check."""
        return await self._post_backend_json("/api/v1/experience/stale-global", {})

    async def experience_sync_kb(self, kb_id: str) -> dict:
        """Mark entire KB for sync."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._post_backend_json(f"/api/v1/experience/{kb_id}/sync", {})

    # ── E8/E11: Dashboard / decay ──

    async def experience_dashboard(self, kb_id: str) -> dict:
        """Experience dashboard."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._get_backend(f"/api/v1/experience/{kb_id}/dashboard")

    async def experience_apply_decay(self, kb_id: str) -> dict:
        """Apply decay rules."""
        if (err := self._require_kb_id(kb_id)): return err
        return await self._post_backend_json(f"/api/v1/experience/{kb_id}/decay", {})

    # ================================================================
    # SOUL (人格训练系统)
    # ================================================================

    async def soul_ask(self, query: str, soul_kb_id: str = "", task_goal: str = "",
                       task_type: str = "", context_override: str = "",
                       conversation_id: str = "") -> dict:
        """人格注入问答(同步;长任务由 MCP 层 task_registry 包裹)。"""
        body = {
            "query": query, "soul_kb_id": soul_kb_id, "task_goal": task_goal,
            "task_type": task_type, "async_mode": False,
            "context_override": context_override, "conversation_id": conversation_id,
        }
        return await self._post_backend_json("/api/v1/soul/ask", body, timeout=SOUL_TIMEOUT + 15)

    async def soul_hmrs_ask(self, query: str, soul_kb_id: str = "", task_goal: str = "",
                             task_type: str = "", top_k: int = 5) -> dict:
        """HMRS+SOUL 组合问答(先检索后人格, 后端编排)。"""
        body = {
            "query": query, "soul_kb_id": soul_kb_id, "task_goal": task_goal,
            "task_type": task_type, "top_k": top_k,
        }
        return await self._post_backend_json("/api/v1/soul/hmrs-ask", body, timeout=SOUL_TIMEOUT + 15)

    # Deprecated alias: the tool was renamed to soul_hmrs_ask with the system rename.
    soul_qdcvr_ask = soul_hmrs_ask

    async def soul_status(self, soul_kb_id: str, summary_window: int = 30) -> dict:
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._get_backend(
            f"/api/v1/soul/{soul_kb_id}/status", summary_window=summary_window)

    async def soul_list(self) -> dict:
        return await self._get_backend("/api/v1/soul/list")

    async def soul_bootstrap(self, soul_kb_id: str, kb_scope: list = None,
                             domain_labels: list = None,
                             supported_task_types: list = None,
                             harness: str = "", model: str = "",
                             async_mode: bool = False) -> dict:
        """后端侧初始化(soul-config.yml + profile + meditation config)。

        含初始 profile-summary 生成(harness 调用),可超过默认 30s → 用 INDEX_TIMEOUT。
        async_mode=True: profile-summary 后台生成, 快速返回 task_id(轮询 /api/v1/soul/tasks/{id})。
        harness/model 空 → 全局默认(soul.default_harness / default_model)。
        """
        return await self._post_backend_json("/api/v1/soul/bootstrap", {
            "soul_kb_id": soul_kb_id, "kb_scope": kb_scope or [],
            "domain_labels": domain_labels or [],
            "supported_task_types": supported_task_types or [],
            "harness": harness or "",
            "model": model or "",
            "async_mode": async_mode,
        }, timeout=INDEX_TIMEOUT)

    async def soul_config_update(self, soul_kb_id: str, kb_scope: list = None,
                                 domain_labels: list = None,
                                 supported_task_types: list = None,
                                 route_weight: float = None) -> dict:
        if (err := self._require_kb_id(soul_kb_id)): return err
        body = {}
        if kb_scope is not None: body["kb_scope"] = kb_scope
        if domain_labels is not None: body["domain_labels"] = domain_labels
        if supported_task_types is not None: body["supported_task_types"] = supported_task_types
        if route_weight is not None: body["route_weight"] = route_weight
        # P2 (2026-09-09): 后端会刷新 profile(实测 86s), 默认 30s 超时必然失败
        return await self._put_backend_json(
            f"/api/v1/soul/{soul_kb_id}/config", body, timeout=SOUL_TIMEOUT)

    async def soul_delete(self, soul_kb_id: str, purge_experiences: bool = False) -> dict:
        """删除前 checkpoint + 缓存清理(后端侧);web 层 KB 删除由 MCP 工具编排。"""
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._request(
            "DELETE", f"/api/v1/soul/{soul_kb_id}", base=self.backend_url,
            params={"purge_experiences": purge_experiences})

    async def soul_router(self, query: str, task_goal: str = "", task_type: str = "") -> dict:
        # P2 (2026-09-09): 路由缓存失效后(如 config 变更)首次路由需重建, 实测可超 30s
        return await self._post_backend_json("/api/v1/soul/router", {
            "query": query, "task_goal": task_goal, "task_type": task_type,
        }, timeout=SOUL_TIMEOUT)

    async def soul_router_status(self) -> dict:
        return await self._get_backend("/api/v1/soul/router/status")

    async def soul_learn(self, soul_kb_id: str, doc_paths: list, limit: int = 5,
                         rounds: int = 1, async_mode: bool = False) -> dict:
        if (err := self._require_kb_id(soul_kb_id)): return err
        body = {"doc_paths": doc_paths, "limit": limit, "rounds": rounds}
        if async_mode:
            body["async_mode"] = True
        return await self._post_backend_json(
            f"/api/v1/soul/{soul_kb_id}/learn", body,
            timeout=MEDITATION_TIMEOUT)

    async def soul_learn_all(self, soul_kb_id: str = "", max_docs: int = 20,
                             dry_run: bool = False, rounds: int = 1,
                             async_mode: bool = False) -> dict:
        # 空 soul_kb_id → /api/v1/soul/learn-all(全库自举路由)
        url = (f"/api/v1/soul/{soul_kb_id}/learn-all" if soul_kb_id
               else "/api/v1/soul/learn-all")
        body = {"max_docs": max_docs, "dry_run": dry_run, "rounds": rounds}
        if async_mode:
            body["async_mode"] = True
        return await self._post_backend_json(url, body, timeout=MEDITATION_TIMEOUT)

    async def soul_review_drafts_batch(self, soul_kb_id: str, draft_type: str = "memory",
                                       action: str = "approve", draft_ids: list = None,
                                       force: bool = False, async_mode: bool = True) -> dict:
        """批量审批/驳回(单请求); async_mode=True 后端异步返回 task_id。"""
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(f"/api/v1/soul/{soul_kb_id}/review-drafts", {
            "type": draft_type, "action": action, "draft_ids": draft_ids or [],
            "force": force, "async_mode": async_mode,
        }, timeout=SOUL_TIMEOUT)

    async def soul_task_status(self, task_id: str) -> dict:
        """后端 SOUL 长任务进度 (GET /api/v1/soul/tasks/{task_id})。"""
        return await self._get_backend(f"/api/v1/soul/tasks/{task_id}")

    async def soul_train_rl(self, soul_kb_id: str, rounds: int = 1,
                            async_mode: bool = False) -> dict:
        """RL 强化训练(好奇心×评价×策略更新); async_mode=True 返回后端 task_id。"""
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(
            f"/api/v1/soul/{soul_kb_id}/train-rl",
            {"rounds": rounds, "async_mode": async_mode},
            timeout=SOUL_TIMEOUT)

    async def soul_evaluate(self, soul_kb_id: str) -> dict:
        """评价 Agent 四维人格评分(RL 奖励信号)。"""
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(
            f"/api/v1/soul/{soul_kb_id}/evaluate", {}, timeout=SOUL_TIMEOUT)

    async def soul_gen_cognition_drafts(self, soul_kb_id: str,
                                        async_mode: bool = True) -> dict:
        """生成认知草稿(策略更新建议); async_mode=True 返回后端 task_id。"""
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(
            f"/api/v1/soul/{soul_kb_id}/cognition-drafts",
            {"async_mode": async_mode}, timeout=SOUL_TIMEOUT)

    async def soul_eval(self, soul_kb_id: str, question: str, answer: str,
                        evidence_paths: list) -> dict:
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(
            f"/api/v1/soul/{soul_kb_id}/eval",
            {"question": question, "answer": answer, "evidence_paths": evidence_paths or []},
            timeout=SOUL_TIMEOUT)

    async def soul_checkpoint(self, soul_kb_id: str) -> dict:
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(f"/api/v1/soul/{soul_kb_id}/checkpoint", {})

    async def soul_review_drafts(self, soul_kb_id: str, draft_type: str = "memory",
                                 action: str = "list", draft_id: str = "",
                                 force: bool = False) -> dict:
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(f"/api/v1/soul/{soul_kb_id}/review-drafts", {
            "type": draft_type, "action": action, "draft_id": draft_id, "force": force,
        })

    async def soul_calibrate(self, soul_kb_id: str) -> dict:
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(
            f"/api/v1/soul/{soul_kb_id}/calibrate", {}, timeout=SOUL_TIMEOUT)

    async def soul_reflect(self, soul_kb_id: str) -> dict:
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(
            f"/api/v1/soul/{soul_kb_id}/reflect", {}, timeout=MEDITATION_TIMEOUT)

    async def soul_rollback(self, soul_kb_id: str, checkpoint_id: str) -> dict:
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(
            f"/api/v1/soul/{soul_kb_id}/rollback", {"checkpoint_id": checkpoint_id})

    async def soul_export(self, soul_kb_id: str, min_score: float = 4.0,
                          limit: int = 1000) -> dict:
        if (err := self._require_kb_id(soul_kb_id)): return err
        return await self._post_backend_json(
            f"/api/v1/soul/{soul_kb_id}/export",
            {"min_score": min_score, "limit": limit})

    async def meditation_status(self, kb_id: str = "") -> dict:
        """Get meditation status."""
        params = {}
        if kb_id:
            params["kb_id"] = kb_id
        return await self._get_backend("/api/v1/meditation/status", **params)

    async def meditation_run(self, kb_id: str = "", trigger: str = "manual") -> dict:
        """Trigger meditation run."""
        return await self._post_backend_json("/api/v1/meditation/run", {
            "kb_id": kb_id, "trigger": trigger,
        }, timeout=MEDITATION_TIMEOUT)

    async def meditation_history(self, kb_id: str = "", limit: int = 20) -> dict:
        """List meditation runs."""
        params = {"limit": limit}
        if kb_id:
            params["kb_id"] = kb_id
        return await self._get_backend("/api/v1/meditation/history", **params)

    async def meditation_config_get(self, kb_id: str) -> dict:
        """Get meditation config for a KB."""
        return await self._get_backend("/api/v1/meditation/config", kb_id=kb_id)

    async def meditation_config_update(self, kb_id: str, config: dict) -> dict:
        """Update meditation config."""
        return await self._put_backend_json("/api/v1/meditation/config", {
            "kb_id": kb_id, "config": config,
        })

    async def meditation_signals(self, kb_id: str = "", days: int = 7) -> dict:
        """List meditation signals."""
        params = {"days": days}
        if kb_id:
            params["kb_id"] = kb_id
        return await self._get_backend("/api/v1/meditation/signals", **params)
