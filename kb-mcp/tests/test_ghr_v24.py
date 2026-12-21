"""Unit tests for GHR v2.4: tenant ACL, metadata cache + lazy loading, scope
discovery, adaptive gate, answerability, rerank and the unresolved-scope fix."""
from __future__ import annotations

import json
import math
import re
import sys
import zlib
from pathlib import Path

import pytest

_MCP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_MCP_ROOT))
import server  # noqa: E402

_STOP = {"how", "many", "is", "the", "for", "what", "and", "with", "are"}
_ALICE = {"id": "u-alice", "username": "alice", "role": "user"}
_BOB = {"id": "u-bob", "username": "bob", "role": "user"}
_ADMIN = {"id": "u-admin", "username": "root", "role": "admin"}
_SERVICE = {"id": "svc-mcp", "username": "mcp-service", "role": "service"}


def _toy_embed(text: str, dims: int = 64) -> list[float]:
    vec = [0.0] * dims
    for tok in re.findall(r"[a-z0-9]+", text.lower()):
        if tok not in _STOP:
            vec[zlib.crc32(tok.encode()) % dims] += 1.0
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


class FakeClient:
    """Two tenants (acme -> escrow desk, globex -> mlops) with toy signals."""

    def __init__(self, rows_by_kb=None, probe_rows=None, meta_hits=None, embed_on=True):
        self.rows_by_kb = rows_by_kb or {}
        self.probe_rows = probe_rows or []
        self.meta_hits = meta_hits or []
        self.embed_on = embed_on
        self.calls: list[tuple[str, str]] = []
        self.doc_calls: list[str] = []
        self.rerank_scores = None
        self.rerank_error = None
        self.kbs = [
            {"kbId": "tA", "name": "Acme legal", "path": "acme", "parentId": None,
             "description": "acme contracts procurement escrow policies"},
            {"kbId": "tA-escrow", "name": "Acme escrow desk", "path": "acme/escrow",
             "parentId": "tA", "description": "escrow release windows contract milestones"},
            {"kbId": "tB", "name": "Globex engineering", "path": "globex", "parentId": None,
             "description": "machine learning model deployment"},
            {"kbId": "tB-mlops", "name": "Globex MLOps", "path": "globex/mlops",
             "parentId": "tB", "description": "model serving latency gpu budget"},
        ]

    def _rows_for(self, kb_id: str) -> list[dict]:
        kids = {kb_id} | {k["kbId"] for k in self.kbs if k.get("parentId") == kb_id}
        rows = [r for kid in kids for r in self.rows_by_kb.get(kid, [])]
        # probe_rows model chunk evidence that exists in the index: a scoped
        # search over that KB (or its subtree) sees them too.
        return rows + [r for r in self.probe_rows if r.get("kb_id") in kids]

    async def kb_list(self):
        return {"success": True, "knowledgeBases": list(self.kbs)}

    async def fs_get_tree(self):
        return {"success": True, "tree": []}

    async def kb_get_documents(self, kid: str):
        self.doc_calls.append(kid)
        names = []
        for r in self.rows_by_kb.get(kid, []):
            n = str(r.get("doc_path") or "doc.md").rsplit("/", 1)[-1]
            if n not in names:
                names.append(n)
        docs = [{"name": n, "path": f"{kid}/{n}", "description": n, "tags": []} for n in names]
        return {"success": True, "documents": docs}

    async def kb_search(self, query, top_k=10, kb_id=""):
        self.calls.append(("metadata", kb_id))
        if not kb_id:
            return {"success": True, "hits": list(self.meta_hits)}
        kept = [h for h in self.meta_hits
                if h.get("kbId") == kb_id or str(h.get("path", "")).startswith(kb_id + "/")]
        return {"success": True, "hits": kept}

    async def two_stage_search(self, query, kb_id="", **kwargs):
        self.calls.append(("two_stage", kb_id))
        return {"success": True, "stage2": {"results": self._rows_for(kb_id) if kb_id
                                            else list(self.probe_rows)}}

    async def vector_search(self, query, kb_id="", **kwargs):
        self.calls.append(("vector", kb_id))
        return {"success": True, "results": self._rows_for(kb_id) if kb_id
                else list(self.probe_rows)}

    async def embed_texts(self, texts, timeout=None):
        if not self.embed_on:
            return {"success": False, "error": "embedding_unavailable", "status": 503}
        return {"success": True, "dimensions": 64, "embeddings": [_toy_embed(t) for t in texts]}

    async def rerank(self, query, texts, top_n=None, timeout=None):
        if self.rerank_error:
            return {"success": False, "error": self.rerank_error, "status": 503}
        scores = self.rerank_scores if self.rerank_scores is not None else [0.5] * len(texts)
        return {"success": True, "model": "fake-cross-encoder", "scores": list(scores)}

    async def auth_verify(self, token: str):
        return {"valid": False}


