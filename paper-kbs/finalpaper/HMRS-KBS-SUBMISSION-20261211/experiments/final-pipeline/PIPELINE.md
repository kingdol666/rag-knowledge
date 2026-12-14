# HMRS final experiment pipeline — pre-registered design

This pipeline re-runs the three core experiment families of the manuscript
(`HMRS-KBS-SUBMISSION-20261211`, Section *Evaluation*) on a **fully restarted**
knowledge-base system, adds the self-ablations and the baseline arms that the
recorded run does not contain, and writes every raw decision to disk so the run
can be replayed and audited. It is written before the results are collected.

## 1. Fixed inputs (never edited by the pipeline)

| Input | Value | Check |
|---|---|---|
| Corpus and questions | `../retrieval/fixture.json`: 24 documents, 6 leaf shelves, 2 parents, 30 questions (18 answerable, 6 absent-fact, 6 restricted) | SHA-256 recorded in `run.json` and re-checked by every stage |
| Protocol code | `../retrieval/{ingest,run,run_fallback,evaluate,tabulate,tabulate_fallback}.py`, `../management/run_lifecycle.py` | Loaded **in place** (never copied, never edited); SHA-256 of each file recorded |
| Routing model | OMP `ustc/qwen-flash`, thinking off, no tools | Every response is rejected unless `message_end` reports provider `ustc`, model `qwen-flash`, stop reason `stop` |
| Budgets | 8 dense candidates, 3 reads, 1,800 chars per read, 2,600 chars presented to the answer model, batches of 4 answers | Constants imported from the recorded `run.py` |

The pipeline only overrides *where* the recorded modules write their output and
*which* knowledge-base prefix they use. Prompts, parsers, budgets, rubric and
tabulation are the recorded definitions.

## 2. Stage order

```
S0 restart + preflight   stop every component, start them again, snapshot, canary
S1 filing  (RQ1)         content-based vs title-only assignment, k = 3 independent passes
S2 lifecycle (RQ2)       3 trials x 10 checkpoints: record vs visibility
S3 retrieval (RQ3)       recorded 7-arm run + scope verification, 2 independent replicates
S4 self-ablation         parent_top1, fallback_global, verifier-order pools, gate-threshold sweep
S5 baselines             BM25 and RRF flat arms under the matched downstream protocol
S6 summary               tables, paired tests, intervals, hashes, report
S7 cleanup               remove only the collections created by this run
```

Stages append `start` / `done` / `fail` events to `runs/<run>/ledger.jsonl` and
resume from their own checkpoints. A later stage never starts unless the
previous one is `done`.

## 3. S0 — restart and preflight

1. Record the processes listening on 6789 (web), 8770 (backend), 8000 (MCP),
   7687 (Neo4j) and 8791 (Laya): PID, command line, creation time.
2. Stop MCP (and its Laya worker), web, backend and Neo4j; confirm that all
   five ports are free.
3. Start backend (`backend/.venv`), web and MCP again, in that order.
4. Record the new processes; every creation time must be later than the stop.
5. Health: backend `/health`, web `/`, MCP `kb_project_status`,
   `backend_status` (vector ready), BM25 keyword index prewarmed, Neo4j up.
6. Model probe: one OMP call must report `ustc/qwen-flash`.
7. Canary: create a throwaway collection, save a document, index, read, search,
   rename, move, reindex, delete. It warms the lazily compiled web routes and
   proves the write path before any paid model call. The canary collection is
   deleted by its own ID. It also creates 24 documents in a row and requires a
   confirmed index receipt for each (a task registry cap used to cancel them),
   and runs two unscoped searches at the same moment after a forced reindex
   (a client reopened by one search used to break the handles of the other).

## 4. S1 — filing (RQ1)

Recorded `ingest.py` protocol. The model chooses one leaf per document from the
same six shelf descriptions.

