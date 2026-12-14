"""Tabulate the recorded seven-arm run together with the E9 scope-verification arm.

``tabulate.py`` deliberately refuses an eighth arm, so this script reuses its
per-arm and gate helpers and adds the fallback rows before scoring. Everything
else -- the fixture cross-check, the rubric text, the packing replay -- is the
recorded definition, unchanged.

Run ``python tabulate_fallback.py``. It writes summary-fallback.json and
summary-fallback.csv next to the recorded summary.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import defaultdict
from pathlib import Path

import tabulate as base
from evaluate import evaluate

HERE = Path(__file__).resolve().parent
ARMS = (*base.ARMS, "fallback")


def _cumulative_chars(rows):
    """Source characters the arm actually pulled, counting a re-read twice.

    The recorded arms read each document once, so this equals the per-arm read
    total there. The fallback arm re-reads documents its second pass selects
    again, so its read-source total understates the pass-one plus pass-two cost.
    """
    return sum(row["metrics"]["total_source_chars"] for row in rows) / len(rows)


def _scope_funnel(routes, fixture):
    """Stage-wise coverage of the annotated gold collections for every question."""
    doc_collection = {doc["id"]: doc["collection"] for doc in fixture["documents"]}
    parent_of = {item["id"]: item["parent"] for item in fixture["collections"]}
    rows = []
    for question in fixture["questions"]:
        gold = {doc_collection[item["doc"]] for item in question["expected"]}
        if not gold:
            continue
        route = routes[question["id"]]
        gold_parents = {parent_of[collection] for collection in gold}
        rows.append({
            "question_id": question["id"],
            "question_class": question["question_class"],
            "gold_collections": sorted(gold),
            "gold_parents": sorted(gold_parents),
            "selected_parents": route["parents"],
            "hierarchical_leaves": route["hierarchical"],
            "faceted_leaves": route["faceted"],
            "parent_stage_covers_gold": gold_parents <= set(route["parents"]),
            "hierarchical_covers_gold": gold <= set(route["hierarchical"]),
            "faceted_covers_gold": gold <= set(route["faceted"]),
        })
    unrestricted = [row for row in rows if row["question_class"] != "restricted"]

    def stage(group, key):
        return sum(row[key] for row in group)

    return {
        "definition": ("A stage covers a question when every annotated gold document's fixture "
                       "collection is inside the leaves that stage selected. The parent stage is "
                       "the catalogue-first decision recorded in routes.json; the leaf stage is the "
                       "final scope handed to search."),
        "restricted_note": ("Restricted questions record an empty parent list by design: the access "
                            "mask is known to the client, so the policy starts from the allowed "
                            "leaf and skips the catalogue stage. They are excluded from the stage "
                            "funnel and reported separately."),
        "gold_bearing_questions": len(rows),
        "unrestricted_gold_bearing_questions": len(unrestricted),
        "parent_stage_covers_gold": stage(unrestricted, "parent_stage_covers_gold"),
        "hierarchical_covers_gold": stage(unrestricted, "hierarchical_covers_gold"),
        "faceted_covers_gold": stage(unrestricted, "faceted_covers_gold"),
        "restricted_leaf_covers_gold": stage([row for row in rows if row["question_class"] == "restricted"],
                                             "hierarchical_covers_gold"),
        "restricted_gold_bearing_questions": len(rows) - len(unrestricted),
        "lost_at_parent_stage": [row["question_id"] for row in unrestricted
                                 if not row["parent_stage_covers_gold"]],
        "lost_at_leaf_stage": [row["question_id"] for row in unrestricted
                               if row["parent_stage_covers_gold"]
                               and not row["hierarchical_covers_gold"]],
        "by_question": rows,
    }


def _verification_cost(recorded_rows, fallback_rows, trace):
    """Source characters the verification pass costs, under two caching assumptions.

    The second pass selects documents again and issues a read for each pick. A
    document already read in the first pass may be served from cache or fetched
    again; the recorded per-arm character metric counts it once, so it is the
    cached lower bound.
    """
    first_pass = {(row["arm"], row["question_id"]): row for row in recorded_rows}
    cached = reissued = 0
    expanded = 0
    for row in fallback_rows:
        qid = row["question_id"]
        detail = trace["questions"][qid]
        first_chars = sum(len(source["text"])
                          for source in first_pass[("hierarchical", qid)]["read_sources"])
        if detail["expanded"]:
            expanded += 1
            pass_two = sum(len(source["text"]) for source in row["read_sources"])
            cached += first_chars + detail["added_source_chars"]
            reissued += first_chars + pass_two
        else:
            cached += first_chars
            reissued += first_chars
    questions = len(fallback_rows)
    return {
        "questions": questions,
        "expanded_questions": expanded,
        "cached_reread_mean_source_chars": cached / questions,
        "reissued_reread_mean_source_chars": reissued / questions,
        "note": ("cached counts a re-selected document once; reissued counts the second read "
                 "again. The recorded mean_cumulative_source_chars is the cached bound."),
    }


def tabulate(rows, fixture, gate_traces, routes, trace=None):
    report = evaluate(rows)
    fixture_questions = {q["id"]: q for q in fixture["questions"]}
    doc_collection = {doc["id"]: doc["collection"] for doc in fixture["documents"]}
    if not fixture_questions or set(gate_traces) != set(fixture_questions):
        raise ValueError("gate_traces must cover exactly the fixture questions")
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["arm"]].append(row)
    if set(grouped) != set(ARMS):
        raise ValueError(f"expected all eight arms; got {sorted(grouped)}")
    for arm, arm_rows in grouped.items():
        ids = {row["question_id"] for row in arm_rows}
        if ids != fixture_questions.keys():
            raise ValueError(f"{arm}: missing={sorted(fixture_questions.keys() - ids)}, "
                             f"unexpected={sorted(ids - fixture_questions.keys())}")
    for row in rows:
        question = fixture_questions[row["question_id"]]
        expected_status = {"answered": "complete"}.get(question["expected_status"], question["expected_status"])
        expected = {(item["doc"], item["quote"]) for item in question["expected"]}
        if (row["expected_status"] != expected_status or row["question_class"] != question["question_class"]
                or {(item["doc"], item["quote"]) for item in row["expected"]} != expected):
            raise ValueError(f"{row['question_id']}: trial annotations disagree with the fixture")
        if any(doc not in doc_collection for doc, _ in expected):
            raise ValueError(f"{row['question_id']}: unknown gold document in fixture")

    report["scoring"].update({
        "passage_coverage": "Case-sensitive literal substring in a single prepared pack span on the named document.",
        "exact_answer": ("Matching model-reported answer status and exact gold doc/quote set; "
                         "each claim must be in one presented pack span on its cited document and within simulated ACL scope. Errors fail."),
        "correct_response": "Exact answer plus matching evaluator system status (copied from the answer by this runner).",
    })
    report["interpretation"] = {
        "evidence": ("Evaluator evidence is the final pack prepared for presentation to the answer model, "
                     "not the raw read pool. Error rows may have a prepared pack that was not sent."),
        "status": ("Non-error statuses are model-reported; the runner copies answer.status to status. "
                   "Error is assigned by the runner; system and answer status are not independent checks."),
        "acl": "ACL is simulated by fixture scope; this is not a test of production authorization.",
        "fallback_arm": ("The fallback arm reuses the recorded catalogue-first first pass verbatim. Only "
                         "unrestricted questions whose first-pass status was not complete were expanded, "
                         "so unexpanded rows are byte-identical to the hierarchical rows. Expanded rows "
                         "carry the second-pass scope, reads, pack and answer. added_tool_calls is a modeled "
                         "operation count for the expansion pass and excludes model invocations."),
        "cost": ("Character counts are text-only, averaged over all rows. logical_tool_calls is a modeled "
                 "operation count, not actual per-arm network traffic or latency."),
        "paired_comparisons": ("Evaluator results over matched question IDs. Differences are left minus "
                               "right; McNemar p-values are exact, two-sided, and unadjusted."),
    }
    report["arm_table"] = [base._arm_row(arm, grouped[arm], report["arms"][arm], doc_collection)
                           for arm in ARMS]
    for row, arm in zip(report["arm_table"], ARMS):
        row["mean_cumulative_source_chars"] = _cumulative_chars(grouped[arm])
    report["scope_funnel"] = _scope_funnel(routes, fixture)
    if trace is not None:
        report["verification_cost"] = _verification_cost(
            [row for row in rows if row["arm"] == "hierarchical"],
            [row for row in rows if row["arm"] == "fallback"], trace)
    report["gate"] = base._gate_summary(gate_traces)
    report["packing_sensitivity"] = base._packing_sensitivity(grouped["hierarchical"], gate_traces)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--recorded", type=Path, default=HERE / "trials.json")
    parser.add_argument("--fallback", type=Path, default=HERE / "trials-fallback.json")
    parser.add_argument("--fixture", type=Path, default=HERE / "fixture.json")
    parser.add_argument("--gate-traces", type=Path, default=HERE / "gate_traces.json")
    parser.add_argument("--routes", type=Path, default=HERE / "routes.json")
    parser.add_argument("--trace", type=Path, default=HERE / "fallback-trace.json")
    parser.add_argument("--output", type=Path, default=HERE / "summary-fallback.json")
    parser.add_argument("--csv", type=Path, default=HERE / "summary-fallback.csv")
    args = parser.parse_args(argv)
    try:
        recorded = json.loads(args.recorded.read_bytes())
        fallback = json.loads(args.fallback.read_bytes())
        fixture_bytes = args.fixture.read_bytes()
        fixture_hash = hashlib.sha256(fixture_bytes).hexdigest()
        for name, payload in (("recorded", recorded), ("fallback", fallback)):
            if payload.get("fixture_sha256") not in (None, fixture_hash):
                raise ValueError(f"{name} fixture SHA-256 does not match fixture.json")
        rows = recorded["trials"] + fallback["trials"]
        report = tabulate(rows, json.loads(fixture_bytes), json.loads(args.gate_traces.read_bytes()),
                          json.loads(args.routes.read_bytes()),
                          json.loads(args.trace.read_bytes()))
        report["provenance"] = {
            "model": recorded.get("model"),
            "fixture_sha256": fixture_hash,
            "recorded_trials_sha256": hashlib.sha256(args.recorded.read_bytes()).hexdigest(),
            "fallback_trials_sha256": hashlib.sha256(args.fallback.read_bytes()).hexdigest(),
        }
        args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        with args.csv.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(report["arm_table"][0]))
            writer.writeheader()
            writer.writerows(report["arm_table"])
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
