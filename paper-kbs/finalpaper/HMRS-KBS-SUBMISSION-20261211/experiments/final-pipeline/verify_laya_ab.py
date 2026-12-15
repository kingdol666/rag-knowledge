#!/usr/bin/env python3
"""Independent recomputation of the S9 Laya A/B headline counts.

Reads only runs/<run>/laya-ab/{results,judge,laya_ab}.json and checks the
per-arm counts, model identity, retry flags and out-of-allowlist attempts.
Not part of a run's executed script set (not in RUN_SCRIPTS).

    python -X utf8 -B verify_laya_ab.py --run r7
"""
from __future__ import annotations

import argparse
import sys

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

ARMS = ("hybrid_laya", "hybrid_nolaya", "librarian_laya", "librarian_nolaya", "two_stage")
ALLOWED = {
    "hybrid_laya": {"kb_hybrid_search", "kb_doc_read"},
    "hybrid_nolaya": {"kb_hybrid_search", "kb_doc_read"},
    "librarian_laya": {"kb_list", "kb_get_documents", "kb_laya_judge", "kb_doc_read"},
    "librarian_nolaya": {"kb_list", "kb_get_documents", "kb_doc_read"},
    "two_stage": {"kb_search_two_stage", "kb_doc_read"},
}


def recompute(run: str) -> tuple[dict, list[str]]:
    root = c.run_dir(run) / "laya-ab"
    summary = c.load_json(root / "laya_ab.json")
    results = c.load_json(root / "results.json")
    judge = c.load_json(root / "judge.json")
    qdoc = c.load_json(c.CANON / "dimension" / "questions.json")
    questions = qdoc["questions"]
    problems: list[str] = []
    out = {}
    for arm in ARMS:
        rows = []
        for q in questions:
            qid = q["id"]
            row = (results.get(qid) or {}).get(arm)
            v = ((judge.get("verdicts") or {}).get(qid) or {}).get(arm) or {}
            if row is None:
                problems.append(f"{qid}/{arm}: missing result cell")
                continue
            if row.get("provider") != "ustc" or row.get("model") != "qwen-flash":
                problems.append(f"{qid}/{arm}: model {row.get('provider')}/{row.get('model')}")
            if v.get("correct") not in (0, 1):
                problems.append(f"{qid}/{arm}: verdict correct={v.get('correct')!r}")
            for t in row.get("tool_calls") or []:
                name = str(t.get("name") or "").replace("mcp__kb_mcp_", "")
                if name not in ALLOWED[arm]:
                    out.setdefault("out_of_allowlist", {}).setdefault(arm, {})
                    d = out["out_of_allowlist"][arm]
                    d[name] = d.get(name, 0) + 1
            rows.append((q, row, v))
        n = len(rows)
        in_doc = [r for r in rows if r[0]["dimension"] != "off_topic_abstention"]
        off = [r for r in rows if r[0]["dimension"] == "off_topic_abstention"]
        got = {
            "n": n,
            "correct": sum(1 for _, _, v in rows if v.get("correct") == 1),
            "correct_in_doc": sum(1 for _, _, v in in_doc if v.get("correct") == 1),
            "abstention_correct": sum(1 for _, _, v in off if v.get("correct") == 1),
            "retried_cells": sum(1 for _, r, _ in rows if len(r.get("attempts") or []) > 1),
            "malformed_after_retries": sum(1 for _, r, _ in rows
                                           if r.get("answer_malformed_after_retries")),
        }
        reported = summary["per_arm"].get(arm) or {}
        for k, val in got.items():
            if reported.get(k) != val:
                problems.append(f"{arm}/{k}: recomputed {val!r}, summary {reported.get(k)!r}")
        out[arm] = got
    return out, problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    args = ap.parse_args()
    out, problems = recompute(args.run)
    print(f"recomputed arms: {out}")
    if problems:
        print("PROBLEMS:")
        for p in problems:
            print(" -", p)
        print(f"VERIFY FAILED ({len(problems)} problems)")
        return 1
    print("VERIFY OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
