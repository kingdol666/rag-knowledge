# HMRS final experiments, 13 December 2026

Every result in the manuscript comes from one protocol specified before the
reported retrieval outcomes:
`final-pipeline/` (`PIPELINE.md` is the design, with its amendment log).
It begins with a full restart of the running system (web, backend, MCP,
vector store, graph store), a readiness gate and a 22-step canary, and runs
three experiment families with OMP `ustc/qwen-flash` for every model-based
decision:

1. **Filing (RQ1)** — 24 synthetic documents, six shelves, three blind passes
   per condition (content-based vs title-only). Every stored body is read
   back against its source hash and every document requires an automatic
   indexing receipt. Body-text filing gives 24/24 in all six passes; title-only
   gives 11/11/11 in r2 and 10/11/11 in r3 (each out of 24).
2. **Lifecycle (RQ2)** — three trials × ten stages = 30 checkpoints, with
   145 recorded checkpoint rows covering record agreement, pagination, statistics, write
   receipts, UUID resolution, and vector visibility probes at four scopes.
   Result: every check passed (the specified expectation of at least one
   record–visibility divergence was not met, and is reported as such).
3. **Matched retrieval (RQ3)** — 30 questions, thirteen policies, two
   independent replicates (replicate 1 is the first replicate of the primary run;
   replicate 2 is reported beside it, including where it differs), plus the
   answer-conditioned verification pass, gate-threshold and packing replays,
   a verifier-order diagnostic, BM25 and dense+BM25 fusion baselines, and a
   full-context unbudgeted control.

`runs/r2/` is the primary execution. `runs/r3/` is a complete re-execution on
freshly restarted services using the same frozen fixture and recorded protocol
modules. The main table reports both runs. The second r3 replicate includes
an absent-fact over-claim in the all-eligible dense arm; the paper retains the
row and discusses it. The later preflight-only attempt supplies no results.

## Directory layout

- `final-pipeline/` — the pipeline: `PIPELINE.md` (specified design +
  amendment log), the stage scripts (hash-recorded in the run manifest),
  `selftest.py` (offline code-path test with a fake MCP session and a
  deterministic model stand-in), `install_primary.py` (installs a replicate
  as the recorded-shape directory), `verify_report.py` (independent
  recomputation from raw rows; prints `VERIFY OK`), `paper_numbers.py`
  (prints every number the manuscript quotes), `latex_tables.py` (the table
  fragments and macros), and `runs/r2/` (the run: manifest, preflight
  snapshots, per-stage ledger and logs, filing, lifecycle, bm25, retrieval
  replicates, report) and `runs/r3/` (the independent re-execution).
- `retrieval/` — replicate 1 installed as the recorded-shape directory (the
  frozen protocol modules plus its data, summaries and `PROVENANCE.json`).
  `tabulate.py --csv` recomputes the recorded table from `trials.json`.
- `management/` — the lifecycle run (`run-f46e6781d7/`, raw JSONL + summary
  CSV), the frozen lifecycle runner, and the parse–save–retrieve probe
  (`parse-1140f2b485/`, `parsed-save-494d8a9d32/`): a one-page synthetic PDF
  parsed by MinerU, saved from the parser output into a fresh leaf,
  automatically indexed, retrieved by a scoped vector search and read back
  by UUID with a hash match.
- `render_kbs_results.py` — draws the manuscript's four result figures
  from the installed records; no figure value is entered by hand.

## Reproduce the analyses

```sh
# offline: no MCP, no model — exercises every stage code path
kb-mcp/.venv/Scripts/python.exe -X utf8 -B final-pipeline/selftest.py

# independent recomputation of the recorded run
kb-mcp/.venv/Scripts/python.exe -X utf8 -B final-pipeline/verify_report.py --run r2

# every number the manuscript quotes, from the artefacts
kb-mcp/.venv/Scripts/python.exe -X utf8 -B final-pipeline/paper_numbers.py --run r2
kb-mcp/.venv/Scripts/python.exe -X utf8 -B final-pipeline/latex_tables.py --run r2

# the recorded tabulations over the installed replicate
kb-mcp/.venv/Scripts/python.exe -B retrieval/tabulate.py --csv

# the four result figures (Matplotlib; anaconda python)
python -B render_kbs_results.py
```

The full pipeline re-run requires a running stack (MCP SSE 127.0.0.1:8000,
backend 8770, web 6789), OMP with `ustc/qwen-flash`, and the environment
notes in `final-pipeline/PIPELINE.md` §11 (cold-start window, run script
list, per-stage venvs). The scripts check the frozen fixture and protocol
digests before every stage and refuse to run against a changed snapshot.

## 2026-12-15 re-run, question-dimension experiment and Laya A/B

- `final-pipeline/runs/r4/` — the frozen pipeline S1–S5 re-run on the
  December-15 build (2 replicates); `runs/UNIFIED-REPORT-20261215.md` is the
  unified report (r2, r3, r4 + r4dim).
- `final-pipeline/runs/r4dim/` — S6 / RQ4 question-dimension experiment on a
  fresh 84,105-char document (GraphQL Specification §3, direct-ingest A2.5
  split gate) with 13 questions × 6 dimensions × 5 retrieval arms; report at
  `runs/r4dim/dimension/REPORT.md`.
- `final-pipeline/runs/r7/` — S9 / RQ5 Laya gate A/B on the same document and
  13 questions: paired `hybrid_laya`/`hybrid_nolaya` and
  `librarian_laya`/`librarian_nolaya` arms plus the no-Laya `two_stage` anchor
  (65 OMP `ustc/qwen-flash` cells); report at `runs/r7/laya-ab/REPORT.md`.
  `runs/r6/` is the aborted first attempt (overlay allowlist control check,
  kept in the audit trail). `stage_laya_ab.py` + `build_laya_ab_report.py`
  are the stage and report builder; `PIPELINE.md` §16 records the design.
- `final-pipeline/runs/HIERARCHICAL-RETRIEVAL-OPTIMIZATION-20261215.md` —
  diagnosis and system optimization plan for making hierarchical /
  catalogue-first / HMRS retrieval genuinely reliable.
- `ghr-eval/` — 2026-12-16 post-refactor validation: Laya removed, GHR v2
  (`kb_hier_search`) live probes, small-fixture / near-duplicate stress retrieval
  benchmarks vs traditional vector, and the GraphQL 13-question answer-level
  GHR-vs-vector comparison; see `ghr-eval/REPORT.md`.

## What was superseded

An earlier experiment set (recorded 10 December 2026) ran the same fixture
on a build with six defects that this run's preflight found and repaired.
Its records were withdrawn with the previous draft and then deleted, as were
the fixture collections of every run; no current claim cites them.
