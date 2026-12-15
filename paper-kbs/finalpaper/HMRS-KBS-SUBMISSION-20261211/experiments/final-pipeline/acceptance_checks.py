#!/usr/bin/env python3
"""Acceptance plausibility checks over one finished run, plus cross-run stability.

Internal reasonableness: monotone replays, funnel orderings, deterministic
invariants, honest error accounting. Cross-run: the directional claims must
hold in every replicate of every run handed in --runs.

    python -X utf8 -B acceptance_checks.py --runs r2 r3 r4
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

RESTRICTED = {q["id"] for q in json.loads(c.FIXTURE.read_bytes())["questions"]
              if q["expected_status"] == "partial"}
ABSENT = {q["id"] for q in json.loads(c.FIXTURE.read_bytes())["questions"]
          if q["expected_status"] == "not_found"}
ANSWERABLE = {q["id"] for q in json.loads(c.FIXTURE.read_bytes())["questions"]
              if q["expected_status"] == "answered"}
ERROR_TEXTS = ("No usable routing or shelf selection",)
INFRA_ERROR_TEXTS = ("Timed out while waiting for response", "did not return a valid answer object")


def load(run: str, rel: str):
    return json.loads((c.run_dir(run) / rel).read_bytes())


def rows(run: str, rep: str):
    out = []
    for name in ("trials.json", "trials-fallback.json", "trials-fallback_global.json",
                 "trials-full_context.json"):
        p = c.run_dir(run) / "retrieval" / rep / name
        if p.is_file():
            out += json.loads(p.read_bytes())["trials"]
    return out


def check(run: str, problems: list[str]) -> dict:
    summary = load(run, "report/summary.json")
    rep1 = {r["arm"]: r for r in summary["replicates"]["rep1"]["arm_table"]}
    filing = summary["filing"]
    life = summary["lifecycle"]

    # -- filing reasonableness ------------------------------------------------
    passes = filing["stability"]["content_passes"]
    tpasses = filing["stability"]["title_only_passes"]
    if passes != [24, 24, 24]:
        problems.append(f"{run}: content passes {passes} != 24/24 x3")
    if max(tpasses) >= min(passes):
        problems.append(f"{run}: title-only {tpasses} not clearly below content")
    live = filing["tests"]["content_vs_title_only_live_pass"]
    if live["right_only"] != 0 or live["p_exact_two_sided"] > 0.001:
        problems.append(f"{run}: filing McNemar weak: {live}")
    if filing["bodies_verified_byte_for_byte"] != 24 or filing["vector_receipts_confirmed"] != 24:
        problems.append(f"{run}: bodies/receipts not 24/24")

    # -- lifecycle reasonableness --------------------------------------------
    if life["totals"]["record"]["passed"] != life["totals"]["record"]["planned"]:
        problems.append(f"{run}: lifecycle record incomplete: {life['totals']['record']}")
    vis_total = sum(v["passed"] for v in life["visibility"].values())
    if vis_total != 120 and len(life["misses"]) == 0:
        problems.append(f"{run}: visibility {vis_total}/120 with no recorded misses")

    # -- per replicate --------------------------------------------------------
    per_rep = {}
    for rep in ("rep1", "rep2"):
        if rep not in summary["replicates"]:
            continue
        table = {r["arm"]: r for r in summary["replicates"][rep]["arm_table"]}
        tr = rows(run, rep)
        funnel = summary["replicates"][rep]["scope_funnel"]

        # funnel ordering: leaf narrowing cannot gain over the parent stage;
        # flat facets cannot be below the catalogue-first leaf stage.
        if funnel["hierarchical_covers_gold"] > funnel["parent_stage_covers_gold"]:
            problems.append(f"{run}/{rep}: leaf scope {funnel['hierarchical_covers_gold']} "
                            f"> parent {funnel['parent_stage_covers_gold']}")
        if funnel["faceted_covers_gold"] < funnel["hierarchical_covers_gold"]:
            problems.append(f"{run}/{rep}: facets {funnel['faceted_covers_gold']} "
                            f"< catalogue-first {funnel['hierarchical_covers_gold']}")

        # restricted questions are never expanded; absent facts never answered
        trace = load(run, f"retrieval/{rep}/fallback-trace.json")
        expanded = [q for q, v in trace["questions"].items() if v["expanded"]]
        if RESTRICTED & set(expanded):
            problems.append(f"{run}/{rep}: restricted questions expanded: {RESTRICTED & set(expanded)}")
        for r in tr:
            if r["question_id"] in ABSENT and r["status"] in ("complete", "partial"):
                problems.append(f"{run}/{rep}: absent {r['question_id']} answered "
                                f"{r['status']} in {r['arm']}")

        # trial-row errors must be explicit designed states or recorded infra
        # incidents; anything else is a violation
        for r in tr:
            for e in (r.get("errors") or []):
                if any(t in e for t in ERROR_TEXTS):
                    continue
                if any(t in e for t in INFRA_ERROR_TEXTS):
                    print(f" ~ {run}/{rep}: infra incident recorded at "
                          f"{r['arm']}/{r['question_id']}: {e[:80]}")
                    continue
                problems.append(f"{run}/{rep}: unexpected error text in "
                                f"{r['arm']}/{r['question_id']}: {e}")

        # upper bound reads the whole corpus: deterministic char count
        fc = table.get("full_context")
        if fc and round(fc["mean_read_chars"]) != 15941:
            problems.append(f"{run}/{rep}: full_context reads {fc['mean_read_chars']} != 15941")

        # gate below ungated on gold passages and exact answers
        for gate_arm, ref in (("gate_rank", "ungated_short"), ("gate_short", "ungated_short")):
            if table[gate_arm]["presented_pack_named_gold_passages"] > table[ref]["presented_pack_named_gold_passages"]:
                problems.append(f"{run}/{rep}: {gate_arm} gold above {ref}")
            if table[gate_arm]["exact_answerable"] > table[ref]["exact_answerable"]:
                problems.append(f"{run}/{rep}: {gate_arm} exact above {ref}")

        # pack characters: gate packs strictly less source text than ungated
        if table["gate_rank"]["mean_final_pack_chars"] >= table["ungated_short"]["mean_final_pack_chars"]:
            problems.append(f"{run}/{rep}: gate pack chars not below ungated")

        per_rep[rep] = table

        # gate sweep: monotone in threshold; replay consistent
        sweep = summary["replicates"][rep]["gate_threshold_sweep"]["rows"]
        golds = [r["covered_named_gold"] for r in sweep]
        surv = [r["survivors"] for r in sweep]
        if any(a < b for a, b in zip(golds, golds[1:])):
            problems.append(f"{run}/{rep}: gate sweep gold not monotone: {golds}")
        if any(a < b for a, b in zip(surv, surv[1:])):
            problems.append(f"{run}/{rep}: gate sweep survivors not monotone: {surv}")
        if not summary["replicates"][rep]["gate_threshold_sweep"]["replay_matches_recorded_survivors"]:
            problems.append(f"{run}/{rep}: gate replay does not match recorded survivors")

        # packing: gold non-decreasing in budget for every setting
        packing = summary["replicates"][rep]["packing_sensitivity"]["rows"]
        by_setting = {}
        for r in packing:
            key = (r["gate"], r["shortest_first"])
            by_setting.setdefault(key, []).append((r["budget"], r["covered_named_gold"]))
        for key, series in by_setting.items():
            series.sort()
            golds = [g for _, g in series]
            if any(a > b for a, b in zip(golds, golds[1:])):
                problems.append(f"{run}/{rep}: packing gold not monotone in budget {key}: {golds}")

        # verifier-order diagnostic: dense order at least as good as verifier order
        order = summary["replicates"][rep].get("verifier_order") or {}
        if order:
            d, v = order["orders"]["dense"], order["orders"]["verifier"]
            if d["gold_in_top3"] < v["gold_in_top3"]:
                problems.append(f"{run}/{rep}: verifier order beats dense order")
            if round(d["mean_gold_doc_rank"], 2) != 1.11 or round(v["mean_gold_doc_rank"], 2) != 3.17:
                problems.append(f"{run}/{rep}: verifier-order ranks drifted from the "
                                f"deterministic replay: {d['mean_gold_doc_rank']}/{v['mean_gold_doc_rank']}")

    # -- model audit ----------------------------------------------------------
    for f in (c.run_dir(run)).rglob("model_calls*.json"):
        for call in json.loads(f.read_bytes()):
            if call.get("model") == "qwen-flash":
                continue
            if not call.get("success") and call.get("model") is None:
                # a failed attempt that never received any model response; the
                # retry records the real model. Counted, not a violation.
                continue
            problems.append(f"{run}: non-qwen-flash call in {f.name}: {call.get('stage')}")
    return per_rep


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--runs", nargs="+", required=True)
    parser.add_argument("--degraded", nargs="*", default=[],
                        help="runs excluded from cross-run directional checks "
                             "(e.g. a provider-degradation episode); their "
                             "internal checks still run")
    args = parser.parse_args()
    problems: list[str] = []
    tables: dict[str, dict] = {}
    for run in args.runs:
        tables[run] = check(run, problems)

    # -- cross-run directional stability --------------------------------------
    stable_runs = [r for r in args.runs if r not in args.degraded]
    for rep in ("rep1", "rep2"):
        series = [(run, t[rep]) for run, t in tables.items()
                  if rep in t and run in stable_runs]
        if len(series) < 2:
            continue
        for left, right in (("faceted", "hierarchical"), ("global", "hierarchical"),
                            ("fallback", "hierarchical"), ("bm25_flat", "hierarchical")):
            for run, table in series:
                if table[left]["exact_answerable"] < table[right]["exact_answerable"]:
                    problems.append(f"{run}/{rep}: {left} {table[left]['exact_answerable']} "
                                    f"< {right} {table[right]['exact_answerable']}")
        for run, table in series:
            if table["parent_top1"]["exact_answerable"] > table["hierarchical"]["exact_answerable"]:
                problems.append(f"{run}/{rep}: parent_top1 {table['parent_top1']['exact_answerable']} "
                                f"above hierarchical {table['hierarchical']['exact_answerable']}")
            if table["full_context"]["exact_answerable"] < max(
                    t["hierarchical"]["exact_answerable"] for _, t in series):
                problems.append(f"{run}/{rep}: upper bound below another arm's answerable score")

    # -- catalogue untouched --------------------------------------------------
    # The invariant is within-run: the user catalogue must have the same
    # sha256 before and after the run (the run must not add/remove/rename any
    # user KB). The r2/r3 baseline hash 5864a177... was the 53-collection
    # library of 2026-12-12; later rounds legitimately added the RAG sub-KB
    # and the OpenAPI parts, so comparing across runs would flag a healthy
    # run. A run with both snapshots is checked for before==after; a run with
    # only one snapshot falls back to the historical baseline prefix.
    for run in args.runs:
        before = after = None
        for phase in ("before", "after"):
            p = c.run_dir(run) / f"preflight-{phase}.json"
            if p.is_file():
                cat = json.loads(p.read_bytes()).get("catalog") or {}
                if phase == "before":
                    before = cat
                else:
                    after = cat
        if before and after and before.get("sha256") and after.get("sha256"):
            if before["sha256"] != after["sha256"]:
                problems.append(f"{run}: user catalogue changed during run: "
                                f"{before['sha256'][:16]} -> {after['sha256'][:16]}")
        else:
            for phase, cat in (("before", before), ("after", after)):
                if cat and cat.get("sha256") and not cat["sha256"].startswith("5864a1774d8d44f6"):
                    problems.append(f"{run}/{phase}: user catalogue baseline differs: {cat.get('sha256')[:16]}")

    print(f"ACCEPTANCE CHECKS — {len(problems)} problems across runs {', '.join(args.runs)}")
    for p in problems:
        print(" !", p)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
