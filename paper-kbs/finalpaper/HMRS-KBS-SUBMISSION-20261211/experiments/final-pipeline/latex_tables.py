#!/usr/bin/env python3
"""LaTeX table fragments of one finished run, computed from its artefacts.

Writes into runs/<name>/report/:
  tab-matched.tex            the recorded eight policies (replicate 1)
  tab-added-arms.tex         ablations, lexical baselines and the upper bound
  tab-verification-trace.tex the questions the verification pass expanded
  tab-replicates.tex         replicate 1 against replicate 2
  numbers.tex                every count the prose quotes, as \\newcommand macros
No number is typed in by hand; the manuscript inputs these files.

    python -X utf8 -B latex_tables.py --run <name>
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

LABEL = {"hierarchical": "Catalogue-first", "faceted": "Flat faceted", "global": "All eligible shelves",
         "no_shelf": "No shelf selection", "ungated_short": "Shortest first",
         "gate_rank": "Gate, read order", "gate_short": "Gate, shortest first",
         "fallback": "Catalogue-first + verification", "parent_top1": "Commit to first parent",
         "fallback_global": "Catalogue-first + widen to all shelves",
         "bm25_flat": "BM25 over all shelves", "rrf_flat": "Dense + BM25 fusion, all shelves",
         "full_context": "All allowed documents (upper bound)"}
RECORDED = ("hierarchical", "faceted", "global", "no_shelf", "ungated_short", "gate_rank",
            "gate_short", "fallback")
ADDED = ("parent_top1", "fallback_global", "bm25_flat", "rrf_flat", "full_context")


def load(path: Path):
    return json.loads(Path(path).read_bytes())


def thousands(value) -> str:
    return f"{int(round(value)):,}".replace(",", "{,}")


def status(value: str) -> str:
    return f"\\texttt{{{value.replace('_', chr(92) + '_')}}}"


def leaves(value, dash: str) -> str:
    return ", ".join(value) if value else dash


def arms_rows(table: dict, arms, first: str = "") -> list[str]:
    rows = []
    for arm in arms:
        row = table[arm]
        rows.append(
            f"{LABEL[arm]} & {row['scope_routing_gold_all_questions']} & "
            f"{row['presented_pack_named_gold_passages']} & {row['exact_answerable']} & "
            f"{row['exact_all']} & {thousands(row['mean_read_chars'])} / "
            f"{thousands(row['mean_final_pack_chars'])} \\\\")
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    args = parser.parse_args()
    run = c.run_dir(args.run)
    summary = load(run / "report/summary.json")
    report = run / "report"
    reps = summary["replicates"]
    primary = reps["rep1"]
    table = {row["arm"]: row for row in primary["arm_table"]}
    other = {row["arm"]: row for row in reps["rep2"]["arm_table"]} if "rep2" in reps else {}

    (report / "tab-matched.tex").write_text("\n".join(arms_rows(table, RECORDED)) + "\n",
                                            encoding="utf-8", newline="\n")
    (report / "tab-added-arms.tex").write_text("\n".join(arms_rows(table, ADDED)) + "\n",
                                               encoding="utf-8", newline="\n")

    trace = load(run / "retrieval/rep1/fallback-trace.json")
    rows, totals = [], defaultdict(int)
    for qid in sorted(trace["questions"]):
        detail = trace["questions"][qid]
        if not detail["expanded"]:
            continue
        added = detail.get("added_leaves") or []
        new = detail.get("new_documents") or []
        second = detail.get("second_pass_status", "unusable")
        rows.append(f"{qid} & {status(detail['first_pass_status'])} & "
                    f"{', '.join(detail['first_pass_scope'])} & {leaves(added, '--')} & "
                    f"{len(new)} & {thousands(detail.get('added_source_chars', 0))} & "
                    f"{detail.get('added_tool_calls', 0)} & "
                    f"{second if second == 'unusable' else status(second)} \\\\")
        totals["leaves"] += len(added)
        totals["documents"] += len(new)
        totals["chars"] += int(detail.get("added_source_chars", 0))
        totals["calls"] += int(detail.get("added_tool_calls", 0))
    rows.append("\\midrule")
    rows.append(f"\\multicolumn{{3}}{{@{{}}l}}{{Total over the {len(rows)} expanded questions}} & "
                f"{totals['leaves']} leaves & {totals['documents']} & {thousands(totals['chars'])} & "
                f"{totals['calls']} & \\\\")
    (report / "tab-verification-trace.tex").write_text("\n".join(rows) + "\n",
                                                       encoding="utf-8", newline="\n")

    lines = []
    for arm in (*RECORDED, *ADDED):
        left, right = table.get(arm), other.get(arm)
        if not left:
            continue
        cells = [LABEL[arm], f"{left['exact_answerable']}/18", f"{left['exact_all']}/30",
                 f"{left['presented_pack_named_gold_passages']}/30"]
        if right:
            cells += [f"{right['exact_answerable']}/18", f"{right['exact_all']}/30",
                      f"{right['presented_pack_named_gold_passages']}/30"]
        lines.append(" & ".join(cells) + " \\\\")
    (report / "tab-replicates.tex").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    filing = summary["filing"]
    life = summary["lifecycle"]
    funnel = primary["scope_funnel"]
    cost = primary["verification_cost"]
    gate = primary["gate"]
    base = table["hierarchical"]["mean_read_chars"]

    def percent(value):
        return round(100 * (value - base) / base)

    macros = {
        "FilingContent": f"{filing['lanes']['content']['correct']}/{filing['lanes']['content']['total']}",
        "FilingTitle": f"{filing['lanes']['title_only']['correct']}/{filing['lanes']['title_only']['total']}",
        "FilingContentPasses": ", ".join(str(v) for v in filing["stability"]["content_passes"]),
        "FilingTitlePasses": ", ".join(str(v) for v in filing["stability"]["title_only_passes"]),
        "LifeRecord": f"{life['totals']['record']['passed']}/{life['totals']['record']['planned']}",
        "LifePagination": f"{life['totals']['pagination']['passed']}/{life['totals']['pagination']['planned']}",
        "LifeStats": f"{life['totals']['statistics']['passed']}/{life['totals']['statistics']['planned']}",
        "LifeUUID": f"{life['totals']['uuid_read_or_404']['passed']}/{life['totals']['uuid_read_or_404']['planned']}",
        "LifeScoped": f"{sum(life['visibility'][k]['passed'] for k in ('source', 'target', 'parent'))}/"
                      f"{sum(life['visibility'][k]['planned'] for k in ('source', 'target', 'parent'))}",
        "LifeGlobal": f"{life['visibility']['global']['passed']}/{life['visibility']['global']['planned']}",
        "FunnelParent": str(funnel["parent_stage_covers_gold"]),
        "FunnelLeaf": str(funnel["hierarchical_covers_gold"]),
        "FunnelFaceted": str(funnel["faceted_covers_gold"]),
        "FunnelLostParent": leaves(funnel["lost_at_parent_stage"], "none"),
        "FunnelLostLeaf": leaves(funnel["lost_at_leaf_stage"], "none"),
        "VerExpanded": str(cost["facet_union"]["expanded_questions"]),
        "VerCachedPercent": f"{percent(cost['facet_union']['cached_reread_mean_source_chars'])}\\%",
        "VerReissuedPercent": f"{percent(cost['facet_union']['reissued_reread_mean_source_chars'])}\\%",
        "ReadCharsCatalogueFirst": thousands(base),
        "GateScoredSpans": str(gate["reported_candidate_count_sum"]),
        "GateRejected": str(gate["below_threshold"]),
        "GateSurvivors": str(gate["survivor_spans"]),
        "GoldTotal": str(table["hierarchical"]["n_gold_passages"]),
    }
    for arm in (*RECORDED, *ADDED):
        if arm in table:
            row = table[arm]
            key = "".join(part.capitalize() for part in arm.split("_"))
            macros[f"Exact{key}"] = str(row["exact_answerable"])
            macros[f"ExactAll{key}"] = str(row["exact_all"])
            macros[f"Gold{key}"] = str(row["presented_pack_named_gold_passages"])
            macros[f"Calls{key}"] = f"{row['mean_logical_tool_calls_modeled_operations']:.2f}"
            macros[f"Read{key}"] = thousands(row["mean_read_chars"])
    text = "".join(f"\\newcommand{{\\{name}}}{{{value}}}\n" for name, value in macros.items())
    (report / "numbers.tex").write_text(text, encoding="utf-8", newline="\n")
    print(f"tables written to {report}: {len(macros)} macros")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
