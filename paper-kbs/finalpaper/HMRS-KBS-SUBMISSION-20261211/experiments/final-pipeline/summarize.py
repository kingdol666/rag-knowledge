#!/usr/bin/env python3
"""S6 — summary tables, paired tests and intervals for one pipeline run.

Offline: reads runs/<name>/ only. The recorded evaluator, per-arm row builder,
scope funnel, verification-cost, gate and packing helpers are loaded in place
and used unchanged. Writes report/summary.json, report/arm_table.csv,
report/filing.csv, report/REPORT.md and report/SHA256SUMS.

Run with the kb-mcp Python environment:  summarize.py --run <name>
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402
import render_report  # noqa: E402

ev = c.load_canonical("evaluate", "retrieval/evaluate.py")
tab = c.load_canonical("tabulate", "retrieval/tabulate.py")
tf = c.load_canonical("tabulate_fallback", "retrieval/tabulate_fallback.py")

CORE = ("hierarchical", "faceted", "global", "no_shelf", "gate_rank", "ungated_short",
        "gate_short", "fallback")
ABLATION = ("parent_top1", "fallback_global")
BASELINE = ("bm25_flat", "rrf_flat")
UPPER = ("full_context",)
ORDER = (*CORE, *ABLATION, *BASELINE, *UPPER)
PAIRS = (("hierarchical", "faceted"), ("hierarchical", "global"), ("hierarchical", "fallback"),
         ("hierarchical", "parent_top1"), ("fallback", "fallback_global"), ("global", "bm25_flat"),
         ("global", "rrf_flat"), ("faceted", "rrf_flat"), ("hierarchical", "no_shelf"),
         ("hierarchical", "gate_rank"), ("gate_rank", "ungated_short"),
         ("gate_short", "ungated_short"))
REFERENCES = {
    "recorded_20261210": c.CANON / "retrieval" / "summary-fallback.json",
    "replication_20261212": (c.REPO / "paper-kbs/finalpaper/HMRS-KBS-SUBMISSION-REVIEW-20261210"
                             / "experiments/retrieval-accept-20261212/summary-fallback.json"),
}
LIFECYCLE_STAGES = ("empty", "save_return", "save_settled", "save_explicit", "rename_native",
                    "rename_forced", "move_native", "move_forced", "delete_native", "delete_forced")
PORTS_ORDER = ("web", "backend", "mcp", "neo4j", "laya")


def _optional(path: Path):
    return c.load_json(path) if Path(path).is_file() else None


def _norm(value) -> str:
    return str(value or "").replace("\\", "/").casefold()


def _pack(spans, budget: int = 2600):
    """The recorded read-order packing, repeated here so the summary stays offline."""
    result, left = [], budget
    for span in spans:
        if left <= 0:
            break
        text = span["text"][:left]
        result.append({"doc": span["doc"], "text": text})
        left -= len(text)
    return result


def _covered(expected, spans) -> int:
    return sum(any(gold["quote"] in span["text"] for span in spans if span["doc"] == gold["doc"])
               for gold in expected)


def gate_sweep(rows, gate, ingestion) -> dict:
    """Evidence-only replay: admission from 0.0 to 0.7 over the catalogue-first read pools."""
    by_path = {_norm(doc["path"]): key for key, doc in ingestion["documents"].items()}
    total = sum(len(row["expected"]) for row in rows)
    recorded = sum(len(trace.get("survivors", [])) for trace in gate.values())
    table, replayed_at_half, identical = [], 0, 0
    for threshold in (0.0, 0.3, 0.4, 0.5, 0.6, 0.7):
        covered = chars = survivors = 0
        for row in rows:
            trace = gate[row["question_id"]]
            texts = {source["doc"]: source["text"] for source in row["read_sources"]}
            order = {source["doc"]: index for index, source in enumerate(row["read_sources"])}
            spans = []
            for record in trace.get("scores") or []:
                doc = by_path.get(_norm(record.get("doc_path")))
                score = record.get("score")
                if doc is None or not isinstance(score, (int, float)) or score < threshold:
                    continue
                body = texts.get(doc, "")
                spans.append({"doc": doc, "score": score,
                              "text": body[record.get("start_char", 0):record.get("end_char", len(body))]})
            spans.sort(key=lambda span: order.get(span["doc"], 99))
            packed = _pack(spans)
            covered += _covered(row["expected"], packed)
            chars += sum(len(span["text"]) for span in packed)
            survivors += len(spans)
            if threshold == 0.5:
                live = {(span["doc"], span["text"]) for span in trace.get("survivors", [])}
                replayed_at_half += len(live)
                identical += len(live & {(span["doc"], span["text"]) for span in spans})
        table.append({"threshold": threshold, "covered_named_gold": covered, "named_gold_total": total,
                      "survivors": survivors, "mean_pack_chars": round(chars / len(rows), 1)})
    return {"endpoint": ("post-hoc evidence-only replay over the catalogue-first read pools; "
                         "answers were not regenerated"),
            "recorded_survivors_at_0_5": recorded,
            "replay_matches_recorded_survivors": identical == recorded,
            "rows": table}


def _safe_trace(trace: dict) -> dict:
    copy = json.loads(json.dumps(trace))
    for detail in copy["questions"].values():
        detail.setdefault("added_source_chars", 0)
    return copy


def expectations(grouped, funnel, table, homes) -> list[dict]:
    arms = {row["arm"]: row for row in table}
    out = []
    unrestricted = funnel["unrestricted_gold_bearing_questions"]
    out.append({
        "id": 3, "holds": funnel["hierarchical_covers_gold"] < funnel["faceted_covers_gold"],
        "observed": {"parent_stage": funnel["parent_stage_covers_gold"],
                     "hierarchical_leaf_scope": funnel["hierarchical_covers_gold"],
                     "flat_facets": funnel["faceted_covers_gold"], "questions": unrestricted,
                     "lost_at_parent_stage": funnel["lost_at_parent_stage"],
                     "lost_at_leaf_stage": funnel["lost_at_leaf_stage"]}})
    out.append({
        "id": 4, "holds": arms["hierarchical"]["exact_answerable"] <= max(
            arms["faceted"]["exact_answerable"], arms["global"]["exact_answerable"]),
        "observed": {arm: arms[arm]["exact_answerable"] for arm in ("hierarchical", "faceted", "global")}})
    lost = []
    for row in grouped["hierarchical"]:
        gold = {homes[item["doc"]] for item in row["expected"]}
        if gold and row["question_class"] != "restricted" and not gold <= set(row["selected_collections"]):
            lost.append({"question_id": row["question_id"], "status": row["status"],
                         "reads": len(row["read_sources"]), "errors": row["errors"],
                         "silently_complete": row["status"] == "complete"})
    out.append({"id": 5, "holds": bool(lost) and not any(x["silently_complete"] for x in lost),
                "observed": lost})
    out.append({
        "id": 6, "holds": arms["fallback"]["clear_absent"] == arms["fallback"]["n_absent"]
        and arms["fallback"]["exact_answerable"] >= arms["hierarchical"]["exact_answerable"],
        "observed": {"hierarchical_exact": arms["hierarchical"]["exact_answerable"],
                     "fallback_exact": arms["fallback"]["exact_answerable"],
                     "absent_still_not_found": f"{arms['fallback']['clear_absent']}/{arms['fallback']['n_absent']}"}})
    pack = {arm: arms[arm]["presented_pack_named_gold_passages"]
            for arm in ("hierarchical", "ungated_short", "gate_rank", "gate_short")}
    out.append({"id": 7, "holds": pack["gate_rank"] < pack["hierarchical"], "observed": pack})
    return out


def replicate(run: str, rep: int) -> dict:
    folder = c.run_dir(run) / "retrieval" / f"rep{rep}"
    fixture = c.load_json(folder / "fixture.json")
    gate = c.load_json(folder / "gate_traces.json")
    routes = c.load_json(folder / "routes.json")
    ingestion = c.load_json(folder / "ingestion.json")
    rows = list(c.load_json(folder / "trials.json")["trials"])
    rows += c.load_json(folder / "trials-fallback.json")["trials"]
    extra = _optional(folder / "trials-fallback_global.json")
    if extra:
        rows += extra["trials"]
    upper = _optional(folder / "trials-full_context.json")
    if upper:
        rows += upper["trials"]
    report = ev.evaluate(rows)
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["arm"]].append(row)
    questions = {q["id"] for q in fixture["questions"]}
    for arm, arm_rows in grouped.items():
        c.require({row["question_id"] for row in arm_rows} == questions,
                  f"rep{rep}/{arm}: the arm does not cover every question exactly once")
    homes = {doc["id"]: doc["collection"] for doc in fixture["documents"]}
    table = []
    for arm in ORDER:
        if arm in grouped:
            item = tab._arm_row(arm, grouped[arm], report["arms"][arm], homes)
            item["mean_cumulative_source_chars"] = tf._cumulative_chars(grouped[arm])
            item["exact_answerable_wilson95"] = c.wilson(item["exact_answerable"], item["n_answerable"])
            item["error_rows"] = sum(row["status"] == "error" for row in grouped[arm])
            table.append(item)
    report["arm_table"] = table
    funnel = tf._scope_funnel(routes, fixture)
    top1 = _optional(folder / "routes-parent_top1.json")
    if top1:
        unrestricted = [row for row in funnel["by_question"] if row["question_class"] != "restricted"]
        funnel["parent_top1_covers_gold"] = sum(
            set(row["gold_collections"]) <= set(top1[row["question_id"]]["scope"]) for row in unrestricted)
        funnel["parent_top1_lost"] = [row["question_id"] for row in unrestricted
                                      if not set(row["gold_collections"]) <= set(top1[row["question_id"]]["scope"])]
    report["scope_funnel"] = funnel
    report["verification_cost"] = {
        "facet_union": tf._verification_cost(
            grouped["hierarchical"], grouped["fallback"],
            _safe_trace(c.load_json(folder / "fallback-trace.json"))),
        "global": tf._verification_cost(
            grouped["hierarchical"], grouped["fallback_global"],
            _safe_trace(c.load_json(folder / "fallback_global-trace.json")))
        if "fallback_global" in grouped else None}
    report["gate"] = tab._gate_summary(gate)
    report["packing_sensitivity"] = tab._packing_sensitivity(grouped["hierarchical"], gate)
    report["gate_threshold_sweep"] = gate_sweep(grouped["hierarchical"], gate, ingestion)
    order = _optional(folder / "verifier-order.json")
    report["verifier_order"] = order["summary"] if order else None
    paired = {(item["left_arm"], item["right_arm"]): item for item in report["paired_comparisons"]}
    report["paired_comparisons"] = [paired[pair] for pair in PAIRS if pair in paired]
    report["expectations"] = expectations(grouped, funnel, table, homes)
    report["trials"] = None
    del report["trials"]
    return report


def filing(run: str) -> dict:
    path = c.run_dir(run) / "filing" / "ingestion.json"
    if not path.is_file() or "assignment_comparison" not in c.load_json(path):
        return {"available": False, "per_document": []}
    state = c.load_json(path)
    comparison = state["assignment_comparison"]
    lanes = {}
    for lane, value in comparison.items():
        correct, total = value["correct"], value["total"]
        lanes[lane] = {"correct": correct, "total": total, "accuracy": round(correct / total, 4),
                       "wilson95": c.wilson(correct, total),
                       "misfiled": {doc: row for doc, row in value["documents"].items()
                                    if row["gold"] != row["assigned"]}}
    order = list(comparison)
    content_lanes = [lane for lane in order if lane.startswith("content")]
    title_lanes = [lane for lane in order if lane.startswith("title_only")]
    right = lambda lane: [row["gold"] == row["assigned"] for row in comparison[lane]["documents"].values()]
    tests = {"content_vs_title_only_live_pass": c.mcnemar_exact(right("content"), right("title_only"))}
    tests["content_vs_title_only_all_pass_pairs"] = [
        {"content": a, "title_only": b, **c.mcnemar_exact(right(a), right(b))}
        for a in content_lanes for b in title_lanes]
    per_document = []
    for doc in comparison["content"]["documents"]:
        per_document.append({"document": doc, "gold": comparison["content"]["documents"][doc]["gold"],
                             **{lane: comparison[lane]["documents"][doc]["assigned"] for lane in order}})
    usage = defaultdict(lambda: {"calls": 0, "input": 0, "output": 0, "cost": 0.0})
    for lane, run in state["model_runs"].items():
        for call in run["calls"]:
            token = call["message_end"].get("usage") or {}
            usage[lane]["calls"] += 1
            usage[lane]["input"] += int(token.get("input") or 0)
            usage[lane]["output"] += int(token.get("output") or 0)
            usage[lane]["cost"] = round(usage[lane]["cost"] + float((token.get("cost") or {}).get("total") or 0), 4)
    receipts = [int((doc.get("vector_index") or {}).get("total_chunks") or 0)
                for doc in state["documents"].values()]
    shelf = defaultdict(int)
    for row in state["documents"].values():
        shelf[row["collection"]] += 1
    expectations = [
        {"id": 1, "holds": lanes["content"]["correct"] > lanes["title_only"]["correct"],
         "observed": {"content": lanes["content"]["correct"], "title_only": lanes["title_only"]["correct"],
                      "total": lanes["content"]["total"],
                      "mcnemar_p": tests["content_vs_title_only_live_pass"]["p_exact_two_sided"]}}]
    return {"available": True, "lanes": lanes, "tests": tests,
            "stability": {"content_passes": [lanes[lane]["correct"] for lane in content_lanes],
                          "title_only_passes": [lanes[lane]["correct"] for lane in title_lanes]},
            "documents_per_shelf": dict(shelf),
            "bodies_verified_byte_for_byte": len(state["documents"]),
            "vector_receipts_confirmed": sum(count >= 1 for count in receipts),
            "total_indexed_chunks": sum(receipts),
            "rejected_model_responses": len(state.get("rejected_model_responses", [])),
            "status": state["status"], "usage": dict(usage), "per_document": per_document,
            "expectations": expectations}


def family(measure: str) -> str:
    if measure in ("disk_ok", "tree_ok", "yaml_ok"):
        return "record"
    if measure == "write_receipt_and_exact_identity":
        return "write_receipt"
    if measure.startswith("pagination_"):
        return "pagination"
    if measure.startswith("stats_"):
        return "statistics"
    if measure == "exact_uuid_read_or_404":
        return "uuid_read_or_404"
    if measure.startswith("vector_"):
        return "visibility_" + measure.split("_")[1]
    return "other"


def lifecycle(run: str) -> dict:
    folder = c.run_dir(run) / "lifecycle"
    runs = sorted(path for path in folder.glob("run-*") if (path / "summary.csv").is_file())
    if not runs:
        return {"available": False}
    with (runs[-1] / "summary.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    totals = defaultdict(lambda: {"passed": 0, "planned": 0, "observed": 0})
    by_stage = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    for row in rows:
        name = family(row["measure"])
        for key in ("passed", "planned", "observed"):
            totals[name][key] += int(row[key])
        by_stage[row["stage"]][name][0] += int(row["passed"])
        by_stage[row["stage"]][name][1] += int(row["observed"])
    misses = []
    for line in (runs[-1] / "raw.jsonl").read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("kind") != "checkpoint":
            continue
        for scope, probe in event["vector"].items():
            if probe["verdict"] is False:
                misses.append({"trial": event["trial"], "stage": event["stage"], "scope": scope,
                               "usable": probe["usable"], "expected": probe["expected"],
                               "observed": probe["observed"], "unexpected_hits": probe["unexpected_hits"]})
    record_ok = all(totals[name]["passed"] == totals[name]["planned"] == 30 * 3
                    for name in ("record", "pagination", "statistics"))
    visibility = {scope: totals[name] for scope, name in (("source", "visibility_source"),
                                                          ("target", "visibility_target"),
                                                          ("parent", "visibility_root"),
                                                          ("global", "visibility_global"))}
    passed = sum(value["passed"] for value in visibility.values())
    planned = sum(value["planned"] for value in visibility.values())
    return {"available": True, "run_dir": runs[-1].name, "rows": len(rows),
            "totals": dict(totals), "by_stage": {stage: dict(value) for stage, value in by_stage.items()},
            "visibility": visibility, "visibility_passed": passed, "visibility_planned": planned,
            "misses": misses, "record_all_passed": record_ok,
            "expectations": [{"id": 2, "holds": record_ok and passed < planned,
                              "observed": {"record_passed": totals["record"]["passed"],
                                           "record_planned": totals["record"]["planned"],
                                           "visibility_passed": passed, "visibility_planned": planned}}]}


def process_evidence(run: str) -> dict:
    before = _optional(c.run_dir(run) / "preflight-before.json")
    after = _optional(c.run_dir(run) / "preflight-after.json")
    if not before or not after:
        return {"available": False}
    out = {"available": True, "before_utc": before["utc"], "after_utc": after["utc"],
           "checks": after.get("checks"), "pass": after.get("pass"),
           "model": after.get("model"),
           "warmup": after.get("warmup"),
           "keyword_index_after_canary": after.get("keyword_index_after_canary"),
           "components": {}}
    for name in PORTS_ORDER:
        old = (before["listeners"].get(name) or {}).get("processes") or []
        new = (after["listeners"].get(name) or {}).get("processes") or []
        out["components"][name] = {
            "before": [{k: p.get(k) for k in ("pid", "created")} for p in old],
            "after": [{k: p.get(k) for k in ("pid", "created", "cmd")} for p in new],
            "restarted": bool(new) and not ({p.get("pid") for p in old} & {p.get("pid") for p in new})}
    out["canary"] = {key: after["canary"].get(key) for key in ("pass", "failed_steps", "seconds")}
    out["canary_steps"] = [{key: step.get(key) for key in ("step", "ok", "seconds", "detail", "error")}
                           for step in after["canary"]["steps"]]
    out["catalog_before"] = before.get("catalog")
    out["catalog_after_canary"] = after.get("catalog_after_canary")
    out["same_collection_set"] = (before.get("catalog", {}).get("sha256")
                                  == after.get("catalog", {}).get("sha256"))
    return out


def references() -> dict:
    out = {}
    for label, path in REFERENCES.items():
        if path.is_file():
            data = c.load_json(path)
            out[label] = {row["arm"]: {"exact_answerable": row["exact_answerable"],
                                       "pack_named_gold": row["presented_pack_named_gold_passages"]}
                          for row in data["arm_table"]}
            funnel = data.get("scope_funnel") or {}
            out[label]["_scope"] = {key: funnel.get(key) for key in (
                "parent_stage_covers_gold", "hierarchical_covers_gold", "faceted_covers_gold")}
    return out


def model_audit(run: str) -> dict:
    stages = defaultdict(lambda: {"calls": 0, "failed": 0, "seconds": 0.0})
    tokens = {"input": 0, "output": 0, "cost": 0.0}
    providers = defaultdict(int)
    for path in sorted((c.run_dir(run) / "retrieval").glob("rep*/model_calls*.json")):
        for call in c.load_json(path):
            entry = stages[call["stage"]]
            entry["calls"] += 1
            entry["failed"] += call.get("success") is not True
            entry["seconds"] += float(call.get("seconds") or 0)
            providers[f"{call.get('provider')}/{call.get('model')}"] += 1
            usage = call.get("usage") or {}
            tokens["input"] += int(usage.get("input") or 0)
            tokens["output"] += int(usage.get("output") or 0)
            tokens["cost"] += float((usage.get("cost") or {}).get("total") or 0)
    tokens["cost"] = round(tokens["cost"], 4)
    return {"retrieval_stages": dict(sorted(stages.items())), "retrieval_tokens": tokens,
            "providers": dict(providers),
            "seconds": round(sum(value["seconds"] for value in stages.values()), 1)}


def scripts_used(run: str) -> dict:
    """Pipeline script hashes recorded at each stage start; they must not change within a run."""
    path = c.run_dir(run) / "ledger.jsonl"
    seen = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("event") == "start" and isinstance(row.get("scripts"), dict):
                seen[row["stage"] + (f"-rep{row['rep']}" if "rep" in row else "")] = row["scripts"]
    versions = {json.dumps(value, sort_keys=True) for value in seen.values()}
    return {"stages": sorted(seen), "identical_across_stages": len(versions) <= 1,
            "sha256": json.loads(next(iter(versions))) if len(versions) == 1 else None}


def hashes(run: str) -> Path:
    root = c.run_dir(run)
    lines = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS" and "logs" not in path.parts:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            lines.append(f"{digest}  {path.relative_to(root).as_posix()}")
    target = root / "report" / "SHA256SUMS"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    args = parser.parse_args()
    record = c.manifest(args.run)
    summary = {"run": record, "generated_utc": c.now(), "frozen_inputs_intact": True}
    try:
        c.check_frozen(args.run)
    except RuntimeError as exc:
        summary["frozen_inputs_intact"] = False
        summary["frozen_inputs_error"] = str(exc)
    summary["process"] = process_evidence(args.run)
    summary["filing"] = filing(args.run)
    summary["lifecycle"] = lifecycle(args.run)
    summary["replicates"] = {}
    for rep in range(1, int(record["replicates"]) + 1):
        if c.done(args.run, "ext-arms", rep=rep):
            summary["replicates"][f"rep{rep}"] = replicate(args.run, rep)
    summary["references"] = references()
    summary["model"] = model_audit(args.run)
    summary["pipeline_scripts"] = scripts_used(args.run)
    report = c.run_dir(args.run) / "report"
    report.mkdir(parents=True, exist_ok=True)
    c.write_json(report / "summary.json", summary)
    with (report / "arm_table.csv").open("w", encoding="utf-8", newline="") as handle:
        names = ["replicate", "arm", "n", "exact_answerable", "n_answerable", "exact_all", "clear_absent",
                 "n_absent", "exact_restricted", "n_restricted_simulated_acl",
                 "raw_read_named_gold_passages", "presented_pack_named_gold_passages", "n_gold_passages",
                 "scope_routing_gold_all_questions", "mean_read_chars", "mean_final_pack_chars",
                 "mean_logical_tool_calls_modeled_operations", "error_rows"]
        writer = csv.DictWriter(handle, fieldnames=names, extrasaction="ignore")
        writer.writeheader()
        for label, data in summary["replicates"].items():
            writer.writerows({"replicate": label, **row} for row in data["arm_table"])
    filing_rows = summary["filing"].get("per_document") or []
    if filing_rows:
        with (report / "filing.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(filing_rows[0]))
            writer.writeheader()
            writer.writerows(filing_rows)
    checksums = hashes(args.run)
    (report / "REPORT.md").write_text(render_report.render(summary), encoding="utf-8", newline="\n")
    c.ledger(args.run, "summarize", "done", replicates=list(summary["replicates"]))
    print(f"report written: {report / 'REPORT.md'} ({checksums.name}: {len(checksums.read_text().splitlines())} files)",
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
