"""Unit tests for GHR v2.3 governed scope / source budget / content gate."""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

_MCP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_MCP_ROOT))
import server  # noqa: E402


def _doc(name: str, path: str = "") -> dict:
    return {"name": name, "path": path or f"leaf/{name}", "description": name, "tags": []}


class FakeClient:
    def __init__(self, rows_by_kb: dict[str, list[dict]] | None = None):
        self.rows_by_kb = rows_by_kb or {}
        self.calls: list[tuple[str, str]] = []
        self.kbs = [
            {"kbId": "root1", "name": "root", "path": "root", "parentId": None,
             "description": "root"},
            {"kbId": "leaf1", "name": "leaf1", "path": "root/leaf1", "parentId": "root1",
             "description": "leaf1"},
            {"kbId": "leaf2", "name": "leaf2", "path": "root/leaf2", "parentId": "root1",
             "description": "leaf2"},
        ]

    async def kb_list(self):
        return {"success": True, "knowledgeBases": list(self.kbs)}

    async def fs_get_tree(self):
        return {"success": True, "tree": []}

    async def kb_get_documents(self, kid: str):
        # Document metadata is advisory; return the distinct names in the fake rows.
        names = []
        for r in self.rows_by_kb.get(kid, []):
            n = str(r.get("doc_path") or "doc.md").rsplit("/", 1)[-1]
            if n not in names:
                names.append(n)
        return {"success": True, "documents": [_doc(n) for n in names]}

    async def kb_search(self, query, top_k=10, kb_id=""):
        return {"success": True, "hits": []}

    async def two_stage_search(self, query, kb_id="", **kwargs):
        self.calls.append(("two_stage", kb_id))
        return {"success": True, "stage2": {"results": list(self.rows_by_kb.get(kb_id, []))}}

    async def vector_search(self, query, kb_id="", **kwargs):
        self.calls.append(("vector", kb_id))
        return {"success": True, "results": []}


def _row(kb_id: str, doc: str, idx: int, score: float) -> dict:
    return {
        "kb_id": kb_id, "doc_path": f"{kb_id}/{doc}", "chunk_index": idx,
        "score": score, "content": f"{doc} chunk {idx}", "score_source": "vector",
    }


@pytest.fixture
def fake(monkeypatch):
    client = FakeClient({
        "leaf1": [
            _row("leaf1", "primary.md", 0, 0.40),
            _row("leaf1", "primary.md", 1, 0.38),
        ],
        # Parent/root has a much stronger chunk. Strict scope must NOT see it.
        "root1": [_row("root1", "parent.md", 0, 0.90)],
    })
    monkeypatch.setattr(server, "_client", lambda: client)
    monkeypatch.setattr(server, "_kb_inactive_ids", lambda: set())
    return client


async def _call(**kwargs):
    args = {
        "query": "what is the answer", "kb_scope": "leaf1",
        "top_k": 12, "candidate_cap": 12, "stage1_top_k": 20, "stage2_top_k": 5,
        "score_threshold": 0.30, "route_top_docs": 5, "escalate_below": 0.45,
        "result_relative_cutoff": 0.0, "result_min_score": 0.0,
    }
    args.update(kwargs)
    return json.loads(await server.kb_hier_search(**args))


@pytest.mark.asyncio
async def test_default_strict_scope_never_escalates(fake):
    out = await _call()
    assert out["success"] is True
    assert out["scope"]["policy"] == "strict"
    assert out["scope"]["strict"] is True
    assert out["scope"]["escalation_allowed"] is False
    assert out["retrieval"]["fallback_steps"] == []
    assert out["retrieval"]["scope_fallback"] is None
    assert all(kb == "leaf1" for _lane, kb in fake.calls)
    assert all(r["doc_path"].startswith("leaf1/") for r in out["results"])