def _row(kb_id: str, doc: str, idx: int, score: float, content: str = "") -> dict:
    return {"kb_id": kb_id, "doc_path": f"{kb_id}/{doc}", "chunk_index": idx,
            "score": score, "content": content or f"{doc} chunk {idx}",
            "score_source": "vector"}


def _install(monkeypatch, client: FakeClient, acl: dict | None = None, tmp_path=None):
    monkeypatch.setattr(server, "_client", lambda: client)
    monkeypatch.setattr(server, "_kb_inactive_ids", lambda: set())
    path = (tmp_path or Path(server._ACL_PATH).parent) / ".kb-acl-test.json"
    path = tmp_path / ".kb-acl.json" if tmp_path else path
    if acl is None:
        monkeypatch.setattr(server, "_ACL_PATH", tmp_path / ".kb-acl.json")
    else:
        path.write_text(json.dumps(acl), encoding="utf-8")
        monkeypatch.setattr(server, "_ACL_PATH", path)
    server._invalidate_catalog()
    server._principal_cache.clear()
    return client


async def _call(**kwargs):
    args = {
        "query": "escrow release window for the acme contract",
        "kb_scope": "tA-escrow", "top_k": 12, "candidate_cap": 12,
        "stage1_top_k": 20, "stage2_top_k": 5, "score_threshold": 0.30,
        "route_top_docs": 5, "escalate_below": 0.45,
        "result_relative_cutoff": 0.0, "result_min_score": 0.0,
    }
    args.update(kwargs)
    return json.loads(await server._ghr_search_impl(**args))


_ACL = {
    "enabled": True,
    "tenants": {"acme": {"label": "Acme", "roots": ["acme"]},
                "globex": {"label": "Globex", "roots": ["globex"]}},
    "bindings": {"username:alice": ["acme"], "role:admin": ["*"]},
}


@pytest.mark.asyncio
async def test_strict_scope_never_widens_even_if_a_lane_returns_foreign_rows(monkeypatch, tmp_path):
    """A backend lane that answers a scoped query with foreign-KB chunks can
    never widen a strict search: the merge drops them."""
    client = _install(monkeypatch, FakeClient(), tmp_path=tmp_path)
    foreign = [_row("tB-mlops", "serving.md", 0, 0.95), _row("tA-escrow", "escrow.md", 0, 0.70)]

    async def leaky(query, kb_id="", **kwargs):
        client.calls.append(("vector", kb_id))
        return {"success": True, "results": foreign}
    monkeypatch.setattr(client, "vector_search", leaky)

    async def leaky_two(query, kb_id="", **kwargs):
        return {"success": True, "stage2": {"results": foreign}}
    monkeypatch.setattr(client, "two_stage_search", leaky_two)
    out = await _call(kb_scope="acme/escrow")
    assert [r["kb_id"] for r in out["results"]] == ["tA-escrow"]


