#!/usr/bin/env python3
"""Independent recomputation of a finished run's headline numbers.

Reads only raw artefacts (trial rows, fixture, filing ledger, lifecycle trace)
and recomputes every count the report and the manuscript quote, with formulas
written here and not shared with the recorded evaluator or with summarize.py.
A count that differs from report/summary.json is listed as MISMATCH; the exit
code is non-zero when any differs.

    python -X utf8 -B verify_report.py --run <name>
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

TRIAL_FILES = ("trials.json", "trials-fallback.json", "trials-fallback_global.json",
               "trials-full_context.json")


def load(path: Path):
    return json.loads(Path(path).read_bytes())


def retrieval(folder: Path, fixture: dict) -> dict:
    questions = {q["id"]: q for q in fixture["questions"]}
    homes = {d["id"]: d["collection"] for d in fixture["documents"]}
    gold_total = sum(len(q["expected"]) for q in fixture["questions"])
    out = defaultdict(lambda: {"n": 0, "exact_answerable": 0, "n_answerable": 0, "exact_all": 0,
                               "clear_absent": 0, "n_absent": 0, "exact_restricted": 0,
                               "n_restricted_simulated_acl": 0, "presented_pack_named_gold_passages": 0,
                               "n_gold_passages": gold_total, "scope_routing_gold_all_questions": 0,
                               "n_gold_bearing_questions": 0, "mean_read_chars": 0.0,
                               "mean_final_pack_chars": 0.0,
                               "mean_logical_tool_calls_modeled_operations": 0.0, "error_rows": 0})
    rows = []
    for name in TRIAL_FILES:
        if (folder / name).is_file():
            rows += load(folder / name)["trials"]
    seen = set()
    for row in rows:
        key = (row["arm"], row["question_id"])
        assert key not in seen, f"duplicate trial {key}"
        seen.add(key)
        question, arm = questions[row["question_id"]], row["arm"]
        count = out[arm]
        want = "complete" if question["expected_status"] == "answered" else question["expected_status"]
        gold = {(g["doc"], g["quote"]) for g in question["expected"]}
        pack: dict[str, list[str]] = defaultdict(list)
        for span in row.get("evidence") or []:
            pack[span["doc"]].append(span["text"])
        claims = (row.get("answer") or {}).get("claims") or []
        quoted = {(claim["doc"], claim["quote"]) for claim in claims}
        grounded = all(any(claim["quote"] in text for text in pack[claim["doc"]]) for claim in claims)
        exact = (row["status"] != "error" and row["status"] == want and quoted == gold and grounded)
        restricted = question["question_class"] == "restricted"
        if restricted:
            # The fixture marks restricted items as partial; the rubric accepts partial
            # with the accessible gold and complete only if that is the annotated status.
            exact = (row["status"] != "error" and quoted == gold and grounded
                     and row["status"] in ("partial", want))
        count["n"] += 1
        count["exact_all"] += exact
        if question["expected_status"] == "answered":
            count["n_answerable"] += 1
            count["exact_answerable"] += exact
        if question["expected_status"] == "not_found":
            count["n_absent"] += 1
            count["clear_absent"] += exact
        if restricted:
            count["n_restricted_simulated_acl"] += 1
            count["exact_restricted"] += exact
        count["presented_pack_named_gold_passages"] += sum(
            any(g["quote"] in text for text in pack[g["doc"]]) for g in question["expected"])
        if question["expected"]:
            count["n_gold_bearing_questions"] += 1
            count["scope_routing_gold_all_questions"] += all(
                homes[g["doc"]] in set(row["selected_collections"]) for g in question["expected"])
        count["mean_read_chars"] += sum(len(s["text"]) for s in row["read_sources"])
        count["mean_final_pack_chars"] += sum(len(s["text"]) for s in row["evidence"])
        count["mean_logical_tool_calls_modeled_operations"] += row["metrics"]["logical_tool_calls"]
        count["error_rows"] += row["status"] == "error"
    for count in out.values():
        for name in ("mean_read_chars", "mean_final_pack_chars",
                     "mean_logical_tool_calls_modeled_operations"):
            count[name] = count[name] / count["n"]
    return dict(out)


def filing(state: dict, fixture: dict) -> dict:
    gold = {d["id"]: d["collection"] for d in fixture["documents"]}
    lanes = {}
    for lane, run in state["model_runs"].items():
        assigned = run["assignments"]
        if len(assigned) == len(gold):
            lanes[lane] = sum(assigned[doc]["collection"] == shelf for doc, shelf in gold.items())
    live = state["documents"]
    stored = (sum(live[d]["collection"] == shelf for d, shelf in gold.items()) if len(live) == len(gold)
              else None)
    return {"lanes": lanes, "stored_to_reference_shelf": stored, "bodies": len(live)}


def lifecycle(folder: Path) -> dict:
    latest = sorted(path for path in folder.glob("run-*") if (path / "raw.jsonl").is_file())
    if not latest:
        return {}
    checks = 0
    record_ok = record_planned = 0
    probes = defaultdict(lambda: [0, 0])
    for line in (latest[-1] / "raw.jsonl").read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("kind") != "checkpoint":
            continue
        checks += 1
        for name in ("disk_ok", "tree_ok", "yaml_ok"):
            record_planned += 1
            record_ok += bool(event["storage"].get(name))
        for scope, probe in event["vector"].items():
            probes[scope][1] += 1
            probes[scope][0] += bool(probe["verdict"])
    scoped = [probes[s] for s in ("source", "target", "root")]
    return {"checkpoints": checks, "record_passed": record_ok, "record_planned": record_planned,
            "scoped_passed": sum(p for p, _ in scoped), "scoped_planned": sum(n for _, n in scoped),
            "global_passed": probes["global"][0], "global_planned": probes["global"][1]}


def compare(label: str, recomputed, reported) -> list[str]:
    problems = []
    if isinstance(recomputed, dict):
        for name, value in recomputed.items():
            if isinstance(value, float):
                ok = abs(value - float(reported.get(name))) < 1e-6
            else:
                ok = reported.get(name) == value
            if not ok:
                problems.append(f"{label}/{name}: recomputed {value!r}, report {reported.get(name)!r}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--runs-root", default=None)
    args = parser.parse_args()
    if args.runs_root:
        root = Path(args.runs_root).resolve()
        c.run_dir = lambda run: root / "runs" / run
    run = c.run_dir(args.run)
    summary = load(run / "report/summary.json")
    fixture = load(c.FIXTURE)
    problems: list[str] = []

    for label, data in summary["replicates"].items():
        again = retrieval(run / "retrieval" / label, fixture)
        reported = {row["arm"]: row for row in data["arm_table"]}
        if set(again) != set(reported):
            problems.append(f"{label}: arms recomputed {sorted(again)} vs report {sorted(reported)}")
        for arm in sorted(set(again) & set(reported)):
            problems += compare(f"{label}/{arm}", again[arm], reported[arm])
        print(f"{label}: {len(again)} arms recomputed from raw trial rows")

    state = load(run / "filing/ingestion.json")
    if "assignment_comparison" in state:
        again = filing(state, fixture)
        reported = summary["filing"].get("lanes") or {}
        for lane, correct in again["lanes"].items():
            if lane in reported and reported[lane]["correct"] != correct:
                problems.append(f"filing/{lane}: recomputed {correct}, report {reported[lane]['correct']}")
        print(f"filing: lanes recomputed {again['lanes']}; bodies {again['bodies']}; "
              f"stored to the reference shelf {again['stored_to_reference_shelf']}")

    life = lifecycle(run / "lifecycle")
    if life and summary.get("lifecycle", {}).get("available"):
        totals = summary["lifecycle"]["totals"]
        visibility = summary["lifecycle"]["visibility"]
        pairs = [("record", life["record_passed"], totals["record"]["passed"]),
                 ("scoped", life["scoped_passed"],
                  sum(visibility[k]["passed"] for k in ("source", "target", "parent"))),
                 ("global", life["global_passed"], visibility["global"]["passed"])]
        for name, mine, theirs in pairs:
            if mine != theirs:
                problems.append(f"lifecycle/{name}: recomputed {mine}, report {theirs}")
        print(f"lifecycle: {life['checkpoints']} checkpoints; record {life['record_passed']}/"
              f"{life['record_planned']}; scoped {life['scoped_passed']}/{life['scoped_planned']}; "
              f"global {life['global_passed']}/{life['global_planned']}")

    scripts = summary.get("pipeline_scripts") or {}
    if not scripts.get("identical_across_stages"):
        problems.append("pipeline scripts changed between stages of this run")
    if not summary.get("frozen_inputs_intact"):
        problems.append("frozen inputs are not intact")
    for line in problems:
        print("MISMATCH", line)
    print("VERIFY OK" if not problems else f"VERIFY FAILED ({len(problems)})")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