@pytest.mark.asyncio
async def test_guarded_policy_is_explicit_opt_in(fake):
    out = await _call(scope_policy="guarded")
    assert out["scope"]["policy"] == "guarded"
    assert out["scope"]["strict"] is False
    assert out["retrieval"]["fallback_steps"] == ["parent"]
    assert out["retrieval"]["scope_fallback"] == "parent"
    assert any(kb == "root1" for _lane, kb in fake.calls)
    assert any(r["doc_path"].startswith("root1/") for r in out["results"])


@pytest.mark.asyncio
async def test_legacy_enable_escalation_true_still_works(fake):
    out = await _call(enable_escalation=True)
    assert out["scope"]["policy"] == "guarded"
    assert out["retrieval"]["fallback_steps"] == ["parent"]


@pytest.mark.asyncio
async def test_secondary_source_doc_hard_cap(monkeypatch):
    rows = [_row("leaf1", "primary.md", 0, 0.80)]
    rows += [_row("leaf1", "decoy.md", i, 0.70 - i * 0.005) for i in range(8)]
    client = FakeClient({"leaf1": rows})
    monkeypatch.setattr(server, "_client", lambda: client)
    monkeypatch.setattr(server, "_kb_inactive_ids", lambda: set())
    out = await _call(secondary_doc_chunk_cap=2, result_relative_cutoff=0.60,
                      result_min_score=0.48)
    by_doc = {}
    for r in out["results"]:
        d = r["doc_path"].rsplit("/", 1)[-1]
        by_doc[d] = by_doc.get(d, 0) + 1
    assert by_doc.get("primary.md") == 1
    assert by_doc.get("decoy.md", 0) <= 2
    assert all(s["chunks"] <= 2 for s in out["retrieval"]["diversity"]["secondary_sources"])


@pytest.mark.asyncio
async def test_absolute_gate_and_low_confidence(monkeypatch):
    rows = [
        _row("leaf1", "primary.md", 0, 0.80),
        _row("leaf1", "primary.md", 1, 0.50),
        _row("leaf1", "primary.md", 2, 0.40),
    ]
    client = FakeClient({"leaf1": rows})
    monkeypatch.setattr(server, "_client", lambda: client)
    monkeypatch.setattr(server, "_kb_inactive_ids", lambda: set())
    out = await _call(result_relative_cutoff=0.0, result_min_score=0.48,
                      confidence_threshold=0.50)
    assert [round(r["score"], 2) for r in out["results"]] == [0.80, 0.50]
    gate = out["retrieval"]["content_gate"]
    assert gate["candidates"] == 3 and gate["kept"] == 2 and gate["dropped"] == 1
    assert gate["low_confidence"] is False
    assert out["abstain_recommended"] is False
    assert out["confidence"]["level"] == "high"


@pytest.mark.asyncio
async def test_weak_top_preserves_one_chunk_and_recommends_abstain(monkeypatch):
    rows = [_row("leaf1", "primary.md", 0, 0.40),
            _row("leaf1", "primary.md", 1, 0.20)]
    client = FakeClient({"leaf1": rows})
    monkeypatch.setattr(server, "_client", lambda: client)
    monkeypatch.setattr(server, "_kb_inactive_ids", lambda: set())
    out = await _call(result_relative_cutoff=0.60, result_min_score=0.48,
                      confidence_threshold=0.50)
    assert len(out["results"]) == 1
    assert out["results"][0]["score"] == 0.4
    assert out["retrieval"]["content_gate"]["low_confidence"] is True
    assert out["abstain_recommended"] is True
    assert out["confidence"]["level"] == "low"
    assert "do not answer from weak or out-of-scope chunks" in out["citation_contract"]


@pytest.mark.asyncio
async def test_invalid_policy_and_cap_rejected(fake):
    bad = await _call(scope_policy="loose")
    assert bad["success"] is False and bad["status"] == 400
    bad = await _call(secondary_doc_chunk_cap=0)
    assert bad["success"] is False and bad["status"] == 400
    bad = await _call(confidence_threshold=math.nan)
    assert bad["success"] is False and bad["status"] == 400
    assert fake.calls == []