@pytest.fixture
def arena(monkeypatch, tmp_path):
    probe = [_row("tA-escrow", "escrow.md", 0, 0.80, "The Acme escrow release window is 30 days."),
             _row("tB-mlops", "serving.md", 0, 0.50, "Model serving latency budget.")]
    meta = [{"kbId": "tA-escrow", "path": "tA-escrow/escrow.md", "docName": "escrow.md", "score": 4.0}]
    return _install(monkeypatch, FakeClient(probe_rows=probe, meta_hits=meta), tmp_path=tmp_path)


# ── defaults / regression ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_v23_defaults_and_new_diagnostics_fields(monkeypatch, tmp_path):
    client = _install(monkeypatch, FakeClient({"tA-escrow": [
        _row("tA-escrow", "primary.md", 0, 0.80),
        _row("tA-escrow", "primary.md", 1, 0.50),
        _row("tA-escrow", "primary.md", 2, 0.40),
    ]}), tmp_path=tmp_path)
    out = await _call(result_relative_cutoff=0.60, result_min_score=0.48)
    assert out["success"] is True
    assert out["fusion"] == "ghr-v2.4-governed-content-gate"
    assert [round(r["score"], 2) for r in out["results"]] == [0.80, 0.50]
    gate = out["retrieval"]["content_gate"]
    assert gate["mode"] == "fixed" and gate["candidates"] == 3 and gate["dropped"] == 1
    assert len(gate["dropped_items"]) == 1 and gate["dropped_items"][0]["score"] == 0.4
    assert gate["pool"]["n"] == 3 and gate["adaptive"] is None
    assert out["scope"]["acl"]["enforced"] is False
    assert out["scope"]["discovery"] is None
    assert out["trace"]["version"] == "ghr-v2.4"
    assert [s["step"] for s in out["trace"]["steps"]] == [
        "scope_resolve", "content", "metadata", "select_gate"]
    assert out["retrieval"]["timing"]["total_ms"] >= 0
    assert out["retrieval"]["rerank"] is None
    assert out["retrieval"]["answerability"]["weight"] == 0.0
    assert all("answerability" in r and "kb_name" in r for r in out["results"])
    assert out["results"][0]["kb_name"] == "Acme escrow desk"
    # only the contributing leaf paid the document-metadata round trip
    assert client.doc_calls == ["tA-escrow"]


@pytest.mark.asyncio
async def test_unresolvable_scope_strict_returns_no_evidence(monkeypatch, tmp_path):
    client = _install(monkeypatch, FakeClient({"tA-escrow": [_row("tA-escrow", "a.md", 0, 0.9)]}),
                      tmp_path=tmp_path)
    out = await _call(kb_scope="no-such-scope")
    assert out["success"] is True
    assert out["results"] == [] and out["count"] == 0
    assert out["scope"]["unresolved"] is True
    assert out["retrieval"]["scope_fallback"] == "scope_not_found"
    assert out["abstain_recommended"] is True
    # the legacy defect searched the whole platform on a bad scope
    assert client.calls == []


@pytest.mark.asyncio
async def test_unresolvable_scope_guarded_keeps_legacy_fallback(monkeypatch, tmp_path):
    client = _install(monkeypatch, FakeClient(), tmp_path=tmp_path)
    out = await _call(kb_scope="no-such-scope", scope_policy="guarded")
    assert out["scope"]["unresolved"] is False
    assert ("vector", "") in client.calls


@pytest.mark.asyncio
async def test_metadata_cache_hit_and_invalidation(monkeypatch, tmp_path):
    client = _install(monkeypatch, FakeClient({"tA-escrow": [
        _row("tA-escrow", "a.md", 0, 0.90)]}), tmp_path=tmp_path)
    first = await _call()
    second = await _call()
    assert first["retrieval"]["timing"]["catalog_cache_hit"] is False
    assert first["retrieval"]["timing"]["doc_fetches"] == 1
    assert second["retrieval"]["timing"]["catalog_cache_hit"] is True
    assert second["retrieval"]["timing"]["doc_cache_hits"] == 1
    assert client.doc_calls == ["tA-escrow"]
    server._invalidate_catalog()
    third = await _call()
    assert third["retrieval"]["timing"]["catalog_cache_hit"] is False
    assert client.doc_calls == ["tA-escrow", "tA-escrow"]


