#!/usr/bin/env python3
"""Print every number the manuscript quotes for one finished run, from its artefacts.

One labelled listing, read from report/summary.json and the raw replicate
directories, so that the text, tables and figure captions of the paper are
written from a single computed source. Nothing is typed in by hand here
either: a missing artefact is printed as such.

    python -X utf8 -B paper_numbers.py --run <name>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

RECORDED_ARMS = ("hierarchical", "faceted", "global", "no_shelf", "gate_rank", "ungated_short",
                 "gate_short", "fallback")


def load(path: Path):
    return json.loads(Path(path).read_bytes())


def ratio(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, dict):
        return f"{value.get('passed')}/{value.get('planned')}"
    return str(value)


def retrieval(run: str, rep: int, data: dict, fixture: dict) -> None:
    folder = c.run_dir(run) / "retrieval" / f"rep{rep}"
    routes = load(folder / "routes.json")
    homes = {d["id"]: d["collection"] for d in fixture["documents"]}
    parents = {col["id"]: col["parent"] for col in fixture["collections"]}
    names = {x["id"]: x["name"] for x in fixture["parents"] + fixture["collections"]}
    table = {row["arm"]: row for row in data["arm_table"]}
    print(f"\n== RETRIEVAL rep{rep} ==")
    print("arm                         exact/18  exact/30  absent/6  restricted/6  pack-gold/30  scope/24  "
          "read-chars  pack-chars  tool-calls  errors")
    for arm, row in table.items():
        print(f"{arm:27s}  {row['exact_answerable']:>3}/18  {row['exact_all']:>3}/30   "
              f"{row['clear_absent']}/6      {row['exact_restricted']}/6          "
              f"{row['presented_pack_named_gold_passages']:>2}/30       "
              f"{row['scope_routing_gold_all_questions']}/24   {row['mean_read_chars']:8.0f}   "
              f"{row['mean_final_pack_chars']:8.0f}   {row['mean_logical_tool_calls_modeled_operations']:7.2f}   "
              f"{row['error_rows']}")
    funnel = data["scope_funnel"]
    print("\nscope funnel (18 unrestricted answerable): parent stage "
          f"{funnel['parent_stage_covers_gold']}, catalogue-first leaf {funnel['hierarchical_covers_gold']}, "
          f"flat facets {funnel['faceted_covers_gold']}; lost at parent stage {funnel['lost_at_parent_stage']}, "
          f"lost at leaf stage {funnel['lost_at_leaf_stage']}")
    if funnel.get("parent_top1_covers_gold") is not None:
        print(f"parent_top1 leaf scope {funnel['parent_top1_covers_gold']}; lost {funnel['parent_top1_lost']}")
    gold_leaves = {}
    for row in funnel["by_question"]:
        gold_leaves[row["question_id"]] = row["gold_collections"]
    for stage, lost in (("parent", funnel["lost_at_parent_stage"]), ("leaf", funnel["lost_at_leaf_stage"])):
        for qid in lost:
            route = routes[qid]
            print(f"  lost at {stage} stage: {qid} gold leaves {gold_leaves[qid]} "
                  f"(parents {sorted({parents[g] for g in gold_leaves[qid]})}); "
                  f"parents chosen {route['parents']}, leaves chosen {route['hierarchical']}, "
                  f"facets chosen {route['faceted']}")
    hierarchical = load(folder / "trials.json")["trials"]
    lookup = {(row["arm"], row["question_id"]): row for row in hierarchical}
    for qid in funnel["lost_at_parent_stage"] + funnel["lost_at_leaf_stage"]:
        row = lookup[("hierarchical", qid)]
        print(f"  outcome {qid} (catalogue-first): status {row['status']}, reads {len(row['read_sources'])}, "
              f"errors {row['errors']}")
    trace = load(folder / "fallback-trace.json")
    expanded = sorted(qid for qid, detail in trace["questions"].items() if detail["expanded"])
    print(f"\nverification: {len(expanded)} expanded {expanded}; {trace['model_invocations']} model "
          f"invocations, {trace['seconds']} s")
    calls = load(folder / "model_calls_fallback.json")
    tokens = {"input": 0, "output": 0, "cost": 0.0}
    for call in calls:
        usage = call.get("usage") or {}
        tokens["input"] += int(usage.get("input") or 0)
        tokens["output"] += int(usage.get("output") or 0)
        tokens["cost"] += float((usage.get("cost") or {}).get("total") or 0.0)
    print(f"  tokens in {tokens['input']}, out {tokens['output']}, cost {tokens['cost']:.4f}")
    for qid in expanded:
        detail = trace["questions"][qid]
        second = detail.get("second_pass_status", detail.get("second_pass_status"))
        print(f"  {qid}: first {detail['first_pass_status']} scope {detail['first_pass_scope']}; "
              f"second {second}; added leaves {detail.get('added_leaves', [])}; new documents "
              f"{len(detail.get('new_documents', []))}; added chars {detail.get('added_source_chars', 0)}; "
              f"added calls {detail.get('added_tool_calls', 0)}")
    cost = data["verification_cost"]
    base = table["hierarchical"]["mean_read_chars"]
    for label, item in (("facet union", cost["facet_union"]), ("global", cost["global"])):
        if item:
            cached, reissued = item["cached_reread_mean_source_chars"], item["reissued_reread_mean_source_chars"]
            print(f"  cost {label}: {item['expanded_questions']} expanded; mean source chars {cached:.0f} "
                  f"(cached) / {reissued:.0f} (reissued) vs {base:.0f}; "
                  f"+{100 * (cached - base) / base:.0f}% / +{100 * (reissued - base) / base:.0f}%")
    gate = data["gate"]
    print(f"\ngate: {gate['score_status_counts']}; candidate spans {gate['reported_candidate_count_sum']}, "
          f"survivors before packing {gate['survivor_spans']}, below {gate['below_threshold']}, "
          f"at {gate['at_threshold']}, above {gate['above_threshold']}")
    for arm in ("hierarchical", "ungated_short", "gate_rank", "gate_short"):
        row = table[arm]
        print(f"  {arm:14s} exact {row['exact_answerable']}/18, pack gold "
              f"{row['presented_pack_named_gold_passages']}/30, pack chars {row['mean_final_pack_chars']:.0f}")
    print("\ngate threshold sweep:", [(r["threshold"], r["covered_named_gold"], r["survivors"])
                                      for r in data["gate_threshold_sweep"]["rows"]],
          "replay matches recorded survivors:", data["gate_threshold_sweep"]["replay_matches_recorded_survivors"])
    print("packing sensitivity (budget, gate, shortest): covered",
          [(r["budget"], r["gate"], r["shortest_first"], r["covered_named_gold"])
           for r in data["packing_sensitivity"]["rows"]])
    order = data.get("verifier_order")
    if order:
        print("\nverifier order (18 answerable):")
        for name, item in order["orders"].items():
            print(f"  {name:9s} gold in top3 {item['gold_in_top3']}, top5 {item['gold_in_top5']}, "
                  f"all gold covered top3 {item['all_gold_covered_top3']}, passages {item['gold_passages_covered_top3']}, "
                  f"mean gold rank {item['mean_gold_doc_rank']}, pack chars {item['mean_pack_chars_top3']}")
        print("  paired p:", {key: {m: (v or {}).get("p_exact_two_sided") for m, v in value.items()}
                             for key, value in order["paired"].items()})
        laya = order["laya"]
        print(f"  laya: {laya}")
    print("\npaired exact answers (18) and correct responses (30):")
    for item in data["paired_comparisons"]:
        exact, correct = item["exact_complete_answer"], item["correct_response"]
        print(f"  {item['left_arm']} - {item['right_arm']}: left-only {exact['left_success_only']}, "
              f"right-only {exact['right_success_only']}, p={exact['mcnemar_exact_two_sided_p_unadjusted']} | "
              f"30: {correct['left_success_only']}/{correct['right_success_only']}, "
              f"p={correct['mcnemar_exact_two_sided_p_unadjusted']}")
    print("\npre-registered expectations:")
    for item in data["expectations"]:
        print(f"  {item['id']}: {'holds' if item['holds'] else 'does NOT hold'} {json.dumps(item['observed'], ensure_ascii=False)[:400]}")

    # Answer nondeterminism: arm groups that presented a byte-identical pack for
    # one question, and how many of those groups returned different statuses.
    every = []
    for name in ("trials.json", "trials-fallback.json", "trials-fallback_global.json"):
        if (folder / name).is_file():
            every += load(folder / name)["trials"]
    for label, arms in (("recorded eight", RECORDED_ARMS), ("all retrieval arms", None)):
        groups = {}
        for row in every:
            if arms is not None and row["arm"] not in arms:
                continue
            if row["status"] == "error":
                continue
            key = (row["question_id"], json.dumps(row["evidence"], sort_keys=True, ensure_ascii=False))
            groups.setdefault(key, []).append(row)
        multi = [group for group in groups.values() if len(group) >= 2]
        differing = sum(len({row["status"] for row in group}) > 1 for group in multi)
        print(f"identical-pack groups ({label}): {len(multi)} groups with at least two arms; "
              f"{differing} returned different answer statuses")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    args = parser.parse_args()
    run = c.run_dir(args.run)
    summary = load(run / "report/summary.json")
    fixture = load(c.FIXTURE)
    process = summary["process"]
    print("== PROCESS ==")
    if process.get("available"):
        print("preflight pass", process["pass"], "checks", process["checks"])
        print("components restarted:", {k: v["restarted"] for k, v in process["components"].items()})
        print("canary", process["canary"], "same collection set", process["same_collection_set"])
        print("warmup", process.get("warmup"))
        print("model probe", process.get("model"))
    else:
        print("no preflight snapshots in this run")
    scripts = summary.get("pipeline_scripts") or {}
    print("pipeline scripts identical across stages:", scripts.get("identical_across_stages"),
          "frozen inputs intact:", summary.get("frozen_inputs_intact"))

    filing = summary["filing"]
    print("\n== FILING ==")
    if not filing.get("available", True) or not filing.get("lanes"):
        print("  no filing result in this run")
        filing = None
    if filing:
        for lane, value in filing["lanes"].items():
            print(f"  {lane}: {value['correct']}/{value['total']} wilson {value['wilson95']} misfiled "
                  f"{len(value['misfiled'])}")
        control = filing["tests"]["content_vs_title_only_live_pass"]
        print("  live pass content vs title_only:", control)
        print("  all pass pairs p:", [(p["content"], p["title_only"], p["left_only"], p["right_only"],
                                       p["p_exact_two_sided"]) for p in filing["tests"]["content_vs_title_only_all_pass_pairs"]])
        print("  stability", filing["stability"], "bodies", filing["bodies_verified_byte_for_byte"],
              "receipts", filing["vector_receipts_confirmed"], "chunks", filing["total_indexed_chunks"],
              "rejected", filing["rejected_model_responses"], "status", filing["status"])
        print("  usage", filing["usage"])
        print("  expectation", filing["expectations"])

    life = summary["lifecycle"]
    print("\n== LIFECYCLE ==")
    if not life.get("available"):
        print("  no lifecycle result in this run")
        life = None
    if life:
        print("  families:", {k: f"{v['passed']}/{v['planned']}" for k, v in life["totals"].items()})
        print("  visibility:", {k: f"{v['passed']}/{v['planned']}" for k, v in life["visibility"].items()},
              "record all passed:", life["record_all_passed"])
        for miss in life["misses"]:
            print(f"  miss trial {miss['trial']} at {miss['stage']} scope {miss['scope']} usable {miss['usable']} "
                  f"observed {len(miss['observed'] or [])}")
        print("  by stage:", {stage: {k: f"{v[0]}/{v[1]}" for k, v in families.items()}
                              for stage, families in life["by_stage"].items()})
        print("  expectation", life["expectations"])

    for label, data in summary["replicates"].items():
        retrieval(args.run, int(label.replace("rep", "")), data, fixture)

    print("\n== REFERENCES (earlier runs) ==")
    print(json.dumps(summary["references"], ensure_ascii=False))
    print("\n== MODEL AUDIT (retrieval) ==")
    print(json.dumps(summary["model"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
