# Live ingest + retrieval round (2026-12-15)

Flow: `knowledgebase-ingest` A0–A9 via Web API / MCP helpers + `knowledgebase-hybrid` one-call search.

## Step 0 — stack preflight

- `python -X utf8 scripts/ensure_stack.py` → first run `STACK-NOT-READY` (`e2e_vector_search=False`).
- Cause: default vector probe `wait_budget_ms=5000` is too short for the cold Chroma client reopen
  (`vector_timeout`, "wait ended; synchronous vector work may continue").
- With `wait_budget_ms=120000` the same probe succeeded (score 0.61 results returned).
- Re-run `ensure_stack.py` → `STACK-READY` (backend, web, MCP, e2e vector search all true).
- Stored login token was expired → re-login via `POST /api/auth/login` with `storage/loop-auth.json`
  credentials, token written back to `storage/loop-auth.json`.

## Documents (3 real arXiv papers, not previously in any KB)

| file | title | arXiv | chars | parts |
|---|---|---|---|---|
| self-rag-2310.11511.pdf | Self-RAG: Learning to Retrieve, Generate, and Critique through Self-Reflection | 2310.11511 | 88,507 | 2 |
| crag-2401.15884.pdf | Corrective Retrieval Augmented Generation | 2401.15884 | 63,785 | 2 |
| adaptive-rag-2403.14403.pdf | Adaptive-RAG: Learning to Adapt Retrieval-Augmented Large Language Models through Question Complexity | 2403.14403 | 79,439 | 2 |

All 100 benchmark PDFs were already present in existing KBs; these three were absent.

## Ingest steps

- **A0 dedup** — `kb_find_duplicates` on target parent: 0 duplicates; content searches confirm the three
  papers are new.
- **A1 survey** — `kb_list` (54 KBs), `fs_get_tree`, tag vocabulary; chose sub-KB routing per A3d-B
  (3 docs share the RAG sub-domain → create a sub-KB).
- **A2 parse** — `parse_doc` ×3 (MinerU OCR; task ids 38a848312a14, ec9b25efe362, d23129acef1f).
  MCP client 300 s timeout fired while MinerU was still running; MinerU engine finished and wrote
  artifacts to `backend/output/<uuid>/`. A2-Q gate: clean headings/body, no OCR garbage.
- **A2.5 split gate** — all three > `max_chars` 60,000 → agent plans (source sha256, contiguous unit_ids,
  section-boundary descriptions, literal evidence) → `split_large_doc.py --agent-plan` →
  `strategy=agent_semantic planner=agent`, 6 parts, source markdown deleted.
- **A5 save** — `POST /api/parse/save-parsed-files` ×6 into sub-KB `计算机与人工智能-RAG`
  (`8c43af52-ebe4-46cb-ab13-5d4d71beacd7`), full markdown + 60 images copied.
- **A6 index** — `POST /api/search/reindex {kb_id, force:true}` → 6 docs, **566 chunks**, 5 relations, 0 errors;
  collection `kb_8c43af52-ebe4-46cb-ab13-5d4d71beacd7`.
- **A3b tags** — RAG + per-paper tags (`self-reflection` / `retrieval-augmented-generation`,
  `corrective-retrieval` / `retrieval-evaluation`, `adaptive-retrieval` / `query-complexity`); 0 dropped.
- **A6-V** — collection UUID correct, chunk_count 566, graph document node found for all 6 docs,
  C1 body readback OK, C8 disk↔tree-fs↔yaml 6/6, A3c-P description audit: 0 flagged.
- **A3c-R self-test** — keyword channel 3/3 top-1; vector channel self-rag 0.706, crag 0.62,
  adaptive-rag 0.635 top-1 (one parent-KB doc scored 0.636 on the adaptive query — see defect SCOPE-1).

## Defects observed during the round

1. **SCOPE-1 (real, reproduced live)** — `kb_search_vector`, `kb_hybrid_search` with `kb_id=<sub-KB>`
   also search the parent KB's collection. Root cause: in
   `backend/app/services/vector_service.py::_resolve_hierarchical_collections`, the
   `any(kid == self._canonical_kb_id(c.name[3:]).split('-')[0] ...)` guard compares a full UUID
   against the first 8 hex characters (never equal), so the "already resolved" check never fires and the
   ancestor-collection fallback adds the nearest ancestor KB collection
   (`kb_b1199132-...`, 7759 chunks) to every sub-KB query.
   Evidence: `_resolve_hierarchical_collections("8c43af52...")` →
   `['kb_8c43af52-...', 'kb_b1199132-...']`; hybrid search with `kb_scope=<sub-KB>` returned parent
   docs (`large-language-models__2502.00306`, `2402.12317`) in `cut.kept`.
