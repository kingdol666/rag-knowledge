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

# R34-11: opt-in same-scope two-stage fallback after a GHR zero-hit.
# Default OFF = abstain-only. The env var is re-read per call (hot reload);
# config.yml defaults are intentionally untouched. The key must match the AWS
# rag-bridge side (plan §5.3).
_FALLBACK_SAME_SCOPE_ENV = "RAG_GHR_FALLBACK_SAME_SCOPE"
_FALLBACK_TRUE_VALUES = {"1", "true", "yes", "on"}


def _fallback_same_scope_enabled() -> bool:
    return os.environ.get(_FALLBACK_SAME_SCOPE_ENV, "").strip().lower() in _FALLBACK_TRUE_VALUES


class _GHRForbidden(Exception):
    """Tenant-ACL denial (HTTP 403); must not fall back to the legacy lane."""

    def __init__(self, status: int, error: str, detail: str, scope: dict[str, Any]):
        super().__init__(detail)
        self.status = status
        self.error = error
        self.detail = detail
        self.scope = scope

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


async def _post_ghr(payload: dict[str, Any]) -> dict[str, Any] | None:
    """POST the fixed loopback GHR endpoint.

    Returns the parsed 2xx body, ``None`` when the lane is unavailable, and
    raises :class:`_GHRForbidden` on a 403 structured denial.
    """
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(_GHR_URL, json=payload)
    except Exception as exc:  # noqa: BLE001 — lane unreachable; degrade lane decides
        logger.debug("GHR bridge request failed: %s", exc)
        return None
    if resp.status_code == 403:
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001 — non-JSON 403 body
            body = {}
        raise _GHRForbidden(
            403,
            "scope_forbidden",
            str(body.get("detail") or body.get("message")
                or "requested scope is not allowed for this account"),
            body.get("scope") or {},
        )
    try:
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:  # noqa: BLE001 — non-2xx / malformed body
        logger.debug("GHR bridge non-success: %s", exc)
        return None


async def _same_scope_fallback(
    query: str, kb_id: str, stage2_top_k: int, normalized: dict[str, Any]
) -> dict[str, Any]:
    """Opt-in two-stage fallback strictly inside the resolved ``kb_id``.

    Never widens to parent/child KBs (``allow_scope_fallback=False``), never
    balances across KBs (``balance_kbs=False``), and preserves the GHR
    abstain metadata; only a provenance tag is added.
    """
    legacy = await two_stage_search_service.search_async(
        query=query, kb_id=kb_id, stage2_top_k=stage2_top_k,
        enable_graph_expansion=True, balance_kbs=False,
        allow_scope_fallback=False)
    results = legacy.get("results") or (legacy.get("stage2") or {}).get("results") or []
    return {
        **normalized,
        "results": results,
        "stage2": {"results": results},
        "count": len(results),
        "fallback": "two_stage_same_scope",
        "retrievalMode": "two_stage_same_scope",
        "fallbackAvailable": True,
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
        data = await _post_ghr(payload)
    except _GHRForbidden as exc:
        # Tenant-ACL denial must surface as a structured error, NOT fall back
        # to the legacy two-stage lane (that would bypass the ACL decision).
        return {
            "success": False,
            "status": exc.status,
            "error": exc.error,
            "detail": exc.detail,
            "scope": exc.scope,
            "stage2": {"results": []},
            "results": [],
            "count": 0,
        }

    if isinstance(data, dict) and data.get("success") is True:
        normalized = _normalize_ghr(data)
        if (normalized["count"] == 0 and kb_id and _fallback_same_scope_enabled()):
            return await _same_scope_fallback(query, kb_id, stage2_top_k, normalized)
        return normalized

    # GHR lane unavailable / non-success: bounded legacy degrade.
    # R34-11: never widen scope (allow_scope_fallback=False); a non-empty
    # kb_id forces balance_kbs off so the degrade lane cannot cross KBs.
    legacy_balance = False if kb_id else balance_kbs
    return await two_stage_search_service.search_async(
        query=query, kb_id=kb_id, stage2_top_k=stage2_top_k,
        enable_graph_expansion=True, balance_kbs=legacy_balance,
        allow_scope_fallback=False)
