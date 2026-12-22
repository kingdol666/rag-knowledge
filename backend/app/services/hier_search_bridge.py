"""GHR v2 bridge for SOUL retrieval.

SOUL's knowledge retrieval used to call the legacy two-stage search service
directly.  As of the 2026-12-16 GHR-only cleanup, SOUL must use the same
GHR v2 policy (`kb_hier_search`) as every other knowledge-base path.

The canonical GHR implementation lives in the kb-mcp process (the single
public retrieval policy, exposed on the loopback `/internal/ghr` route).  This
bridge calls that fixed loopback endpoint and normalizes the response to the
stage2-shaped dict the SOUL services already consume.  If kb-mcp is
unavailable, it falls back to the bounded legacy two-stage service so SOUL
degrades rather than fails outright.

Test/injection compatibility: when a caller has monkeypatched
`two_stage_search_service.search_async`, the bridge honors that override
instead of hitting the live service.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from app.services.two_stage_search_service import two_stage_search_service

logger = logging.getLogger(__name__)

# Fixed loopback URL (same service as kb-lane.ts); never caller-controlled.
# Port resolves from KB_MCP_HTTP_PORT / RAG_KB_MCP_PORT (default 8000), matching
# the kb-mcp server.py --http flag and the web-side kb-mcp-config module.
_PORT_RAW = os.environ.get("KB_MCP_HTTP_PORT") or os.environ.get("RAG_KB_MCP_PORT") or ""
_GHR_PORT = int(_PORT_RAW) if _PORT_RAW.isdigit() and 0 < int(_PORT_RAW) < 65536 else 8000
_GHR_URL = f"http://127.0.0.1:{_GHR_PORT}/internal/ghr"
_ORIGINAL_SEARCH_ASYNC = getattr(two_stage_search_service.search_async, "__func__", None)


def _search_async_overridden() -> bool:
    current = getattr(two_stage_search_service, "search_async", None)
    fn = getattr(current, "__func__", None)
    return _ORIGINAL_SEARCH_ASYNC is not None and fn is not _ORIGINAL_SEARCH_ASYNC


def _normalize_ghr(data: dict[str, Any]) -> dict[str, Any]:
    results = []
    for item in (data.get("results") or []):
        if not isinstance(item, dict):
            continue
        results.append({
            "doc_path": item.get("doc_path") or "",
            "content": item.get("content") or "",
            "score": float(item.get("score") or 0.0),
            "chunk_index": item.get("chunk_index"),
            "sources": item.get("sources") or [],
            "rrf": item.get("rrf"),
            # GHR v2.4 additive per-hit evidence (absent on older servers)
            "kb_name": item.get("kb_name") or "",
            "kb_path": item.get("kb_path") or "",
            "answerability": item.get("answerability"),
            "answer_type_match": item.get("answer_type_match"),
            "rerank_score": item.get("rerank_score"),
        })
    # scope / retrieval are passed through wholesale, so the GHR v2.4
    # diagnostics (scope.acl, scope.discovery, retrieval.timing,
    # retrieval.rerank, retrieval.answerability) ride along unchanged.
    return {
        "success": True,
        "policy": data.get("policy") or "ghr-v2",
        "fusion": data.get("fusion") or "",
        "route": data.get("route"),
        "scope": data.get("scope") or {},
        "retrieval": data.get("retrieval") or {},
        "confidence": data.get("confidence") or {},
        "abstain_recommended": bool(data.get("abstain_recommended")),
        "stage2": {"results": results},
        "results": results,
        "count": len(results),
        "citation_contract": data.get("citation_contract"),
        "trace": data.get("trace"),
    }


async def search_stage2_like(query: str, kb_id: str | None = None,
                             stage2_top_k: int = 8,
                             balance_kbs: bool = False) -> dict[str, Any]:
    """Run GHR v2 (default), falling back to legacy two-stage only if needed."""
    if _search_async_overridden():
        return await two_stage_search_service.search_async(
            query=query, kb_id=kb_id, stage2_top_k=stage2_top_k,
            enable_graph_expansion=True, balance_kbs=balance_kbs)
    payload = {
        "query": query,
        "kb_scope": kb_id or "",
        "top_k": int(stage2_top_k),
        "candidate_cap": int(stage2_top_k),
        "stage1_top_k": 20,
        "stage2_top_k": int(stage2_top_k),
        "score_threshold": 0.35,
        "scope_policy": "strict",
    }
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(_GHR_URL, json=payload)
        # Tenant-ACL denial must surface as a structured error, NOT fall back
        # to the legacy two-stage lane (that would bypass the ACL decision).
        if resp.status_code == 403:
            try:
                body = resp.json()
            except Exception:  # noqa: BLE001 — non-JSON 403 body
                body = {}
            return {
                "success": False,
                "status": 403,
                "error": "scope_forbidden",
                "detail": str(body.get("detail") or body.get("message")
                              or "requested scope is not allowed for this account"),
                "scope": body.get("scope") or {},
                "stage2": {"results": []},
                "results": [],
                "count": 0,
            }
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("success") is True:
            return _normalize_ghr(data)
        logger.debug("GHR bridge returned non-success: %s", str(data)[:200])
    except Exception as exc:  # noqa: BLE001 — degrade to bounded legacy lane
        logger.debug("GHR bridge unavailable, falling back to two-stage: %s", exc)
    return await two_stage_search_service.search_async(
        query=query, kb_id=kb_id, stage2_top_k=stage2_top_k,
        enable_graph_expansion=True, balance_kbs=balance_kbs)