2. **CONTAINER-1 (from this round's own curl misuse, repaired)** — creating the sub-KB with a
   GBK-encoded shell body produced a mojibake folder name; the `PUT /api/kb/update` rename fixed the
   folder/tree-fs/yaml but left the parent yaml's sub-KB container entry name/path as mojibake
   (`updateFolder` only syncs the description). Repaired the two lines in
   `storage/tree-file-system/计算机与人工智能/.knowledge-base.yml`; API now shows `计算机与人工智能-RAG`.
3. **ENSURE-1** — `ensure_stack.py` default 5 s vector wait budget fails on a cold Chroma client edge case;
   a longer wait budget (120 s) succeeds.

## Hybrid search results (kb_hybrid_search, kb_scope = RAG sub-KB)

- Self-RAG question → vector_docs 3, catalog_docs 6, merged 6, judge real_engine=true (batch 1,
  32 scored, 0 errors), kept 3: self-rag p1 0.9042, self-rag p2 0.8572, crag p2 0.8147.
- CRAG question → vector_docs 6, catalog_docs 6, merged 8, judge real_engine=true (2 batches, 50 scored),
  kept 4 incl. two parent-KB docs (SCOPE-1), crag p1 0.9228.
- Adaptive-RAG question → vector_docs 4, catalog_docs 6, kept 4: self-rag p1 0.9505,
  adaptive-rag p1 0.9446, crag p1 0.9298, adaptive-rag p2 0.8523.

## Synthesized answers (from cut.kept + reads, per knowledgebase-hybrid)

### Q1 Self-RAG
- **Answer**: Self-RAG trains a single LM to emit special *reflection tokens* (Retrieve, IsREL, IsSUP, IsUSE)
  that decide on demand when to retrieve passages, critique each retrieved passage and its own generation,
  and rate usefulness; the tokens make the model controllable at inference time. (self-rag part 1, score 0.9042;
  judge real_engine=true, 32 spans scored, 0 errors.)
- **Citations**: `self-rag-2310.11511 (part 1 of 2).md` (lane: both, score 0.9042); `self-rag-2310.11511
  (part 2 of 2).md` (lane: catalog+vector, 0.8572).
- **Confidence**: High (evidence pack contains the abstract passage verbatim).

### Q2 CRAG
- **Answer**: CRAG adds a lightweight retrieval *evaluator* that assesses the quality of retrieved documents
  for a query, returns a confidence degree, and triggers one of three actions — Knowledge Refinement,
  Web Search, or decomposition — to correct the retrieved knowledge before generation. (crag part 1, 0.9228.)
- **Citations**: `crag-2401.15884 (part 1 of 2).md` (0.9228); kept list also contained two parent-KB docs
  from `kb_b1199132-…` (SCOPE-1 leak) — reported as Blind Spots, not cited.
- **Confidence**: High for the CRAG description.

### Q3 Adaptive-RAG
- **Answer**: Adaptive-RAG trains a smaller LM classifier that predicts the complexity level of an incoming
  query (three levels) and routes the query to the matching retrieval-augmented strategy; its selection
  process is operationalized by that classifier with automatically collected labels. (adaptive-rag part 1,
  0.9446; self-rag part 1 also kept at 0.9505 as an adjacent-topic hit.)
- **Citations**: `adaptive-rag-2403.14403 (part 1 of 2).md` (0.9446); `adaptive-rag-2403.14403 (part 2 of 2).md`
  (0.8523). Note the #1 kept doc was self-rag part 1 (0.9505) — a cross-document anchor on the shared
  "retrieval strategy" wording, reported as Blind Spot.
- **Confidence**: Medium-High (classifier evidence is in adaptive-rag part 1).

## What this says about the paper's experiment

The SCOPE-1 leak requires the parent KB to have its own vector collection with chunks. In the
experiment fixture (`experiments/retrieval/ingestion.json`) the two parents (`p17`, `p42`) hold
**0 documents** each — only the six leaf collections (`c63,c20,c85,c37,c54,c91`, 4 docs each) have chunks.
So the ancestor-collection fallback would find `_safe_get_collection(parent)` = None (no collection was
ever created for the empty parent) and add nothing → the paper's leaf-scoped retrieval is NOT contaminated
by SCOPE-1. The live failure only appears where a parent KB has its own populated collection (our
`计算机与人工智能` parent: 7,759 chunks), which is exactly what happened in this ingester round.
