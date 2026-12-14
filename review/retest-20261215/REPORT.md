# Fix + Retest acceptance round (2026-12-15)

Follow-up to the 2026-12-15 live round. Three real defects were fixed in code,
then a full live acceptance was re-run through the Web API / MCP tool chain.

## Fixes applied

1. **SCOPE-1** — `backend/app/services/vector_service.py::_resolve_hierarchical_collections`
   - The "already resolved" guard compared a full UUID against
     `_canonical_kb_id(c.name[3:]).split('-')[0]` (first 8 hex chars) → never
     matched → every sub-KB scoped search also added the nearest ancestor
     collection (parent KB leak).
   - Fix: record the kid IDs that resolved in the first loop (`resolved_kids`)
     and skip the ancestor walk for them. Parent scope still resolves parent +
     children; a child without its own collection still falls back to the
     nearest ancestor collection.
   - Regression tests: `backend/tests/test_fix_regressions.py::TestSubKbScopeDoesNotLeakParentCollection`
     (3 cases: sub-with-own-collection excludes parent, parent includes both,
     child-without-collection falls back to ancestor). Full file 21/21 pass.
   - Live check: `kb_search_vector(kb_id=<sub-KB>)` now returns 10/10 hits from
     the sub-KB only; `kb_hybrid_search(kb_scope=<sub-KB>)` kept list contains
     sub-KB docs only; parent scope resolves both collections.

2. **ENSURE-1** — `scripts/ensure_stack.py`
   - Vector probe used the MCP default `wait_budget_ms=5000`; on a cold backend
     (Chroma reopen + embedding load) it reported `vector_timeout` and the
     script printed STACK-NOT-READY on a healthy stack.
   - Fix: probe with `wait_budget_ms=120000`, 3 attempts with a 5 s pause.
   - Verified live: after a backend restart the probe hit `vector_capacity_exhausted`
     twice while the BM25 prewarm ran, then succeeded and printed STACK-READY.

3. **CONTAINER-1** — `web/server/services/tree-file-system-service.ts::updateFolder`
   - A sub-KB rename updated the moved sub-KB's own YAML but never the parent
     KB's container entry (name/path stayed stale; kb_get_documents read the
     parent YAML and showed the old container).
   - Fix: when a knowledge-base folder's path changes, find the parent YAML
     entry with the old path, remove it and add it with the new name/path
     (description/metadata preserved).
   - Verified live: rename `计算机与人工智能-RAG` → `-test` → back updates the
     parent YAML container entry name+path both ways; disk/tree-fs/API agree.

4. **PARSE-1** — `kb-mcp/kb_client/client.py`
   - `PARSE_TIMEOUT` was 300 s; three arXiv PDFs hit `ReadTimeout` at 300 s while
     MinerU was still running (MinerU finished later, the MCP parse result was
     lost). Raised the default to 900 s (matches the benchmark ingestion scripts'
     wait ceiling); env override `MCP_PARSE_TIMEOUT` still works.

## Retest (live, through MCP + Web API)

Two fresh real arXiv papers not present in any KB:
- **HyDE** (arXiv 2212.10496) — 43,836 chars ≤ 60000 → no split.
- **RAPTOR** (arXiv 2401.18059) — 81,633 chars > 60000 → A2.5 split gate,
  agent plan (`strategy=agent_semantic planner=agent`), 2 parts.

Steps: `parse_doc` (MinerU OCR, both done in ~50 s) → A2-Q gate clean →
RAPTOR split gate (agent plan; an over-long description was rejected by the
script and fixed before re-running) → `save-parsed-files` ×3 into
`计算机与人工智能-RAG` → `reindex` → 9 docs / 878 chunks / 7 relations / 0 errors →
tags applied (0 dropped) → A6-V (stats + graph 9/9 found + C1 readback +
C8 disk/tree-fs/yaml 9/9 equal) → A3c-P audit 0 flagged →
A3c-R dual-channel self-test (keyword top-1 + vector top-1, scope clean).

Retrieval checks:
- **Hybrid** (`kb_hybrid_search`, kb_scope = sub-KB): HyDE question → kept 4
  (raptor p1 0.9403, self-rag p1 0.9063, hyde 0.8889, self-rag p2 0.8647);
  RAPTOR question → kept 2 (raptor p1 0.9717, raptor p2 0.9328); judge
  `real_engine=true`, 0 errors; kept docs all from the sub-KB.
- **Tiered / librarian** (L0 catalog → L0.5 leaf check → L1 shelf map + docs
  → L3 `kb_laya_judge` batched ≤6 → L4 `kb_doc_read`): RAPTOR question judged
  batch 1 (22/24 segments survived, docs_with_yes=2 → raptor p1+p2),
  batch 2 (0 survivors) → read raptor p1 verbatim (abstract).
- **Sub-KB scope isolation** confirmed on vector + hybrid + retrieve paths.

## Remaining noted items (not fixed)

- The 2026-12-15 first-round `kb_create` GBK mojibake was a shell/curl encoding
  artifact, not a system defect; the container-name sync gap it exposed is fixed
  (CONTAINER-1).
- `parse_doc` still returns MinerU `parse_method: None` in the MCP payload
  (not a failure — markdown + images are returned).

## Additional fixes from verification (2026-12-15, G005)

5. **ENSURE-1b** — `kb-mcp/server.py::kb_search_vector`
   - `wait_budget_ms` was forwarded to the backend, but the MCP client HTTP
     timeout stayed at the default 30 s (`HTTP_TIMEOUT`). Any wait budget above
     30 s (e.g. the 120 s probe in ensure_stack) still failed with
     "HTTP request timed out" and the backend kept working — a queued job then
     filled an admission slot, yielding `vector_capacity_exhausted` on the
     retries.
   - Fix: pass `timeout = max(HTTP_TIMEOUT, wait_budget_ms/1000 + 15)` to
     `client.vector_search`.

6. **BM25-WINDOW** — `config.yml`, `backend/app/services/keyword_index_service.py`,
   `backend/app/config.py`
   - `ingestion.large_doc.max_chars` had been raised to 60000 while
     `bm25_max_content_chars` stayed 32000 — breaking the code's own invariant
     (window must exceed max_chars, otherwise split parts are silently cut by
     the BM25 window). The two RAPTOR parts from this round (35,945 / 46,133
     chars) are both over 32K.
   - Fix: window raised to 65536 (constant, config and config property default).

7. **Test alignment**
   - `kb-mcp/tests/test_auto_index_receipts.py`: 6 calls to the now-async
     `_auto_index_saved` updated to `await` (the function became async in an
     uncommitted auto-index concurrency fix; tests were synchronous and
     silently stopped asserting).
   - `backend/tests/test_two_stage_performance.py::test_budgeted_vector_route_reports_capacity_degradation`
     updated to the fail-closed 503 contract (timeout/capacity must not be
     returned as success-with-empty-results).

## Test results after all fixes

- `backend/tests`: 471 passed, 1 skipped (82.7 s)
- `kb-mcp/tests` (pytest files): 52 passed; `tests/test_server.py`: 16/16 PASSED
- `scripts/tests/test_mcp_ensure.py`: 6 passed
- Live after final backend restart: STACK-READY; sub-KB vector search 10/10
  hits from the sub-KB only; parent scope resolves both collections.