@pytest.mark.asyncio
async def test_failed_doc_read_is_not_cached(monkeypatch, tmp_path):
    client = _install(monkeypatch, FakeClient(), tmp_path=tmp_path)
    calls = {"n": 0}

    async def flaky(kid):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"success": False, "error": "boom"}
        return {"success": True, "documents": [{"name": "escrow.md", "path": "x/escrow.md"}]}
    monkeypatch.setattr(client, "kb_get_documents", flaky)
    monkeypatch.setattr(client, "rows_by_kb", {"tA-escrow": [_row("tA-escrow", "escrow.md", 0, 0.9)]})
    first = await _call()
    assert any(e["lane"] == "catalogue_docs" for e in first["retrieval"]["errors"])
    second = await _call()
    assert second["retrieval"]["timing"]["doc_cache_hits"] == 0
    assert second["retrieval"]["timing"]["doc_fetches"] == 1
    assert calls["n"] == 2


# ── tenant ACL ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_acl_denies_scope_outside_tenants_without_enumeration(monkeypatch, tmp_path):
    client = _install(monkeypatch, FakeClient(), acl=_ACL, tmp_path=tmp_path)
    for scope in ("globex", "globex/mlops", "does-not-exist"):
        out = await _call(principal=_ALICE, kb_scope=scope)
        assert out["success"] is False and out["status"] == 403
        assert out["error"] == "scope_forbidden"
    assert client.calls == []


@pytest.mark.asyncio
async def test_acl_allows_own_tenant_and_labels_it(monkeypatch, tmp_path):
    client = _install(monkeypatch, FakeClient({"tA-escrow": [
        _row("tA-escrow", "escrow.md", 0, 0.90)]}), acl=_ACL, tmp_path=tmp_path)
    out = await _call(principal=_ALICE, kb_scope="acme/escrow")
    assert out["success"] is True and out["count"] == 1
    assert out["scope"]["acl"] == {
        "enforced": True, "principal": _ALICE, "allowed_tenants": ["acme"],
        "scope_tenants": ["acme"], "allowed_kb_count": 2}
    assert out["scope"]["acl"]["allowed_tenants"] == ["acme"]


@pytest.mark.asyncio
async def test_acl_unscoped_query_never_leaves_allowed_tenants(monkeypatch, tmp_path):
    client = _install(monkeypatch, FakeClient(probe_rows=[
        _row("tA-escrow", "escrow.md", 0, 0.80, "The Acme escrow release window is 30 days."),
        _row("tB-mlops", "serving.md", 0, 0.78, "escrow release window acme contract machine learning"),
    ]), acl=_ACL, tmp_path=tmp_path)
    out = await _call(principal=_ALICE, kb_scope="", scope_discovery="off")
    assert out["success"] is True
    assert all(r["kb_id"] in {"tA", "tA-escrow"} for r in out["results"])
    # discovery candidates are also confined to the caller's tenants
    disc = await _call(principal=_ALICE, kb_scope="", scope_discovery="auto")
    assert disc["scope"]["discovery"] is not None
    assert {c["kb_id"] for c in disc["scope"]["discovery"]["kb_candidates"]} <= {"tA", "tA-escrow"}
    assert set(disc["scope"]["discovery"]["selected_ids"]) <= {"tA", "tA-escrow"}


@pytest.mark.asyncio
async def test_acl_fails_closed_for_unbound_principal(monkeypatch, tmp_path):
    _install(monkeypatch, FakeClient(probe_rows=[
        _row("tA-escrow", "escrow.md", 0, 0.80)]), acl=_ACL, tmp_path=tmp_path)
    out = await _call(principal=_BOB, kb_scope="")
    assert out["results"] == [] and out["scope"]["acl"]["allowed_kb_count"] == 0
    denied = await _call(principal=_BOB, kb_scope="acme")
    assert denied["status"] == 403


