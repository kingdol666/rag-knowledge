---
name: knowledgebase-hybrid
description: "Hybrid and guarded hierarchical retrieval over kb-mcp. kb_hier_search resolves a KB scope subtree, routes candidate documents through catalogue metadata (soft focus), retrieves full chunk evidence via two-stage + vector + catalogue-route lanes with RRF provenance, and escalates to parent/global when weak. kb_hybrid_search runs the dual-lane vector+catalog merge server-side with deterministic lane-order cut and top reads (no passage gate). Use for 混合检索, hybrid retrieval, dual-lane retrieval, 层级检索, 目录优先, catalogue-first, vector and catalog."
---

## Retrieval policy (2026-12-15)

> The Laya/Jev evidence gate has been **removed** from the system: it lowered gold
> coverage and answer accuracy in every recorded replicate and in the live A/B
> (hybrid 11→13/13 without it; two_stage 13/13, fastest). There is no
> `kb_laya_judge` tool and no passage-level gate. Evidence is chunk-level and
> verified by verbatim citation to the returned chunk text.

## Default path — one call

**Preferred: `kb_hier_search(query, kb_scope="", candidate_cap=12)`**
- Scope-aware: resolves `kb_scope` (UUID/path/name) and all descendant sub-KBs.
- Route cards: document name + description + tags + KB/shelf ancestor descriptions,
  fused with the backend metadata keyword scan; top documents form a soft focus
  set (never an exclusion set).
- Chunk evidence lanes: `two_stage_search` (BM25+graph coarse docs → vector fine
  chunks), scope-wide `vector_search`, and a `vector_search(doc_paths=route_docs)`;
  chunks merged with RRF and returned with `doc_path`, `chunk_index`, `doc_name`,
  `content`, `score`, `rrf`, `sources`.
- Guarded escalation: if the scoped result is empty or its best chunk score is
  below 0.45, retrieval repeats once on the parent KB, then globally; every detour
  is recorded in `scope_fallback`.
- No Laya call and no document-head truncation.

**Alternative: `kb_hybrid_search(query, kb_scope="", candidate_cap=12, read_top=5)`**
- Dual-lane fetch: vector wide-net + every-shelf catalog; merge on
  `(kb_id, doc_path)`; deterministic lane-order cut (both-lane docs first, then
  vector top8, then catalog top4); top reads (`≤2000` chars each) returned in
  `cut.kept` + `reads`. No passage-level gate.

## Answer contract

1. Synthesize ONLY from returned chunks / `cut.kept` + `reads`.
2. Cite `doc_path` (+ `chunk_index` / `doc_name` when present); quote key
   numbers/sentences verbatim.
3. Report `retrieval` / `merge` / `cut` counts, `scope_fallback`, `confidence`,
   and blind spots. Zero results = honest not-found; never fabricate.
4. For complete-recall or literal-enumeration requests, use the catalogue ladder
   (`kb_list` → `kb_get_documents` → `kb_doc_read`; `enumerate_scan.py` for
   literal mentions) or `kb_hier_search` with the appropriate scope.

## Never

| Don't | Do instead |
|---|---|
| Call the removed `kb_laya_judge` or re-add an evidence gate | Use `kb_hier_search` / `kb_search_two_stage` / `kb_doc_read` and cite chunks |
| Answer from unread text or invent citations | Quote verbatim from returned chunks, cite `doc_path` + `chunk_index` |
| Hide `pre_filtered` / dropped documents | Report counts and blind spots |
| Treat catalogue routing as a hard exclusion | `kb_hier_search` route is soft; it always searches the scope plus escalation |
| Load oversized catalogs into context | Use `kb_list` → descriptions / `view="groups"` / paging |
