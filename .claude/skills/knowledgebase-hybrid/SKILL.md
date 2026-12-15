---
name: knowledgebase-hybrid
description: "Hybrid and guarded hierarchical retrieval over kb-mcp. kb_hybrid_search runs the dual-lane merge server-side (vector wide-net + every-shelf catalog) and now defaults to enable_judge=false (no Laya gate: deterministic lane-merge order + top reads; enable_judge=true keeps the legacy Laya gate for comparison). kb_hier_search resolves a KB scope hierarchy, adds a catalogue-route focus, retrieves full chunk evidence through two-stage + vector lanes with RRF provenance, escalates once to parent/global when weak, and returns chunk text for verbatim citation (no Laya). Use for 混合检索, hybrid retrieval, dual-lane retrieval, 层级检索, 目录优先, catalogue-first, vector and catalog."
---
> **2026-12-15 retrieval-policy update (runs r2–r7).** The Laya 0.5 admission gate
> reduced gold coverage and answer accuracy (6/6 recorded replicates; live A/B
> hybrid 11→13/13 when removed, librarian equal exact with higher quality and fewer
> calls). The default hot path is no-Laya: `kb_hier_search` (scope-aware chunk
> evidence + guarded escalation) or `kb_search_two_stage`; `kb_hybrid_search`
> defaults to `enable_judge=false`. Treat `kb_laya_judge` as an optional diagnostic,
> never a mandatory gate or ranker.

## ⭐ Related Skills

- **Vector + Jev-gate lane** → `skill://knowledgebase-search` — fast semantic proposal + engine verify gate
- **Complete-recall lane** → `skill://knowledgebase-librarian` — catalog/read/Jev, exhaustive navigation
- Document ingest → `skill://knowledgebase-ingest` — produces the descriptions the catalog lane relies on

## The default path: one call (measured 2026-10-07)

**`kb_hybrid_search(query, kb_scope="", candidate_cap=12)` (default `enable_judge=false`) runs server-side: dual-lane fetch → merge+cap → deterministic lane-merge cut → top reads; no Laya gate.** For scope-aware chunk-level evidence with full chunk text, RRF provenance and parent/global escalation use **`kb_hier_search(query, kb_scope=..., candidate_cap=12)`** — it returns full chunks (`doc_path`, `chunk_index`, `sources`, `rrf`) for verbatim citation and never calls Laya. The calling agent's ONLY jobs:

1. Call `kb_hier_search` (preferred for chunk evidence) or `kb_hybrid_search` once with the (bilingual-cleaned) query.
2. Synthesize the user-facing answer from the returned chunks / `cut.kept` + `reads` — cite `doc_path` (+ `chunk_index` when present) and quote verbatim.
3. Report: `merge`/`retrieval` counts (`pre_filtered`, lanes, scope fallback, errors), `cut` (kept/dropped), plus `Confidence` and `Blind Spots` (zero kept = honest not-found).

Do NOT re-implement the lanes with kb_search_vector / kb_get_documents / kb_laya_judge calls — that is the slow exploration path below, kept for debugging and for harnesses without the orchestration tool.

```
S0  查询整容    extract subject × attribute × constraints; write bilingual keywords
                (descriptions and the query often live in different languages)
S1  向量车道    kb_search_vector(top_k=30, threshold=0.35, balance_kbs=true)
                → hard threshold → dedup by (kb_id, doc_path) → 候选 A
                refs only — do NOT read content yet
S2  内容车道    kb_list → select shelves → kb_search(词法预扫描, 机侧) →
                kb_get_documents(view="groups") → kb_get_documents(group=<选中组>,
                page=k) 分页读描述（服务端预算门 ~28K chars/页; 超大书架返回被切成
                truncated="budget_guard"+has_more — 跟页至 false; 全覆盖召回交给
                enumerate_scan 机侧, 不灌 agent 上下文）→ description-overlap
                ranking (+ L3 trust check) → 重叠命中记录为引用（不整读正文）→
                候选 B（refs）
S3  去重合并    merge A ∪ B keyed on (kb_id, normalized doc_path)
                lane = both | vector | catalog; a both-doc is kept ONCE
                (catalog content + vector score); vector-only docs have no content yet
S4  GATE (OPTIONAL)  default enable_judge=false: keep lane-merged candidates in
                deterministic rank order (both-lane → vector top8 → catalog top4).
                Only for legacy comparison: enable_judge=true runs kb_laya_judge
                admission at 0.5 (measured harmful: lowers coverage/accuracy).
S5  证据包      cut.kept + reads (document heads ≤2000 chars), or for full chunks
                use kb_hier_search → kb_doc_read a kept doc only to verify a quote
S6  增强回答    synthesize with citations: doc_path (+ chunk_index) + verbatim quote;
                zero kept docs = honest engine-level not-found
```

- **Cross-domain anchor guard** is built in: docs sharing zero keyword tokens with the query cannot set the cut anchor (measured: lithium docs scored 0.919 on a PV question and used to cut the relevant POE). Off-domain docs may still survive on absolute score — name them in Blind Spots and do not cite them.
- **Default `enable_judge=false`** is the production path: deterministic lane merge without a passage gate; verify the quote from the returned reads/chunks yourself.
- **Legacy `enable_judge=true`**: Laya judge errors are fail-closed; report them, never implicit pass. Do not enable it for normal answering.

## Exploration path (debug / no orchestration tool)

The original phase spine survives for manual tracing — vector lane `kb_search_vector(top_k=30, threshold=0.35, balance_kbs=true)`; catalog lane `kb_list` → `kb_get_documents(lightweight)` per shelf with description-overlap ranking; merge on `(kb_id, doc_path)`; `kb_laya_judge(criterion=evidence, threshold=0.5)` refs ≤6/batch, ≤2 in flight; doc cut best−0.10 + top-5 floor; `kb_doc_read` top kept docs. All constraints from the NEVER list below still apply to this path.

## ⚠️ NEVER list

| ❌ Don't | Why | ✅ Do instead |
|---|---|---|
| Wrap retrieval in bash/eval/curl or maintenance scripts | Off-contract transport; measured 27-min stall | MCP tools via the harness mechanism only |
| Re-run the manual lanes when `kb_hybrid_search` is available | 8 LLM turns ≈ 480s vs one 20s call | One orchestrated call |
| Hide `pre_filtered` / dropped docs | Pre-filter is not a verdict | Report counts in Blind Spots |
| Dedup on `doc_path` alone | Same path can exist in two KBs | Key on `(kb_id, doc_path)` |
| Answer from unread text or invent a citation | Silent fabrication is unacceptable | Cite from `kb_hier_search` chunks or `cut.kept`/`reads`, quote verbatim; zero kept = honest not-found |
| Cite off-domain high-scorers without a caveat | Cross-domain inflation is real | Name them in Blind Spots |

## Quick rule reference

1. **One call**: `kb_hier_search(query, kb_scope?, candidate_cap=12)` for chunk evidence, or `kb_hybrid_search` (default no Laya gate) → synthesize from returned chunks / `cut.kept` + `reads`
2. **Citations**: doc_path (+ chunk_index) + verbatim quote; chunks/reads are the evidence
3. **pre_filtered and dropped are reported**, never silent
4. **Zero kept = honest engine-level not-found** — never fabricate
5. Manual lane spine = exploration/debug only; `enable_judge=true` = legacy comparison only