@pytest.mark.asyncio
async def test_acl_admin_unrestricted_and_service_needs_explicit_binding(monkeypatch, tmp_path):
    _install(monkeypatch, FakeClient({"tB-mlops": [_row("tB-mlops", "s.md", 0, 0.9)]}),
             acl=_ACL, tmp_path=tmp_path)
    out = await _call(principal=_ADMIN, kb_scope="globex")
    assert out["success"] is True and out["count"] == 1
    assert out["scope"]["acl"]["allowed_tenants"] == ["*"]
    # the MCP service account is not privileged by default (fail closed) …
    denied = await _call(principal=_SERVICE, kb_scope="globex")
    assert denied["status"] == 403 and denied["error"] == "scope_forbidden"
    # … until an admin binds it explicitly
    bound = {**_ACL, "bindings": {**_ACL["bindings"], "role:service": ["*"]}}
    _install(monkeypatch, FakeClient({"tB-mlops": [_row("tB-mlops", "s.md", 0, 0.9)]}),
             acl=bound, tmp_path=tmp_path)
    out = await _call(principal=_SERVICE, kb_scope="globex")
    assert out["success"] is True and out["count"] == 1


@pytest.mark.asyncio
async def test_acl_update_warns_about_unbound_service_identity(monkeypatch, tmp_path):
    path = tmp_path / ".kb-acl.json"
    monkeypatch.setattr(server, "_ACL_PATH", path)

    async def admin():
        return dict(_ADMIN)
    monkeypatch.setattr(server, "_mcp_principal", admin)
    out = json.loads(await server.kb_acl_update(
        enabled=True, tenants={"acme": {"label": "Acme", "roots": ["acme"]}},
        bindings={"username:alice": ["acme"]}))
    assert out["success"] is True and "role:service" in out["warnings"][0]
    out = json.loads(await server.kb_acl_update(
        bindings={"username:alice": ["acme"], "role:service": ["*"]}))
    assert "warnings" not in out


@pytest.mark.asyncio
async def test_acl_disabled_registry_keeps_platform_behaviour(monkeypatch, tmp_path):
    _install(monkeypatch, FakeClient({"tB-mlops": [_row("tB-mlops", "s.md", 0, 0.9)]}),
             acl={**_ACL, "enabled": False}, tmp_path=tmp_path)
    out = await _call(principal=_BOB, kb_scope="globex")
    assert out["success"] is True and out["count"] == 1
    assert out["scope"]["acl"]["enforced"] is False


@pytest.mark.asyncio
async def test_acl_management_requires_admin_and_validates(monkeypatch, tmp_path):
    path = tmp_path / ".kb-acl.json"
    monkeypatch.setattr(server, "_ACL_PATH", path)

    async def anon():
        return dict(server._ANON)
    monkeypatch.setattr(server, "_mcp_principal", anon)
    denied = json.loads(await server.kb_acl_update(enabled=True))
    assert denied["status"] == 403 and denied["error"] == "acl_admin_required"

    async def service():
        return dict(_SERVICE)
    monkeypatch.setattr(server, "_mcp_principal", service)
    bad = json.loads(await server.kb_acl_update(
        tenants={"x": {"label": "X", "roots": []}}, bindings={"username:a": ["nope"]}))
    assert bad["status"] == 400 and "invalid_acl_registry" in bad["error"]
    assert not path.exists()

    ok = json.loads(await server.kb_acl_update(
        enabled=True, tenants={"acme": {"label": "Acme", "roots": ["acme"]}},
        bindings={"username:alice": ["acme"]}))
    assert ok["success"] is True and ok["acl"]["enabled"] is True
    assert path.exists()
    listed = json.loads(await server.kb_acl_list())
    assert listed["acl"]["tenants"]["acme"]["roots"] == ["acme"]
    assert listed["service_principal"]["role"] == "service"