| Lane | Input | Batches | Writes |
|---|---|---|---|
| `content` (live) | title + full body | 4 x 6 documents | decides the real location |
| `title_only` | title only | 1 x 24 | none (control) |
| `content_r2`, `content_r3` | title + full body | 4 x 6 | none (blind repeats) |
| `title_only_r2`, `title_only_r3` | title only | 1 x 24 | none (blind repeats) |

Reference labels and questions are never placed in a prompt. All 24 bodies are
read back and compared byte for byte; vector-index receipts are confirmed per
document before S3 starts.

Endpoints: agreement with the reference shelf per lane; exact McNemar test on
the 24 paired decisions (live lanes); Wilson 95% interval; spread across the
three passes.

## 5. S2 — lifecycle (RQ2)

Recorded `run_lifecycle.py`, three independent trials. At each of ten
checkpoints the script checks disk, `.tree-fs.json` and `.knowledge-base.yml`
(record), pagination and statistics, a UUID read (or 404), and four vector
probes (source shelf, target shelf, parent, global).

Endpoints: passed / planned per check family, split by record checks and
visibility checks, and the stage at which each miss occurs.

## 6. S3 — matched retrieval (RQ3)

Recorded `run.py` then `run_fallback.py`, twice, into separate directories.
Each replicate makes its own routing, selection and answer calls.

| Arm | Scope | Candidate order | Selection | Evidence |
|---|---|---|---|---|
| `hierarchical` | parent (<=2) then leaf (<=3) | dense | shelf descriptions | read order, 2,600 cap |
| `faceted` | flat leaf choice (<=3) with parent cards | dense | shelf descriptions | same |
| `global` | all eligible leaves | dense | shelf descriptions | same |
| `no_shelf` | as `hierarchical` | dense | first three by rank | same |
| `gate_rank` | as `hierarchical` | dense | shelf descriptions | Laya admission at 0.5 |
| `ungated_short` | as `hierarchical` | dense | shelf descriptions | shortest-first packing |
| `gate_short` | as `hierarchical` | dense | shelf descriptions | Laya 0.5 + shortest-first |
| `fallback` | `hierarchical`, then union with `faceted` if the first answer is not complete | dense | shelf descriptions | read order |

Endpoints (recorded `evaluate.py` rubric): exact answers on the 18 answerable
questions, correct responses on all 30, named gold passages in the presented
pack, scope coverage by stage, mean source characters, modeled tool calls.

## 7. S4 — self-ablation

| Ablation | Removes or changes | Isolates | Model calls |
|---|---|---|---|
| `no_shelf` vs `hierarchical` | shelf descriptions in selection | value of the metadata layer | recorded |
| `gate_rank`, `gate_short` vs `ungated_short` | Laya admission; packing order | cost of passage admission | recorded |
| `fallback` vs `hierarchical` | the verification pass | recovery and its cost | recorded |
| **`parent_top1`** | the second parent: the leaf stage sees only the first-ranked parent | cost of committing to one parent | 1 leaf stage + selection + answers |
| **`fallback_global`** | the recorded facet selection in the repair: the second pass searches every leaf | targeted repair versus brute-force widening | selection + answers |
| **verifier-order pools** | candidate order: dense, RRF fusion, Laya verifier score | whether verifier scores are safe to rank with | none (Laya only) |
| **gate-threshold sweep** | admission threshold 0.3 to 0.7 | coverage and pack size as the gate tightens | none (replay) |

`parent_top1` and `fallback_global` follow the recorded selection, read, packing
and answer instructions. The verifier-order pools use the eight RRF candidates
of each answerable unrestricted question, score every document with the real
Laya engine, and report gold-document rank and gold-passage coverage under the
three orders. No answer is regenerated for the two evidence-only diagnostics.

## 8. S5 — baselines under the matched protocol

