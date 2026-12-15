#!/usr/bin/env python3
"""Render the S9 Laya gate A/B report from runs/<name>/laya-ab/.

Reads only the stage artefacts (laya_ab.json, results.json, judge.json,
ingest.json) plus the recorded S3/S4 gate-control summaries when present.
Not part of a run's executed script set (not in RUN_SCRIPTS).

    python -X utf8 -B build_laya_ab_report.py --run r6 > runs/r6/laya-ab/REPORT.md
"""
from __future__ import annotations

import argparse
import json
import sys

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

ARM_ORDER = ("hybrid_laya", "hybrid_nolaya", "librarian_laya", "librarian_nolaya", "two_stage")
DIM_ORDER = ("simple_lookup", "numeric_table", "deep_reasoning",
             "doc_only_detail", "cross_section_synthesis", "off_topic_abstention")


def render(run: str) -> str:
    root = c.run_dir(run) / "laya-ab"
    summary = c.load_json(root / "laya_ab.json")
    judge = c.load_json(root / "judge.json")
    results = c.load_json(root / "results.json")
    doc = summary["document"]
    qdoc = c.load_json(c.CANON / "dimension" / "questions.json")
    arms = [a for a in ARM_ORDER if a in (summary.get("per_arm") or {})]
    L = []
    w = L.append
    w(f"# RQ5 — Laya 门控 A/B 实验（run `{run}`）\n")
    w("## 1. 设计\n")
    w("- 目的：在文档、问题集、入库、harness、判卷与重试预算完全相同的条件下，"
      "只切换 Laya 准入闸门（开/关），检验它是否必要、有效；并给出无 Laya 设计的执行结果。")
    w(f"- 文档与问题：{doc.get('title')}（{doc.get('chars'):,} 字符，sha 与 S6 冻结输入一致）；"
      f"{summary.get('questions')} 题 × 6 维度。")
    w(f"- 入库：split={doc.get('split')} part_count={doc.get('part_count')} "
      f"strategy={doc.get('strategy')} planner={doc.get('planner')} kb=`{doc.get('kb_id')}`")
    w("- 每个单元 = 一次 OMP `ustc/qwen-flash` 会话（thinking off，in-band kb-mcp 工具调用，"
      "per-arm overlay 拒绝全部内置工具与白名单外 kb 工具）。")
    w("")
    w("| 臂 | Laya 闸门 | 检索路径 |")
    w("|---|---|---|")
    w("| `hybrid_laya` | 开（默认 `enable_judge=true`） | `kb_hybrid_search` 双车道合并 → Laya 判卷 → doc cut → reads；`kb_doc_read` |")
    w("| `hybrid_nolaya` | 关（`enable_judge=false`） | 同一双车道合并；agent 自己对 `merge.judged_candidates` 做 `kb_doc_read` |")
    w("| `librarian_laya` | 开（threshold 0.5） | `kb_list` → `kb_get_documents` → `kb_laya_judge` → `kb_doc_read` |")
    w("| `librarian_nolaya` | 关 | `kb_list` → `kb_get_documents`（按描述选候选）→ `kb_doc_read` |")
    w("| `two_stage` | 无（锚点） | `kb_search_two_stage`（BM25+图谱粗筛文档 → 向量精搜 chunk）→ `kb_doc_read` |")
    w("")
    w("## 2. 主表（judge: correct/quality）\n")
    w("| 检索臂 | 全部正确 | 文档内 11 | 拒答正确 2 | 平均质量 | 文档内质量 | 平均工具数 | 平均耗时(s) |")
    w("|---|---:|---:|---:|---:|---:|---:|---:|")
    for arm in arms:
        a = summary["per_arm"][arm]
        w(f"| {arm} | {a['correct']}/{a['n']} | {a['correct_in_doc']}/{a['n_in_doc']} | "
          f"{a['abstention_correct']}/{a['n_off']} | {a['mean_quality']} | {a['mean_quality_in_doc']} | "
          f"{a['mean_tool_calls']} | {a['mean_seconds']} |")
    w("")
    w("### 2.1 工具面控制检查\n")
    allowed = {
        "hybrid_laya": {"kb_hybrid_search", "kb_doc_read"},
        "hybrid_nolaya": {"kb_hybrid_search", "kb_doc_read"},
        "librarian_laya": {"kb_list", "kb_get_documents", "kb_laya_judge", "kb_doc_read"},
        "librarian_nolaya": {"kb_list", "kb_get_documents", "kb_doc_read"},
        "two_stage": {"kb_search_two_stage", "kb_doc_read"},
    }
    w("overlay 拒绝全部 98 个 kb-mcp 工具中不在白名单内的工具、全部内置工具，并与 `--only-mcp=kb-mcp` 一起运行；下表统计模型在轨迹中尝试调用的白名单外工具（均收到 overlay 拒绝；仅计尝试，不计成功）。\n")
    w("| 检索臂 | 白名单工具 | 白名单外工具尝试（计数） |")
    w("|---|---|---|")
    for arm in arms:
        counts = {}
        for q in qdoc["questions"]:
            row = (results.get(q["id"]) or {}).get(arm) or {}
            for t in row.get("tool_calls") or []:
                name = str(t.get("name") or "").removeprefix("mcp__kb_mcp_")
                if name not in allowed[arm]:
                    counts[name] = counts.get(name, 0) + 1
        detail = ", ".join(f"{k}×{v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])) or "—"
        w(f"| {arm} | {', '.join(sorted(allowed[arm]))} | {detail} |")
    w("")
    w("## 3. 配对检验（逐题 correct，exact McNemar 两侧）\n")
    w("| 对照 | left | right | left_only | right_only | both | p (two-sided) |")
    w("|---|---:|---:|---:|---:|---:|---:|")
    for name, t in (summary.get("paired_tests") or {}).items():
        left, right = name.split("_vs_", 1)
        w(f"| {left} vs {right} | {t.get('left_only', 0) + t.get('both', 0)} | "
          f"{t.get('right_only', 0) + t.get('both', 0)} | {t.get('left_only')} | "
          f"{t.get('right_only')} | {t.get('both')} | {t.get('p_exact_two_sided')} |")
    w("")
    w("## 4. 维度 × 臂（correct/n，括号内平均质量）\n")
    dims = [d for d in DIM_ORDER if d in summary["by_dimension"]]
    w("| 维度 | " + " | ".join(arms) + " |")
    w("|---|" + "---|" * len(arms))
    for dim in dims:
        cells = []
        for arm in arms:
            v = (summary["by_dimension"].get(dim) or {}).get(arm)
            cells.append(f"{v['correct']}/{v['n']} ({v['quality']})" if v else "—")
        w(f"| {dim} | " + " | ".join(cells) + " |")
    w("")
    w("## 5. 逐题明细（judge correct/quality · 工具调用数）\n")
    w("| 题 | 维度 | " + " | ".join(arms) + " |")
    w("|---|" + "---|" * (len(arms) + 1))
    for q in qdoc["questions"]:
        qid = q["id"]
        cells = []
        for arm in arms:
            v = (judge["verdicts"].get(qid) or {}).get(arm) or {}
            row = (results.get(qid) or {}).get(arm) or {}
            if not v and not row:
                cells.append("—")
                continue
            cells.append(f"{v.get('correct')}/{v.get('quality')} (t{row.get('tool_call_count', 0)})")
        w(f"| {qid} | {q['dimension']} | " + " | ".join(cells) + " |")
    w("")
    # anomalies / retries recorded verbatim
    retried, malformed, short, none_v = [], [], [], []
    for q in qdoc["questions"]:
        qid = q["id"]
        for arm in arms:
            row = (results.get(qid) or {}).get(arm) or {}
            ans = (row.get("answer") or "").strip()
            if ans and len(ans) < 40:
                short.append(f"{qid}/{arm}: {ans[:60]!r}")
            if len(row.get("attempts") or []) > 1:
                retried.append(f"{qid}/{arm} x{len(row['attempts'])}")
            if row.get("answer_malformed_after_retries"):
                malformed.append(f"{qid}/{arm}")
            v = (judge["verdicts"].get(qid) or {}).get(arm) or {}
            if v.get("correct") is None:
                none_v.append(f"{qid}/{arm}")
    w("## 6. 异常与重试记录（原样保留，未删改）\n")
    w(f"- 重试过的格（空/畸形回答重跑，attempts>1）：{len(retried)}"
      + (f" — {', '.join(retried)}" if retried else "（无）"))
    w(f"- 重试后仍畸形：{len(malformed)}" + (f" — {', '.join(malformed)}" if malformed else "（无）"))
    w(f"- judge 无效/None：{len(none_v)}" + (f" — {', '.join(none_v)}" if none_v else "（无）"))
    w(f"- 退化短回答（<40 字符，原样计分）：{len(short)}"
      + (f" — {'; '.join(short)}" if short else "（无）"))
    w("")
    ledger_path = c.run_dir(run) / "ledger.jsonl"
    if ledger_path.is_file():
        events = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()
                  if line.strip()]
        events = [e for e in events if e.get("stage") == "laya-ab"
                  and e.get("event") in ("start", "done", "reopened", "aborted", "amended")]
        if events:
            w("### 6.1 运行事件（ledger，未删改）\n")
            for ev in events:
                extra = ev.get("reason") or ""
                if ev.get("event") in ("start", "done"):
                    extra = f"arms={','.join(ev.get('arms') or [])}"
                w(f"- {ev.get('utc')} `{ev.get('event')}` — {extra}")
            w("")
    # recorded S3/S4 gate controls (cross-reference, same corpus/rubric as r4)
    w("## 7. 交叉对照：S3/S4 记录管线中的 Laya 门控（同一合成语料，r2/r3/r4）\n")
    rows = []
    for name in ("r2", "r3", "r4"):
        path = c.run_dir(name) / "report" / "summary.json"
        if not path.is_file():
            continue
        s = c.load_json(path)
        for rep, d in (s.get("replicates") or {}).items():
            cells = {r["arm"]: r for r in (d.get("arm_table") or [])}
            if "gate_short" in cells and "ungated_short" in cells:
                g, u = cells["gate_short"], cells["ungated_short"]
                rows.append((name, rep, g, u, cells.get("gate_rank"), cells.get("hierarchical")))
    if rows:
        w("| run/rep | gate_short exact | ungated_short exact | gate_short gold/30 | ungated_short gold/30 | gate_rank exact | hierarchical exact |")
        w("|---|---:|---:|---:|---:|---:|---:|")
        for name, rep, g, u, gr, hi in rows:
            w(f"| {name}/{rep} | {g['exact_answerable']}/18 | {u['exact_answerable']}/18 | "
              f"{g['presented_pack_named_gold_passages']}/30 | {u['presented_pack_named_gold_passages']}/30 | "
              f"{gr['exact_answerable'] if gr else '—'}/18 | {hi['exact_answerable'] if hi else '—'}/18 |")
    else:
        w("（runs/r2,r3,r4 的 summary.json 不存在，跳过交叉对照）")
    w("")
    w("## 8. 方法口径\n")
    w("- 所有模型决策（检索、作答）均由 OMP `ustc/qwen-flash` 在会话内通过 kb-mcp 工具完成；"
      "外部 judge 为同模型独立进程、无工具，按冻结 ground truth 打 correct(0/1)/quality(0-5)。")
    w("- 每组对照只改变 Laya 闸门；问题、文档、输出契约、模型、判卷与重试预算一致。"
      "`hybrid_*` 两臂禁止 `kb_list`（目标 KB id 已在提示中给出）。")
    w("- L1 确定性信号（关键词命中、显式拒答短语、空回答）与完整轨迹保存在 `judge.json` / `results.json`。")
    w("")
    w("## 9. 原始工件\n")
    w("- `laya-ab/laya_ab.json` — 汇总 + 配对检验")
    w("- `laya-ab/results.json` — 每格完整 OMP 轨迹（工具调用、回答、耗时、重试）")
    w("- `laya-ab/judge.json` — correct/quality/reason + L1 信号")
    w("- `laya-ab/ingest.json` / `ingest-create.json` — 入库证据")
    w("")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    args = ap.parse_args()
    print(render(args.run))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