def test_acl_validate_rejects_malformed_bindings():
    reg = {"tenants": {"a": {"roots": ["x"]}}, "bindings": {"whoever": ["a"]}}
    assert "binding key" in server._acl_validate(reg)
    reg = {"tenants": {"a": {"roots": []}}, "bindings": {"default": ["a"]}}
    assert "roots list" in server._acl_validate(reg)
    reg = {"tenants": {"a": {"roots": ["x"]}}, "bindings": {"default": ["a", "*"]}}
    assert server._acl_validate(reg) is None


# ── query-only scope discovery ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_discovery_auto_confines_search_to_best_subtree(arena):
    out = await _call(kb_scope="", scope_discovery="auto")
    disc = out["scope"]["discovery"]
    assert disc["mode"] == "auto" and disc["fallback"] is None
    assert disc["selected_ids"] == ["tA-escrow"]
    assert disc["searched_kb_count"] == 1
    assert disc["kb_candidates"][0]["kb_id"] == "tA-escrow"
    assert disc["kb_candidates"][0]["selected"] is True
    assert disc["signals"]["content"]["max"] == 0.8
    content_kbs = {kb for lane, kb in arena.calls if lane in ("two_stage", "vector")}
    # content is probed only inside the catalogue shortlist, never platform-wide
    assert "" not in content_kbs
    assert "tA-escrow" in content_kbs and "tB-mlops" in content_kbs
    assert disc["probed"] and "tA-escrow" in disc["probed"]
    assert all(r["kb_id"] == "tA-escrow" for r in out["results"])
    assert out["fusion"].endswith("-discovery-auto")
    assert out["scope"]["descendant_ids"] == ["tA-escrow"]


@pytest.mark.asyncio
async def test_discovery_default_is_catalogue_only_meta(arena):
    """Calibrated default (dev half, 2026-12-19): 'meta' — same accuracy as
    'auto' on the arena at half the latency and without probing any content."""
    out = await _call(kb_scope="")  # no scope_discovery argument at all
    disc = out["scope"]["discovery"]
    assert disc["mode"] == "meta" and disc["probed"] == []
    assert disc["selected_ids"] == ["tA-escrow"]
    content_kbs = {kb for lane, kb in arena.calls if lane in ("two_stage", "vector")}
    assert content_kbs == {"tA-escrow"}


@pytest.mark.asyncio
async def test_discovery_meta_skips_content_probe(arena):
    out = await _call(kb_scope="", scope_discovery="meta")
    disc = out["scope"]["discovery"]
    assert disc["selected_ids"] == ["tA-escrow"]
    assert disc["probed"] == []
    content_kbs = {kb for lane, kb in arena.calls if lane in ("two_stage", "vector")}
    assert content_kbs == {"tA-escrow"}
    assert disc["signals"]["content"]["kbs"] == 0


@pytest.mark.asyncio
async def test_discovery_off_is_legacy_platform_search(arena):
    out = await _call(kb_scope="", scope_discovery="off")
    assert out["scope"]["discovery"] is None
    assert ("vector", "") in arena.calls
    assert {r["kb_id"] for r in out["results"]} == {"tA-escrow", "tB-mlops"}


@pytest.mark.asyncio
async def test_discovery_falls_back_to_platform_without_signals(monkeypatch, tmp_path):
    _install(monkeypatch, FakeClient(embed_on=False), tmp_path=tmp_path)
    out = await _call(query="zzz qqq xxx", kb_scope="", scope_discovery="auto")
    disc = out["scope"]["discovery"]
    assert disc["fallback"] == "platform" and disc["selected_ids"] == []
    assert out["retrieval"]["degraded"] is True


# ── adaptive gate / answerability / rerank ────────────────────────────────────


