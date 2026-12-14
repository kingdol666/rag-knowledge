"""Score a paired retrieval fixture offline using literal source passages.

Run ``python evaluate.py trials.json`` or pass raw rows to ``evaluate(rows)``.
The CLI accepts a JSON array or an object containing a ``trials`` array.
Each row has ``arm``, ``question_id``, ``question_class``, ``expected_status``,
``expected`` (a list of {doc, quote}), and optionally ``allowed_scope`` (a list
of document IDs). These fixture fields must agree across arms for each question.
There is one row per question and arm. Use stable document IDs across all fields.

Record the retrieval ``status``, ``evidence`` (a list of {doc, text} from actual
source reads), and ``answer`` ({status, claims: [{doc, quote}]}). Valid statuses
are complete, partial, not_found, and error. System error rows may omit evidence
or answer. Expected passages are all required for complete and are the observable
gold for partial, which can be empty. Expected passages are empty for not_found.

Optional ``metrics`` are seen_source_bytes, total_source_chars, calls (actual
MCP calls), wall_seconds, model_calls, returned_evidence_chars, and
model_prompt_chars. Reported measures have separate denominators and are taken
from the runner, so missing measurements are not imputed.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


JsonObject = dict[str, Any]
Passage = tuple[str, str]
EXPECTED_STATUSES = ("complete", "partial", "not_found")
SYSTEM_STATUSES = (*EXPECTED_STATUSES, "error")
ANSWER_STATUSES = (*SYSTEM_STATUSES, "missing")
METRICS = {
    "seen_source_bytes": int,
    "total_source_chars": int,
    "calls": int,
    "wall_seconds": float,
    "model_calls": int,
    "returned_evidence_chars": int,
    "model_prompt_chars": int,
}


@dataclass(frozen=True)
class Question:
    question_class: str
    expected_status: str
    expected: frozenset[Passage]
    allowed_scope: frozenset[str] | None


def _object(value: Any, field: str) -> JsonObject:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _array(value: Any, field: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array")
    return value


def _string(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ValueError(f"{field} must be {'a' if allow_empty else 'a nonempty'} string")
    return value


def _status(value: Any, field: str, allowed: tuple[str, ...]) -> str:
    status = _string(value, field)
    if status not in allowed:
        raise ValueError(f"{field} must be one of {', '.join(allowed)}")
    return status


def _passages(value: Any, field: str, content_key: str) -> list[Passage]:
    passages = []
    for index, item in enumerate(_array(value, field)):
        name = f"{field}[{index}]"
        passage = _object(item, name)
        doc = _string(passage.get("doc"), f"{name}.doc")
        content = _string(passage.get(content_key), f"{name}.{content_key}",
                          allow_empty=content_key == "text")
        passages.append((doc, content))
    return passages


def _question(row: JsonObject) -> Question:
    question_class = _string(row.get("question_class"), "question_class")
    status = _status(row.get("expected_status"), "expected_status", EXPECTED_STATUSES)
    passages = _passages(row.get("expected"), "expected", "quote")
    expected = frozenset(passages)
    if len(expected) != len(passages):
        raise ValueError("expected contains a duplicate doc/quote pair")
    if status == "complete" and not expected:
        raise ValueError("complete questions require at least one expected passage")
    if status == "not_found" and expected:
        raise ValueError("not_found questions require an empty expected array")

    scope = None
    if row.get("allowed_scope") is not None:
        scope = frozenset(_string(doc, "allowed_scope document ID")
                          for doc in _array(row["allowed_scope"], "allowed_scope"))
        if any(doc not in scope for doc, _ in expected):
            raise ValueError("expected contains a document outside allowed_scope")
    return Question(question_class, status, expected, scope)


def _metrics(value: Any) -> JsonObject:
    raw = _object(value, "metrics")
    metrics = {}
    for name, kind in METRICS.items():
        number = raw.get(name)
        if number is None:
            continue
        if kind is int:
            valid = type(number) is int and number >= 0
        else:
            valid = (type(number) in (int, float) and number >= 0
                     and (type(number) is int or math.isfinite(number)))
        if not valid:
            raise ValueError(f"metrics.{name} must be a nonnegative finite {kind.__name__}")
        metrics[name] = number
    return metrics


def _outcome(system_status: str, answer_status: str, correct: bool, wrong_source: bool) -> str:
    if system_status == "error":
        return "system_error"
    if answer_status == "error":
        return "answer_error"
    if correct:
        return f"correct_{answer_status}"
    if wrong_source:
        return "wrong_source"
    return f"incorrect_{answer_status}"


def _score(row: JsonObject, question: Question) -> JsonObject:
    system_status = _status(row.get("status"), "status", SYSTEM_STATUSES)
    failed = system_status == "error"
    evidence = _passages(row.get("evidence", [] if failed else None), "evidence", "text")
    if failed and row.get("answer") is None:
        answer_status, claims = "missing", []
    else:
        answer = _object(row.get("answer"), "answer")
        answer_status = _status(answer.get("status"), "answer.status", SYSTEM_STATUSES)
        claims = _passages(answer.get("claims", [] if answer_status == "error" else None),
                           "answer.claims", "quote")

    texts_by_doc = defaultdict(list)
    for doc, text in evidence:
        texts_by_doc[doc].append(text)
    gold_docs_by_quote = defaultdict(set)
    for doc, quote in question.expected:
        gold_docs_by_quote[quote].add(doc)

    scope = question.allowed_scope
    gold_docs = {doc for doc, _ in question.expected}
    covered = {(doc, quote) for doc, quote in question.expected
               if any(quote in text for text in texts_by_doc.get(doc, []))}
    wrong_source_quotes = {
        quote for quote, expected_docs in gold_docs_by_quote.items()
        if any(doc not in expected_docs and any(quote in text for text in texts)
               for doc, texts in texts_by_doc.items())
    }

    supported = set()
    out_of_scope_claims = wrong_gold_source_claims = 0
    non_gold_document_claims = unsupported_claims = 0
    for doc, quote in claims:
        out_of_scope = scope is not None and doc not in scope
        wrong_gold_source = quote in gold_docs_by_quote and doc not in gold_docs_by_quote[quote]
        out_of_scope_claims += out_of_scope
        wrong_gold_source_claims += wrong_gold_source
        non_gold_document_claims += bool(gold_docs) and doc not in gold_docs
        if not out_of_scope and any(quote in text for text in texts_by_doc.get(doc, [])):
            supported.add((doc, quote))
        else:
            unsupported_claims += 1

    system_status_correct = system_status == question.expected_status
    answer_status_correct = answer_status == question.expected_status
    exact_answer = (not failed and answer_status_correct and set(claims) == question.expected
                    and unsupported_claims == 0)
    correct_response = system_status_correct and exact_answer
    wrong_source = bool(out_of_scope_claims or wrong_gold_source_claims or non_gold_document_claims)
    return {
        "question_class": question.question_class,
        "expected_status": question.expected_status,
        "system_status": system_status,
        "answer_status": answer_status,
        "outcome": _outcome(system_status, answer_status, correct_response, wrong_source),
        "system_status_correct": system_status_correct,
        "answer_status_correct": answer_status_correct,
        "exact_answer": exact_answer,
        "correct_response": correct_response,
        "expected_passages": len(question.expected),
        "expected_passages_read": len(covered),
        "all_expected_passages_read": bool(question.expected) and covered == question.expected,
        "wrong_source_quote_matches": len(wrong_source_quotes),
        "out_of_scope_reads": sum(scope is not None and doc not in scope for doc, _ in evidence),
        "reported_claims": len(claims),
        "expected_claims_supported": len(supported & question.expected),
        "out_of_scope_claims": out_of_scope_claims,
        "wrong_gold_source_claims": wrong_gold_source_claims,
        "non_gold_document_claims": non_gold_document_claims,
        "unsupported_claims": unsupported_claims,
        "supported_non_gold_claims": len(supported - question.expected),
        "metrics": _metrics(row.get("metrics", {})),
    }


def _rate(count: int, denominator: int) -> float | None:
    return count / denominator if denominator else None


def _summarize(rows: list[JsonObject]) -> JsonObject:
    by_status = {status: [row for row in rows if row["expected_status"] == status]
                 for status in EXPECTED_STATUSES}
    expected_count = sum(row["expected_passages"] for row in rows)
    with_expected = sum(row["expected_passages"] > 0 for row in rows)
    passages_read = sum(row["expected_passages_read"] for row in rows)
    all_read = sum(row["all_expected_passages_read"] for row in rows)
    correct = sum(row["correct_response"] for row in rows)
    exact_complete = sum(row["exact_answer"] for row in by_status["complete"])
    metrics = {}
    for name in METRICS:
        values = [row["metrics"][name] for row in rows if name in row["metrics"]]
        metrics[name] = {
            "measured_trials": len(values),
            "missing_trials": len(rows) - len(values),
            "sum": sum(values) if values else None,
            "mean": statistics.mean(values) if values else None,
            "median": statistics.median(values) if values else None,
        }

    status_counts = {}
    for expected_status, group in by_status.items():
        system = Counter(row["system_status"] for row in group)
        answer = Counter(row["answer_status"] for row in group)
        status_counts[expected_status] = {
            "trials": len(group),
            "system": {status: system[status] for status in SYSTEM_STATUSES},
            "answer": {status: answer[status] for status in ANSWER_STATUSES},
            "correct_responses": sum(row["correct_response"] for row in group),
        }

    return {
        "trials": len(rows),
        "trials_by_expected_status": {status: len(group) for status, group in by_status.items()},
        "outcomes": dict(Counter(row["outcome"] for row in rows)),
        "status_by_expected_status": status_counts,
        "evidence": {
            "expected_passages": expected_count,
            "expected_passages_read": passages_read,
            "passage_coverage": _rate(passages_read, expected_count),
            "trials_with_expected_passages": with_expected,
            "trials_reading_all_expected_passages": all_read,
            "all_expected_passages_rate": _rate(all_read, with_expected),
            "trials_with_wrong_source_quote_matches": sum(row["wrong_source_quote_matches"] > 0 for row in rows),
            "trials_with_out_of_scope_reads": sum(row["out_of_scope_reads"] > 0 for row in rows),
        },
        "answers": {
            "correct_responses": correct,
            "correct_response_rate": _rate(correct, len(rows)),
            "exact_complete_answers": exact_complete,
            "exact_complete_answer_rate": _rate(exact_complete, len(by_status["complete"])),
            "reported_claims": sum(row["reported_claims"] for row in rows),
            "expected_claims_supported": sum(row["expected_claims_supported"] for row in rows),
            "trials_with_wrong_gold_source_claims": sum(row["wrong_gold_source_claims"] > 0 for row in rows),
            "trials_with_non_gold_document_claims": sum(row["non_gold_document_claims"] > 0 for row in rows),
            "trials_with_out_of_scope_claims": sum(row["out_of_scope_claims"] > 0 for row in rows),
            "trials_with_unsupported_claims": sum(row["unsupported_claims"] > 0 for row in rows),
            "trials_with_supported_non_gold_claims": sum(row["supported_non_gold_claims"] > 0 for row in rows),
        },
        "metrics": metrics,
    }


def _paired(left: dict[str, JsonObject], right: dict[str, JsonObject],
            question_ids: Iterable[str], endpoint: str) -> JsonObject:
    counts = Counter((left[qid][endpoint], right[qid][endpoint]) for qid in question_ids)
    left_only = counts[True, False]
    right_only = counts[False, True]
    discordant = left_only + right_only
    pairs = sum(counts.values())
    p_value = None
    if pairs:
        tail = sum(math.comb(discordant, k) for k in range(min(left_only, right_only) + 1))
        p_value = min(1.0, (2 * tail) / (2 ** discordant))
    return {
        "paired_questions": pairs,
        "both_success": counts[True, True],
        "left_success_only": left_only,
        "right_success_only": right_only,
        "both_failure": counts[False, False],
        "paired_success_rate_difference_left_minus_right": _rate(left_only - right_only, pairs),
        "mcnemar_exact_two_sided_p_unadjusted": p_value,
    }


def evaluate(rows: Iterable[JsonObject]) -> JsonObject:
    """Validate raw rows and return JSON-serializable trial, arm, and paired results."""
    questions: dict[str, Question] = {}
    arms: dict[str, dict[str, JsonObject]] = defaultdict(dict)
    for index, value in enumerate(rows, start=1):
        try:
            row = _object(value, "trial")
            arm = _string(row.get("arm"), "arm")
            question_id = _string(row.get("question_id"), "question_id")
            if question_id in arms[arm]:
                raise ValueError(f"duplicate trial for {arm!r}, {question_id!r}")
            question = _question(row)
            if question_id in questions and questions[question_id] != question:
                raise ValueError(f"fixture fields disagree across arms for {question_id!r}")
            arms[arm][question_id] = _score(row, question)
            questions[question_id] = question
        except ValueError as error:
            raise ValueError(f"trial row {index}: {error}") from error

    arm_reports = {}
    question_classes = sorted({question.question_class for question in questions.values()})
    for arm, scores in sorted(arms.items()):
        by_class = defaultdict(list)
        for score in scores.values():
            by_class[score["question_class"]].append(score)
        arm_reports[arm] = {
            **_summarize(list(scores.values())),
            "missing_question_ids": sorted(questions.keys() - scores.keys()),
            "by_question_class": {name: _summarize(by_class[name]) for name in question_classes},
        }

    comparisons = []
    for left_arm, right_arm in itertools.combinations(sorted(arms), 2):
        left, right = arms[left_arm], arms[right_arm]
        paired_ids = left.keys() & right.keys()
        complete_ids = [qid for qid in paired_ids if questions[qid].expected_status == "complete"]
        comparisons.append({
            "left_arm": left_arm,
            "right_arm": right_arm,
            "missing_left_question_ids": sorted(right.keys() - left.keys()),
            "missing_right_question_ids": sorted(left.keys() - right.keys()),
            "correct_response": _paired(left, right, paired_ids, "correct_response"),
            "exact_complete_answer": _paired(left, right, complete_ids, "exact_answer"),
        })

    return {
        "scoring": {
            "method": "Automated comparison with preannotated fixture passages.",
            "passage_coverage": "Case-sensitive literal substring in one read on the expected document.",
            "exact_answer": "Matching answer status and exact gold doc/quote set, with every claim in one recorded read on its cited document and within scope. Errors are failures.",
            "correct_response": "Exact answer and matching system status.",
            "wrong_source": "A claim attributed outside scope, to a non-gold document when gold exists, or to the wrong document for a canonical quote.",
            "limitation": "Semantically equivalent wording or alternative source spans can score as failures. Human validation is outside this evaluation.",
            "paired_analysis": "Shared question IDs only. Exact two-sided McNemar p-values are unadjusted.",
        },
        "fixture_questions_observed": len(questions),
        "arms": arm_reports,
        "paired_comparisons": comparisons,
        "trials": [{"arm": arm, "question_id": qid, **score}
                   for arm, scores in sorted(arms.items()) for qid, score in sorted(scores.items())],
    }


def main(argv: list[str] | None = None) -> int:
    """Read trial JSON and write the evaluation as JSON."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("trials", help="Path to trial JSON, or - for stdin")
    parser.add_argument("--output", type=Path, help="Path for report JSON (default: stdout)")
    args = parser.parse_args(argv)
    try:
        data = sys.stdin.buffer.read() if args.trials == "-" else Path(args.trials).read_bytes()
        payload = json.loads(data)
        rows = payload.get("trials") if isinstance(payload, dict) else payload
        report = json.dumps(evaluate(_array(rows, "trials")), indent=2, allow_nan=False) + "\n"
        if args.output:
            args.output.write_text(report, encoding="utf-8")
        else:
            sys.stdout.write(report)
    except (OSError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
