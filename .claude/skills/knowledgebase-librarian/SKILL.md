---
name: knowledgebase-librarian
description: "Catalogue-first / complete-recall retrieval: navigate the knowledge-base hierarchy one level at a time (catalog → shelf → document descriptions), collect candidate documents, then read them with kb_doc_read or query chunk evidence with kb_hier_search; answer ONLY from retrieved text with verbatim citations. Literal/enumeration questions can use scripts/enumerate_scan.py. No passage-level gate. Use for librarian, 逐级检索, 穷尽召回, 哪个知识库, 完整召回, catalogue-first."
---

## Step 0 — 栈连接硬约束（先于一切作业步骤，强制）

1. Run `python -X utf8 scripts/ensure_stack.py` from the repository root; proceed only on exit 0 + `STACK-READY`.
2. Use kb-mcp tools via the harness (or `scripts/mcp_call.py` for script transports). Never bypass MCP with direct HTTP/tokens.

## Retrieval policy (2026-12-15)

- The Laya/Jev admission gate has been removed. There is no `kb_laya_judge` tool; do not state that a model gate approved/rejected a document.
- Hierarchy is a navigation/scope prior: use it to find candidate shelves/documents, but never drop a document silently. Evidence is returned/read chunk text; answers must quote it verbatim and cite `doc_path` (+ `chunk_index`/`doc_name`).

## Execution contract

- With a subagent tool, spawn exactly ONE retrieval subagent; it returns retrieval evidence (doc IDs/paths + notes), not the user-facing answer. Without subagents, run the same spine in-process.
- Optional scripted helper: `scripts/enumerate_scan.py` (literal enumeration recall via MCP tools only). No other runner.

## Spine (catalogue-first, ≤12 MCP calls)

**L0 · Catalog.** `kb_list(lightweight=true)` — read KB names/descriptions; keep plausible/potential shelves, prune only clearly out-of-scope shelves (generic descriptions such as random/杂项/通用 may hide relevant docs — spot-check them).

**L0.5 · Sub-KB descent.** Recurse one level at a time with `kb_list(parent_id=<kb_id>)` or `kb_get_documents(view="docs")` container entries until reaching leaf shelves. Never mix levels; a parent with unvisited sub-KBs is navigation, not a leaf.

**L1 · Leaf shelf candidates.** `kb_search(query=<terms>, kb_id=<shelf>)` metadata pre-scan → `kb_get_documents(lightweight=true, kb_id=<shelf>)` (use `view="groups"` + paging for large shelves; never dump the whole shelf into context) → collect candidate doc paths and descriptions.

**L2 · Evidence.**
- Semantic question: `kb_hier_search(query=<rewritten>, kb_scope=<leaf or parent>, candidate_cap=12)` returns chunk-level evidence + route/fallback provenance; or `kb_search_two_stage` / `kb_search_vector`.
- Targeted check: `kb_doc_read(kb_id, doc_path, max_chars≤2000, offset=...)` on the chosen candidates; use offsets to reach deeper sections.
- Literal/enumeration question: run `scripts/enumerate_scan.py` (MCP `kb_doc_read` machine-side) or scan pages and collect exact mentions; report coverage.

**L3 · Result.** Answer only from returned chunks/read text: cite `doc_path` (+ `chunk_index`/`doc_name`), quote key numbers/sentences verbatim, list scanned shelves/candidates, and report blind spots. If no evidence answers the question after one catalogue + one description sweep, return honest not-found with exact searches and STOP.

## Early exit — honest not-found

Zero plausible candidates at L0+L1/one `kb_hier_search` pass: state what was searched (shelves, queries, candidate counts), say the knowledge base does not contain the answer, and stop. Never answer from prior knowledge and never loop full-library reads.

## Never

- Call the removed `kb_laya_judge` or rely on a passage gate.
- Read the whole library into context; use catalogue descriptions, paging, chunk evidence, and targeted `kb_doc_read`.
- Mix catalogue levels or treat a shelf description as proven content.
- Cite unread/unretrieved text or call a partial scan exhaustive.