@pytest.mark.asyncio
async def test_adaptive_gate_flags_uniform_weak_pool(monkeypatch, tmp_path):
    _install(monkeypatch, FakeClient({"tA-escrow": [
        _row("tA-escrow", "a.md", i, s, "escrow release window for the acme contract")
        for i, s in enumerate([0.60, 0.59, 0.58, 0.57, 0.40])
    ]}), tmp_path=tmp_path)
    fixed = await _call(gate_mode="fixed", result_relative_cutoff=0.60, result_min_score=0.48)
    assert fixed["count"] == 4 and fixed["retrieval"]["content_gate"]["low_confidence"] is False
    adaptive = await _call(gate_mode="adaptive", result_relative_cutoff=0.60, result_min_score=0.48)
    gate = adaptive["retrieval"]["content_gate"]
    assert gate["mode"] == "adaptive"
    assert adaptive["count"] == 1 and gate["low_confidence"] is True
    assert adaptive["abstain_recommended"] is True
    assert gate["adaptive"]["abs_floor"] == 0.62 and gate["adaptive"]["z_top"] < 3
    assert gate["pool"]["median"] == 0.58


@pytest.mark.asyncio
async def test_adaptive_gate_keeps_clear_evidence(monkeypatch, tmp_path):
    _install(monkeypatch, FakeClient({"tA-escrow": [
        _row("tA-escrow", "a.md", i, s, "escrow release window for the acme contract")
        for i, s in enumerate([0.85, 0.60, 0.58, 0.57, 0.56])
    ]}), tmp_path=tmp_path)
    out = await _call(gate_mode="adaptive", result_relative_cutoff=0.60, result_min_score=0.0)
    gate = out["retrieval"]["content_gate"]
    assert out["count"] == 1 and out["results"][0]["score"] == 0.85
    assert gate["adaptive"]["z_top"] > 3 and gate["low_confidence"] is False


_Q = "How many days is the escrow release window for the Acme contract?"
_WITH_NUMBER = (_Q + " The escrow release window is 30 days after milestone sign-off.")
_NO_NUMBER = (_Q + " Escrow release windows are defined in the contract schedule for each party.")


@pytest.mark.asyncio
async def test_answerability_promotes_chunk_with_answer_type(monkeypatch, tmp_path):
    _install(monkeypatch, FakeClient({"tA-escrow": [
        _row("tA-escrow", "alpha.md", 0, 0.70, _NO_NUMBER),
        _row("tA-escrow", "zeta.md", 0, 0.70, _WITH_NUMBER),
    ]}), tmp_path=tmp_path)
    off = await _call(query=_Q, answerability_weight=0.0)
    assert off["results"][0]["doc_path"].endswith("alpha.md")
    a = {r["doc_path"].rsplit("/", 1)[-1]: r for r in off["results"]}
    assert a["zeta.md"]["answerability"] > a["alpha.md"]["answerability"]
    assert a["zeta.md"]["answer_type_match"] is True and a["alpha.md"]["answer_type_match"] is False
    assert off["retrieval"]["answerability"]["question_type"] == "quantity"
    on = await _call(query=_Q, answerability_weight=0.05)
    assert on["results"][0]["doc_path"].endswith("zeta.md")


def test_specific_terms_and_pool_stats():
    assert "30" in server._ghr_specific_terms("release within 30 days for Acme")
    assert "escrow" in server._ghr_specific_terms("Escrow release window")
    assert "the" not in server._ghr_specific_terms("the escrow")
    assert server._ghr_specific_terms("合同的托管期限") >= {"合同", "托管", "期限"}
    assert "管的" not in server._ghr_specific_terms("合同的托管期限")
    stats = server._ghr_pool_stats([0.1, 0.2, 0.3, 0.4])
    assert stats["n"] == 4 and stats["median"] == 0.25 and stats["min"] == 0.1
    score, qtype, ok = server._ghr_answerability("When was it released?", "released on 2024-05-01", 0.0)
    assert qtype == "time" and ok is True and score > 0.5
    assert server._ghr_answerability("Describe the system.", "anything", 0.0)[1] is None


