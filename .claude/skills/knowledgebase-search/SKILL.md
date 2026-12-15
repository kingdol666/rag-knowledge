---
name: knowledgebase-search
description: "HMRS/GHR retrieval for knowledge-base questions: rewrite the query, use kb_hier_search (scope-aware catalogue routing + chunk-level evidence + guarded parent/global escalation + verbatim citations) or kb_search_two_stage/kb_search_vector; answer only from returned chunk text; report honest blind spots or an honest not-found. Use for search, find, query, retrieve, Q&A, cross-KB, 搜索, 检索, 查询, 问答, 全库搜索, 跨知识库, or any request asking what the knowledge base contains."
---

## Step 0 — 栈连接硬约束（先于一切作业步骤，强制）

1. 运行 `python -X utf8 scripts/ensure_stack.py`（工作目录 = 仓库根）。退出码 0 且输出 `STACK-READY` 才允许继续；否则立即终止并如实报告栈不可达。
2. MCP 工具通过当前 harness 暴露的 `kb_*` 工具调用（脚本传输用 `scripts/mcp_call.py`）。不得绕过 MCP 直连 backend/web，不得自行读取 token。

## Retrieval policy (2026-12-15)

- **No evidence gate**: the Laya/Jev admission gate has been removed from the system (it lowered gold coverage and accuracy on every recorded replicate and in the live A/B). Do not expect or call `kb_laya_judge`.
- **Catalogue-first / chunk-level**: hierarchy is a soft routing prior and scope, never a hard filter. Retrieval returns full chunk text with `doc_path` / `chunk_index` / `sources` / `rrf`; answers must quote retrieved text verbatim and cite it.

## Execution contract

- With a subagent tool, spawn exactly ONE retrieval subagent; the subagent returns retrieval evidence, not the user-facing answer. Without subagents, run the same spine in-process.
- No orchestration runner scripts. The only optional scripted helper is `scripts/enumerate_scan.py` (literal/enumeration recall, machine-side, MCP tools only).

## Lane

**Phase 0 — Rewrite.** Extract subject × attribute × constraints; split multi-entity questions into 2–3 self-contained queries (use the corpus language). Never fetch blindly with the raw colloquial question.

**Phase 1 — Prefer `kb_hier_search`.** Call:
```text
kb_hier_search(query=<rewritten>, kb_scope=<KB id/path/name or omitted for full library>,
               candidate_cap=12, stage1_top_k=20, stage2_top_k=5)
```
- It resolves the scope subtree from the knowledge-base tree, builds route cards from document/KB descriptions + metadata keyword scan (soft focus), retrieves chunk evidence through two-stage + vector + catalogue-route lanes, fuses with RRF, and escalates to parent/global when weak (`scope_fallback` is reported).
- For a targeted lane call use `kb_search_two_stage(query, kb_id=..., stage1_top_k=20, stage2_top_k=5, slim=false)` (coarse documents → fine chunks) or `kb_search_vector(query, kb_id=..., top_k=10-30, doc_paths=...)`. `kb_search_two_stage` returns full chunk content by default — keep `slim=false` for citation.
- For complete-recall / enumeration questions, use the catalogue ladder: `kb_list(lightweight=true)` → `kb_get_documents(lightweight=true, kb_id=...)` → `kb_doc_read` (and `enumerate_scan.py` for literal mentions). Never read the whole library into context.

**Phase 2 — Verify.** Read the returned chunk content; optionally `kb_doc_read` one candidate with `offset` to confirm a quote. A claim is valid only if the quoted string is present in the retrieved chunk/text. Do not use a passage-level model gate to drop documents — returned chunks are evidence; discard only what does not address the question, and record blind spots.

**Phase 3 — Answer.** Cite `doc_path` (+ `chunk_index` / `doc_name` when present) and quote key numbers/sentences verbatim. If no returned chunk answers the question, report the exact queries/KB scopes searched and say the knowledge base does not contain the answer (honest not-found). Do not fall back on prior knowledge.

## Never

- Answer without retrieval or from prior knowledge when the KB lacks evidence.
- Cite text that was not returned/read, or hide that a scan was partial.
- Re-run the same tool with identical arguments in a loop; prefer one `kb_hier_search` pass plus at most one targeted follow-up.
- Call the removed `kb_laya_judge` tool or re-enable an evidence gate.
