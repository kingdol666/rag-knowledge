"""R34-11 RAG-side bridge: opt-in same-scope two-stage fallback.

Contract (plan §5.3):
- Default policy abstain-only: GHR 200 zero-hit must NOT fall back to two-stage.
- Opt-in switch ``RAG_GHR_FALLBACK_SAME_SCOPE`` (default off): only when a
  non-empty ``kb_id`` is supplied, run two-stage strictly inside that same KB
  with ``balance_kbs=False`` and ``allow_scope_fallback=False``; no parent-KB
  widening, no cross-KB, no ACL/scope relaxation.
- 403 structured error surfaces directly; the legacy degrade lane must pass
  ``allow_scope_fallback=False`` and force ``balance_kbs=False`` when ``kb_id``
  is non-empty.
- Fallback results carry provenance ``fallback=two_stage_same_scope`` while the
  GHR abstain metadata is preserved.
"""
from __future__ import annotations

import asyncio
import os

import pytest

from app.services import hier_search_bridge as bridge


class FakeTwoStage:
    """Recording two-stage stand-in for hermetic bridge tests."""

    def __init__(self, results=None):
        self.calls: list[dict] = []
        self.results = results or [
            {"doc_path": "kb-1/note.md", "content": "evidence", "score": 0.82,
             "kb_id": "kb-1"}
        ]

    async def search_async(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "success": True,
            "results": self.results,
            "stage2": {"results": self.results},
            "count": len(self.results),
        }


def _install_fake(monkeypatch, fake):
    monkeypatch.setattr(bridge, "two_stage_search_service", fake)
    # Keep the HTTP seam explicit in these hermetic tests; the production
    # override detection is exercised by the existing dirty suite.
    monkeypatch.setattr(bridge, "_search_async_overridden", lambda: False)


def test_zero_hit_abstains_without_fallback_by_default(monkeypatch):
    os.environ.pop("RAG_GHR_FALLBACK_SAME_SCOPE", None)
    fake = FakeTwoStage()
    _install_fake(monkeypatch, fake)

    async def fake_post(_payload):
        return {
            "success": True,
            "results": [],
            "abstain_recommended": True,
            "scope": {"libraryName": "kb-1"},
            "confidence": {"level": "low"},
        }

    monkeypatch.setattr(bridge, "_post_ghr", fake_post)

    result = asyncio.run(bridge.search_stage2_like("q", kb_id="kb-1"))

    assert fake.calls == [], "default policy must abstain, not fall back to two-stage"
    assert result["success"] is True
    assert result["count"] == 0
    assert result["abstain_recommended"] is True
    assert result["scope"]["libraryName"] == "kb-1"


def test_opt_in_same_scope_fallback_stays_in_kb(monkeypatch):
    os.environ["RAG_GHR_FALLBACK_SAME_SCOPE"] = "1"
    fake = FakeTwoStage()
    _install_fake(monkeypatch, fake)

    async def fake_post(_payload):
        return {
            "success": True,
            "results": [],
            "abstain_recommended": True,
            "scope": {"libraryName": "kb-1"},
            "confidence": {"level": "low"},
        }

    monkeypatch.setattr(bridge, "_post_ghr", fake_post)

    result = asyncio.run(bridge.search_stage2_like("q", kb_id="kb-1"))

    assert len(fake.calls) == 1
    kwargs = fake.calls[0]
    assert kwargs["kb_id"] == "kb-1"
    assert kwargs["balance_kbs"] is False
    assert kwargs["allow_scope_fallback"] is False
    # Provenance tag + preserved GHR abstain metadata.
    assert result["fallback"] == "two_stage_same_scope"
    assert result["retrievalMode"] == "two_stage_same_scope"
    assert result["count"] == len(fake.results)
    assert result["scope"]["libraryName"] == "kb-1"
    assert result["abstain_recommended"] is True


def test_opt_in_without_kb_id_does_not_fallback(monkeypatch):
    os.environ["RAG_GHR_FALLBACK_SAME_SCOPE"] = "1"
    fake = FakeTwoStage()
    _install_fake(monkeypatch, fake)

    async def fake_post(_payload):
        return {"success": True, "results": [], "abstain_recommended": True}

    monkeypatch.setattr(bridge, "_post_ghr", fake_post)

    result = asyncio.run(bridge.search_stage2_like("q", kb_id=None))

    assert fake.calls == [], "no scope to constrain -> abstain only"
    assert result["count"] == 0


def test_403_does_not_fallback(monkeypatch):
    os.environ.pop("RAG_GHR_FALLBACK_SAME_SCOPE", None)
    fake = FakeTwoStage()
    _install_fake(monkeypatch, fake)

    async def fake_post(_payload):
        raise bridge._GHRForbidden(
            status=403, error="scope_forbidden",
            detail="requested scope is not allowed for this account",
            scope={"libraryName": "kb-1"})

    monkeypatch.setattr(bridge, "_post_ghr", fake_post)

    result = asyncio.run(bridge.search_stage2_like("q", kb_id="kb-1"))

    assert fake.calls == [], "403 must not fall back to the legacy lane"
    assert result["success"] is False
    assert result["status"] == 403
    assert result["error"] == "scope_forbidden"
    assert result["scope"]["libraryName"] == "kb-1"


def test_legacy_degrade_blocks_scope_fallback_and_balance(monkeypatch):
    os.environ.pop("RAG_GHR_FALLBACK_SAME_SCOPE", None)
    fake = FakeTwoStage()
    _install_fake(monkeypatch, fake)

    async def fake_post(_payload):
        return None  # GHR lane unavailable

    monkeypatch.setattr(bridge, "_post_ghr", fake_post)

    result = asyncio.run(
        bridge.search_stage2_like("q", kb_id="kb-1", balance_kbs=True))

    assert len(fake.calls) == 1
    kwargs = fake.calls[0]
    assert kwargs["allow_scope_fallback"] is False
    assert kwargs["balance_kbs"] is False, "non-empty kb_id forces balance off"
    assert result["count"] == len(fake.results)