@pytest.mark.asyncio
async def test_rerank_reorders_and_drops_below_threshold(monkeypatch, tmp_path):
    client = _install(monkeypatch, FakeClient({"tA-escrow": [
        _row("tA-escrow", "a.md", i, s) for i, s in enumerate([0.80, 0.70, 0.60])
    ]}), tmp_path=tmp_path)
    client.rerank_scores = [0.10, 0.90, 0.50]
    out = await _call(rerank=True)
    assert [r["chunk_index"] for r in out["results"]] == [1, 2, 0]
    assert out["results"][0]["rerank_score"] == 0.9
    assert out["retrieval"]["rerank"]["applied"] is True and out["retrieval"]["rerank"]["dropped"] == 0
    assert out["fusion"].endswith("-rerank")
    cut = await _call(rerank=True, rerank_min_score=0.3)
    assert [r["chunk_index"] for r in cut["results"]] == [1, 2]
    assert cut["retrieval"]["rerank"]["dropped"] == 1


@pytest.mark.asyncio
async def test_rerank_failure_keeps_original_order(monkeypatch, tmp_path):
    client = _install(monkeypatch, FakeClient({"tA-escrow": [
        _row("tA-escrow", "a.md", i, s) for i, s in enumerate([0.80, 0.70, 0.60])
    ]}), tmp_path=tmp_path)
    client.rerank_error = "reranker_unavailable"
    out = await _call(rerank=True)
    assert [r["chunk_index"] for r in out["results"]] == [0, 1, 2]
    assert out["retrieval"]["rerank"]["applied"] is False
    assert out["retrieval"]["rerank"]["error"] == "reranker_unavailable"
    assert not out["fusion"].endswith("-rerank")


# ── parameter validation ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_invalid_v24_parameters_rejected(arena):
    for bad in ({"scope_discovery": "everywhere"}, {"gate_mode": "magic"},
                {"discovery_top_k": 0}, {"answerability_weight": 0.5},
                {"adaptive_k": math.inf}, {"rerank_min_score": -1.0}):
        out = await _call(**bad)
        assert out["success"] is False and out["status"] == 400, bad
    assert arena.calls == []


# ── R10/P-07: answerability floor ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_answerability_floor_flags_ungrounded_top_chunk(monkeypatch, tmp_path):
    """A top chunk with zero lexical grounding in the query (answerability 0)
    is an embedding neighbour only: low confidence + abstain even when the
    cosine score clears the threshold (off-topic query on a real KB)."""
    _install(monkeypatch, FakeClient({"tA-escrow": [
        _row("tA-escrow", "off-topic.md", 0, 0.85, "quantum chromodynamics gluon confinement")
    ]}), tmp_path=tmp_path)
    out = await _call()
    gate = out["retrieval"]["content_gate"]
    assert out["count"] == 1
    assert gate["answerability_top"] < 0.05
    assert gate["low_confidence"] is True
    assert gate["answerability_floor"] == 0.05
    assert "answerability_below_floor" in gate["low_confidence_reasons"]
    assert out["abstain_recommended"] is True
    assert out["confidence"]["level"] == "low"


@pytest.mark.asyncio
async def test_answerability_floor_clears_grounded_top_chunk(monkeypatch, tmp_path):
    _install(monkeypatch, FakeClient({"tA-escrow": [
        _row("tA-escrow", "grounded.md", 0, 0.85,
             "The escrow release window for the Acme contract is 30 days.")
    ]}), tmp_path=tmp_path)
    out = await _call()
    gate = out["retrieval"]["content_gate"]
    assert gate["answerability_top"] >= 0.05
    assert "answerability_below_floor" not in gate["low_confidence_reasons"]
    assert gate["low_confidence"] is False
    assert out["abstain_recommended"] is False