| Arm | Candidates | Everything else |
|---|---|---|
| `bm25_flat` | BM25 over title + body, all 24 documents (the backend's own `KeywordIndexService`: jieba tokens, k1 = 1.5, b = 0.75) | same selection, reads, packing and answer model |
| `rrf_flat` | reciprocal-rank fusion of the dense and BM25 lists (k = 60) | same |
| dense flat | the recorded `global` arm | same |
| `faceted` | recorded | same |

BM25 receives no model-written description, so it is the classical lexical
baseline rather than a second HMRS lane. Restricted questions keep the fixture
access mask: candidates outside the allowed shelves are removed before ranking.

External systems (GraphRAG, LightRAG, RAPTOR) are a separate, feasibility-gated
stage. They build their own index with their own LLM calls and are reported
apart from the matched table if they run, or as not run with the reason.

## 9. Statistics

- Paired binary endpoints: exact two-sided McNemar (recorded `evaluate.py`).
- Single proportions: Wilson 95% interval.
- Replicates are reported side by side and never pooled into one count.
- p-values are unadjusted; the small question set (18 answerable) is stated
  with every table.

## 10. Expectations fixed before the run

These follow from the manuscript and the two earlier runs (10 and 12 December).
They are the claims the pipeline is designed to confirm or refute, not targets.

1. Filing from content matches the reference shelf on more documents than
   filing from titles.
2. Record checks pass at every checkpoint; at least one visibility probe does
   not. Record correctness and query visibility are different facts.
3. Catalogue-first scope loses at least one question at the parent or leaf
   stage that flat facets keep.
4. Hierarchical exact answers do not exceed faceted or global exact answers.
5. A scope loss is an explicit state (no usable selection, zero reads) or a
   partial answer, not a silently wrong complete answer.
6. Verification recovers the questions lost to scope and does not turn an
   absent-fact question into a found one.
7. Laya admission at 0.5 lowers named gold passages in the pack.

A replicate that contradicts an expectation is reported as such.

## 11. Reproduction

```sh
PY=kb-mcp/.venv/Scripts/python.exe
cd paper-kbs/finalpaper/HMRS-KBS-SUBMISSION-20261211/experiments/final-pipeline
$PY -X utf8 -B selftest.py          # offline: every stage against a fake session, no model, no cost
$PY -X utf8 pipeline.py --run <name> init
# restart the stack, then:
$PY -X utf8 pipeline.py --run <name> preflight --phase after
$PY -X utf8 pipeline.py --run <name> filing
$PY -X utf8 pipeline.py --run <name> lifecycle
$PY -X utf8 pipeline.py --run <name> bm25
$PY -X utf8 pipeline.py --run <name> retrieval  --rep 1
$PY -X utf8 pipeline.py --run <name> ext-arms    --rep 1
$PY -X utf8 pipeline.py --run <name> verifier-order --rep 1
$PY -X utf8 pipeline.py --run <name> upper-bound --rep 1
# repeat the four lines with --rep 2, then:
$PY -X utf8 pipeline.py --run <name> summarize
```

`pipeline.py all --reps 2` runs the ordered sequence. Re-running a finished
stage is a no-op. A new run needs a new `--run` name: the filing stage refuses
to start if a collection with its prefix already exists.

## 12. Safeguards

- Every write goes to a collection whose name starts with this run's prefix.
- The canary is deleted by the ID returned by its own create call.
- No component is killed while a delete cascade is in progress.
- User collections are listed before and after the run; their names and
  document counts must be unchanged (reported in the summary).

## 13. Amendments made during preflight

Recorded in order, in the run ledger (`runs/<name>/ledger.jsonl`). Every change
below was made **before the first experiment call** and none was prompted by an
experiment result.

| UTC | Change | Reason |
|---|---|---|
| 17:47 | `web/.../documents/move.post.ts`: the owning collection is the **deepest** knowledge-base folder on the path | The canary's child-to-parent move returned success without moving. The same-KB guard added on 12 December matched the first prefix, which for a nested document is the parent collection. The stack was then fully restarted again. |
| 18:06 | Readiness gate before the canary: wait until no start-up keyword build is running, then issue one read-only vector search | A backend answers `/health` at once but the first embedding request of a cold process waited 131 s while the start-up keyword build (139–146 s) was running. On an idle backend the same load took 14 s. |
| 18:14 | Keyword-index readiness is recorded, not required; the canary triggers a rebuild and polls | The index is rebuilt lazily after any collection delete and the MCP tool answers a cold keyword search after about 15–35 s while the backend keeps building. No experiment stage uses it. Measured cold rebuild: 166 s. |
| 18:14 | Canary extended with three move checks: child to parent, parent to child, same collection (must be a no-op) | Covers both directions of the move regression and the guard that caused it. |
| 18:20 | `pipeline.py note` records manual interventions in the manifest and ledger | Keeps code fixes made during a run inside the audit trail. |
| 18:22 | Added the `full_context` upper-bound arm (`stage_upper_bound.py`) | Separates answer-model error from scope loss. Added while the filing stage was running and before any retrieval result of this run existed. |
| 18:36 | Run `r1` aborted and kept as the aborted attempt; run `r2` starts from scratch after a third full restart | The filing stage of `r1` assigned all six lanes and verified 24 bodies, then the recorded receipt check could not read an auto-index task the registry had cancelled (`status: error`, `result: null`). Root cause in the system: auto-index tasks count as running while they queue, and the registry cancels the oldest beyond its cap of 20, so 23 of 24 documents created in two seconds had no vector index while every create call reported success. Fixed in `kb-mcp/server.py` (wait for a registry slot before submitting an auto-index task); the canary gained a 24-document batch check; the receipt check in `stage_filing.py` now treats a task without a confirmed chunk count as not indexed and records which path confirmed each document. |
| 18:38 | Replicate 1 is the primary run for the manuscript; replicate 2 is reported as an independent repeat | Fixed by order, before run `r2` produced any retrieval result, so the choice cannot depend on the outcome. |
| 18:33 | `backend/app/services/vector_service.py`: a collection handle that does not belong to the open Chroma client is refreshed before every query, delete and count; the canary runs three concurrent unscoped searches after a forced reindex | The backend log of the third restart showed that after one request reopened the client (stale segment reader after the canary's deletes), a concurrent unscoped search failed on each remaining collection (`'RustBindingsAPI' object has no attribute 'bindings'`): a handle fetched before another thread's reopen was never refreshed. No experiment call had been made. |
| 18:41 | Readiness gate fails closed: it reads `keyword_index` from the backend `/health` endpoint directly (the MCP `backend_status` tool wraps it with a 5 s timeout), a missing state counts as unknown, and the warm-up search must complete | The `r2` preflight of the third restart released at 18:32:23Z while the start-up keyword build ran until 18:33:04Z: `backend_status` came back without the `keyword_index` object and the gate read that as not building; the warm-up search returned a wait-budget status. The snapshot is kept as `preflight-after-restart3-gate-fail-open.json`. The stack was fully restarted a fourth time before the run. |
| 18:55 | `vector_service.py`: a collection that still reports a missing segment on a freshly reopened client is remembered and skipped until something is written to it again | The backend log of the fourth restart showed one client reopen for **every** unscoped search, always on the same collection (`kb_8284a8ca…`, about 2 s each time). That collection is not in the catalogue: it is the residue of a knowledge base created by the acceptance test of 12 December (`logs/deep-accept-20261212/state.json`, shelf `c5`) whose record stayed in the vector store after the collection was removed. It was not deleted (it is not this run's to remove); the system now tolerates such a collection. |
| 18:56 | Canary: two concurrent unscoped searches after a forced reindex, with a 25 s wait budget; the gate's warm-up search uses the same budget | The first form of the check sent three searches with the default 5 s budget. The backend admits two vector jobs and refuses a third with `capacity_exhausted` by design, and an unscoped search that has to reopen the client takes longer than 5 s. Snapshot kept as `preflight-after-restart4-over-strict-canary.json`. With a 25 s budget (below the 30 s HTTP timeout of the MCP client) two concurrent searches complete, which is the regression the check exists for. |
| 19:00 | Added `selftest.py`, an offline code-path test of every stage (fake MCP session built from the frozen fixture, deterministic stand-in for the model, temporary run directory outside the repository); six stage scripts were corrected from what it found | None of the retrieval stages had run before, and reading them was not enough. Found and fixed before any paid retrieval call: `stage_retrieval.py` (the recorded verification script re-checks its instruction text against `run.py` in the redirected output directory and would have stopped after the seven recorded arms); `stage_ext_arms.py` (the top-1 scope builder read a leaked loop variable; the top-1 tool-call count charged two parent listings and a catalogue call on restricted questions); `bm25_lane.py` (read a `doc_id` field the service does not return; restricted questions now use the service's own scoped search); `stage_verifier_order.py` (unpacked the gold list as pairs); `stage_upper_bound.py` (passages now carry the same two fields as in the recorded prompts); `summarize.py`/`render_report.py` (model probe and filing usage missing from the report; script hashes compared across stages). The stack was fully restarted a fifth time after the last change. |
| 19:04 | The preflight takes its HTTP health probes after the readiness gate instead of before it | On the fifth restart every canary step passed (22 of 22, including two concurrent unscoped searches after a forced reindex), but the single `backend_healthy` probe was sent 19 s after the start-up keyword build began and timed out after 10 s, while the MCP health view in the same snapshot reported healthy. During that build the health endpoint can be delayed beyond the probe timeout; this is the same start-up window the gate exists for, and it also explains the missing `keyword_index` object behind the 18:32Z fail-open. Snapshot kept as `preflight-after-restart5-health-probe-in-startup.json`. No component was restarted for this change; the stack of the fifth restart is the one the run used. |
| 19:09 | `vector_service.py`: the service stays ready across a recovery reopen; a request that arrives during the reopen waits for the lock and then uses the reopened client | The preflight repeated on the fifth restart failed on one step only: of the two concurrent unscoped searches, one was refused with `vector_unavailable`. The backend log shows why: between "ChromaDB client closed" and "client reopened" (16 ms) the readiness flag was false, so the route refused a request that would have succeeded 20 ms later. The first canary on the same restart passed the same step only because no request fell into that window. Snapshot kept as `preflight-after-restart5-reopen-race.json`. The stack was fully restarted a sixth time before the run. |
| 19:10 | `stage_common.script_hashes` lists the eleven scripts a run executes explicitly | Adding the offline self-test and the install helper to this directory would otherwise have made two stages of one run record different script sets. Changed before the first experiment stage started. |

### 13.1 Rule for the manuscript

Numbers quoted in the manuscript come from replicate 1 (and from the single
filing, lifecycle and upper-bound runs). Replicate 2 appears next to them as an
independent repeat, including where it disagrees.

### 13.2 Kept evidence of the attempts that did not produce a result

The failed preflight snapshots are kept under `runs/r1/`
(`preflight-after-restart1-canary-failed.json`, `preflight-after-restart2-cold-start.json`);
the `r1` ledger holds the five preflight events in order, four `fail` and one
`done`. `runs/r2/preflight-after-restart3-gate-fail-open.json` is the preflight
that passed while the gate could still release early;
`runs/r2/preflight-after-restart4-over-strict-canary.json` is the one whose
only failing step was the first form of the concurrent-search check;
`runs/r2/preflight-after-restart5-health-probe-in-startup.json` and
`runs/r2/preflight-after-restart5-reopen-race.json` are the two preflights of
the fifth restart (health probe inside the start-up window; a search refused
during a client reopen).

### 13.3 The `full_context` arm

Each question is answered from **every** document its access mask allows (all
six shelves; the requested shelves of a restricted item), read with the recorded
budget and hash-checked, with no routing, search or selection. The answer
instruction and the rubric are the recorded ones; one question is sent per call.
It exceeds the 2,600-character evidence cap by design, so it is an upper bound:
a question it answers that `hierarchical` misses was lost to scope, and a
question it misses cannot be recovered by any scope policy with this answer
model.
