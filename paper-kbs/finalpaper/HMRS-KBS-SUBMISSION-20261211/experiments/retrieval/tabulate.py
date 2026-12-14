"""Tabulate a completed Dec10 retrieval run offline. Use --csv for a flat arm table."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean
from typing import Any

from evaluate import evaluate


HERE = Path(__file__).resolve().parent
# Mirror the experiment order without importing the live runner or its MCP dependencies.
ARMS = ("hierarchical", "faceted", "global", "no_shelf", "gate_rank", "ungated_short", "gate_short")
GATE_THRESHOLD = 0.5  # Same as the explicit threshold in run.py.
JsonObject = dict[str, Any]


def _coverage(expected: list[JsonObject], sources: list[JsonObject]) -> tuple[int, bool]:
    """Count literal gold passages on their named documents, never across spans."""
    texts = defaultdict(list)
    for source in sources:
        texts[source["doc"]].append(source["text"])
    hits = sum(any(gold["quote"] in text for text in texts[gold["doc"]]) for gold in expected)
    return hits, bool(expected) and hits == len(expected)


def _arm_row(arm: str, rows: list[JsonObject], report: JsonObject,
             doc_collection: dict[str, str]) -> JsonObject:
    n = len(rows)
    classes = report["by_question_class"]
    status_n = report["trials_by_expected_status"]
    coverage = Counter()
    modeled_calls = []
    for row in rows:
        gold = row["expected"]
        read = row["read_sources"]
        pack = row["evidence"]
        scope = set(row["selected_collections"])
        # Empty-gold questions are not routing successes.
        coverage["scope"] += bool(gold) and all(doc_collection[item["doc"]] in scope for item in gold)
        for key, sources in (("raw", read), ("pack", pack)):
            hits, all_hit = _coverage(gold, sources)
            coverage[f"{key}_passages"] += hits
            coverage[f"{key}_all"] += all_hit
            coverage[f"{key}_out_of_scope"] += any(s["doc"] not in row["allowed_scope"] for s in sources)
        calls = row["metrics"]["logical_tool_calls"]
        if type(calls) is not int or calls < 0:
            raise ValueError(f"{arm}/{row['question_id']}: invalid logical_tool_calls")
        modeled_calls.append(calls)

    return {
        "arm": arm,
        "n": n,
        "exact_answerable": report["answers"]["exact_complete_answers"],
        "n_answerable": status_n["complete"],
        "exact_all": report["answers"]["correct_responses"],
        "clear_absent": classes.get("absent", {}).get("answers", {}).get("correct_responses", 0),
        "n_absent": classes.get("absent", {}).get("trials", 0),
        "exact_restricted": classes.get("restricted", {}).get("answers", {}).get("correct_responses", 0),
        "n_restricted_simulated_acl": classes.get("restricted", {}).get("trials", 0),
        "n_gold_bearing_questions": report["evidence"]["trials_with_expected_passages"],
        "n_gold_passages": report["evidence"]["expected_passages"],
        "raw_read_named_gold_passages": coverage["raw_passages"],
        "presented_pack_named_gold_passages": coverage["pack_passages"],
        "raw_read_named_gold_all_questions": coverage["raw_all"],
        "presented_pack_named_gold_all_questions": coverage["pack_all"],
        "scope_routing_gold_all_questions": coverage["scope"],
        "raw_read_outside_simulated_acl_questions": coverage["raw_out_of_scope"],
        "presented_pack_outside_simulated_acl_questions": coverage["pack_out_of_scope"],
        "mean_read_chars": mean(sum(len(s["text"]) for s in row["read_sources"]) for row in rows),
        "mean_final_pack_chars": mean(sum(len(s["text"]) for s in row["evidence"]) for row in rows),
        "mean_logical_tool_calls_modeled_operations": mean(modeled_calls),
    }


def _gate_summary(gate_traces: JsonObject) -> JsonObject:
    status_counts = Counter({"scored_real_engine": 0, "skipped_no_input": 0,
                             "error": 0, "unknown": 0})
    by_question = {}
    all_scores = []
    for qid, trace in sorted(gate_traces.items()):
        if trace.get("error"):
            status = "error"
        elif trace.get("real_engine") is True:
            status = "scored_real_engine"
        elif trace.get("real_engine") is None and trace.get("candidate_count") == 0:
            status = "skipped_no_input"
        else:
            status = "unknown"
        status_counts[status] += 1
        records = trace.get("scores") or []
        values = [record.get("score") for record in records]
        scores = [score for score in values if type(score) in (int, float) and math.isfinite(score)]
        all_scores.extend(scores)
        candidate_count = trace.get("candidate_count")
        scored_count = trace.get("scored_count")
        by_question[qid] = {
            "score_status": status,
            "error": trace.get("error"),
            "candidate_count": candidate_count,
            "reported_scored_count": scored_count,
            "survivor_spans": len(trace.get("survivors", [])),
            "numeric_scores_logged": len(scores),
            "score_records_without_numeric_score": len(values) - len(scores),
            "numeric_score_count_matches_reported": len(scores) == scored_count if scored_count is not None else None,
            "below_threshold": sum(score < GATE_THRESHOLD for score in scores),
            "at_threshold": sum(score == GATE_THRESHOLD for score in scores),
            "above_threshold": sum(score > GATE_THRESHOLD for score in scores),
        }

    return {
        "description": ("One shared gate trace per question, not per gated arm. Score status is "
                        "inferred from trace fields. Threshold counts use logged numeric passage "
                        "scores; missing scores are not rejections. Survivors are before final packing."),
        "threshold": GATE_THRESHOLD,
        "score_status_counts": dict(status_counts),
        "reported_candidate_count_sum": sum(row["candidate_count"] or 0 for row in by_question.values()),
        "reported_scored_count_sum": sum(row["reported_scored_count"] or 0 for row in by_question.values()),
        "numeric_scores_logged": len(all_scores),
        "score_min": min(all_scores, default=None),
        "score_max": max(all_scores, default=None),
        **{key: sum(row[key] for row in by_question.values()) for key in
           ("survivor_spans", "score_records_without_numeric_score", "below_threshold",
            "at_threshold", "above_threshold")},
        "by_question": by_question,
    }


def _packing_sensitivity(rows: list[JsonObject], traces: JsonObject) -> JsonObject:
    results = []
    denominator = sum(len(row["expected"]) for row in rows)
    for budget in (900, 1200, 1800, 2600):
        for gated in (False, True):
            for shortest in (False, True):
                covered = 0
                truncated = 0
                for row in rows:
                    trace = traces[row["question_id"]]
                    spans = trace["survivors"] if gated else row["read_sources"]
                    if shortest:
                        spans = sorted(spans, key=lambda span: len(span["text"]))
                    remaining = budget
                    packed = []
                    for span in spans:
                        if remaining <= 0:
                            break
                        text = span["text"][:remaining]
                        packed.append({"doc": span["doc"], "text": text})
                        remaining -= len(text)
                    covered += _coverage(row["expected"], packed)[0]
                    truncated += sum(len(span["text"]) for span in spans) > budget
                results.append({"budget": budget, "gate": gated, "shortest_first": shortest,
                                "covered_named_gold": covered, "named_gold_total": denominator,
                                "rows_with_budget_exceeded": truncated})
    return {"endpoint": "post-hoc evidence-only replay; OMP answers were not regenerated", "rows": results}


def tabulate(rows: list[JsonObject], fixture: JsonObject, gate_traces: JsonObject) -> JsonObject:
    """Return evaluator results plus a labeled table from the complete raw trial grid."""
    report = evaluate(rows)
    fixture_questions = {q["id"]: q for q in fixture["questions"]}
    doc_collection = {doc["id"]: doc["collection"] for doc in fixture["documents"]}
    if not fixture_questions or set(gate_traces) != set(fixture_questions):
        raise ValueError("gate_traces must cover exactly the fixture questions")
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["arm"]].append(row)
    if set(grouped) != set(ARMS):
        raise ValueError(f"expected all seven arms; missing={sorted(set(ARMS) - grouped.keys())}, "
                         f"unexpected={sorted(grouped.keys() - set(ARMS))}")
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
                     "not the raw read pool. Error rows may have a prepared pack that was not sent. "
                     "Legacy evaluator evidence keys containing 'read' refer to this pack."),
        "status": ("Non-error statuses are model-reported; the runner copies answer.status to status. "
                   "Error is assigned by the runner; system and answer status are not independent checks."),
        "acl": "ACL is simulated by fixture scope; this is not a test of production authorization.",
        "exact_counts": ("Exact answerable is evaluator exact_complete_answers (expected complete). "
                         "Exact all is evaluator correct_responses. Clear absent and exact restricted "
                         "count evaluator correct_responses in their named classes."),
        "gold_counts": ("Named gold requires a case-sensitive literal gold quote on its annotated document. "
                        "Passage counts use n_gold_passages; all-gold question counts use "
                        "n_gold_bearing_questions. Routing counts require every gold document's fixture "
                        "collection to appear in selected_collections, whether or not it was retrieved."),
        "cost": ("Character counts are text-only, averaged over all rows. logical_tool_calls is a "
                 "modeled operation count, not actual per-arm network traffic or latency. "
                 "No per-arm network or latency measurements are reported."),
        "paired_comparisons": ("Evaluator results over matched question IDs: exact all and exact answerable. "
                               "Differences are left minus right; McNemar p-values are exact, two-sided, and unadjusted."),
    }
    report["arm_table"] = [_arm_row(arm, grouped[arm], report["arms"][arm], doc_collection) for arm in ARMS]
    report["gate"] = _gate_summary(gate_traces)
    report["packing_sensitivity"] = _packing_sensitivity(grouped["hierarchical"], gate_traces)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trials", type=Path, nargs="?", default=HERE / "trials.json")
    parser.add_argument("--fixture", type=Path, help="Default: fixture.json next to trials")
    parser.add_argument("--gate-traces", type=Path, help="Default: gate_traces.json next to trials")
    parser.add_argument("--output", type=Path, help="Default: summary.json next to trials")
    parser.add_argument("--csv", type=Path, nargs="?", const=Path("summary.csv"), metavar="PATH",
                        help="Also write a per-arm CSV (default: summary.csv next to JSON output)")
    args = parser.parse_args(argv)
    fixture_path = args.fixture or args.trials.with_name("fixture.json")
    gate_path = args.gate_traces or args.trials.with_name("gate_traces.json")
    output = args.output or args.trials.with_name("summary.json")
    csv_path = output.with_name("summary.csv") if args.csv == Path("summary.csv") else args.csv
    try:
        inputs = {p.resolve() for p in (args.trials, fixture_path, gate_path)}
        if output.resolve() in inputs or (csv_path and csv_path.resolve() in inputs | {output.resolve()}):
            raise ValueError("report paths must be distinct from inputs and each other")
        payload = json.loads(args.trials.read_bytes())
        metadata = payload if isinstance(payload, dict) else {}
        rows = metadata.get("trials") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise ValueError("trials must be a JSON array or an object with a trials array")
        fixture_bytes = fixture_path.read_bytes()
        fixture_hash = hashlib.sha256(fixture_bytes).hexdigest()
        if metadata.get("fixture_sha256") not in (None, fixture_hash):
            raise ValueError("fixture SHA-256 does not match trials metadata")
        report = tabulate(rows, json.loads(fixture_bytes), json.loads(gate_path.read_bytes()))
        report["provenance"] = {"model": metadata.get("model"), "fixture_sha256": fixture_hash}
        output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        if csv_path:
            with csv_path.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(report["arm_table"][0]))
                writer.writeheader()
                writer.writerows(report["arm_table"])
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
