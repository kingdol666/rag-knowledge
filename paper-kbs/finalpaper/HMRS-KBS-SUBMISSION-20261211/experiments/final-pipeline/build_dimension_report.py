#!/usr/bin/env python3
"""Render the RQ4 question-dimension report from runs/<name>/dimension/.

Reads only the stage artefacts (dimension.json, results.json, judge.json,
ingest.json, dimension-create.json) and prints a Markdown section plus a
machine-readable summary. Not part of a run's executed script set (not in
RUN_SCRIPTS), so it can be added or changed without touching a run's hashes.

    python -X utf8 -B build_dimension_report.py --run r4 > runs/r4/dimension/REPORT.md
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

DIM_ORDER = ("simple_lookup", "numeric_table", "deep_reasoning",
             "doc_only_detail", "cross_section_synthesis", "off_topic_abstention")
ARM_ORDER = ("hybrid", "vector", "two_stage", "librarian", "catalog")


def fmt_pct(a: int, b: int) -> str:
    return f"{a}/{b}"


def render(run: str) -> str:
    root = c.run_dir(run) / "dimension"
    summary = c.load_json(root / "dimension.json")
    judge = c.load_json(root / "judge.json")
    results = c.load_json(root / "results.json")
    doc = summary["document"]
    L = []
    w = L.append
    w(f"# RQ4 — 问题维度 × 检索策略对照实验（{run}）\n")
    w("## 1. 文档与入库（真实 API 链路）\n")
    w(f"- 文档：{doc['title']}（{doc.get('chars'):,} 字符）— 新文档，此前不在任何知识库中")
    w(f"- 入库：`POST /api/kb/documents/create` 携带 A2.5 agent 计划 → split={doc.get('split')}，"
      f"part_count={doc.get('part_count')}，strategy={doc.get('strategy')}，planner={doc.get('planner')}")
    w(f"- KB：`{doc.get('kb_id')}`（运行前缀 KB，运行结束后清理）")
    w("")
    w("## 2. 问题集（13 题 × 6 维度）\n")
    qdoc = c.load_json(c.CANON / "dimension" / "questions.json")
    w("| 题号 | 维度 | 问题 |")
    w("|---|---|---|")
    for q in qdoc["questions"]:
        w(f"| {q['id']} | {q['dimension']} | {q['question'][:150].replace('|', '/')} |")
    w("")
    w("## 3. 主表 — 每个检索臂的正确率与质量\n")
    w("评分：外部 judge（同模型、独立进程、无工具）对冻结 ground truth 判 `correct`(0/1) 与 `quality`(0-5)；"
      "`in_doc` 为文档相关题（11 题），`abstain` 为域外题（2 题，必须拒答）。\n")
    w("| 检索臂 | 正确 (全部) | 正确 (文档内 11) | 拒答正确 (2) | 平均质量 | 平均质量 (文档内) |")
    w("|---|---:|---:|---:|---:|---:|")
    for arm in ARM_ORDER:
        a = summary["per_arm"].get(arm)
        if not a:
            continue
        w(f"| {arm} | {fmt_pct(a['correct'], a['n'])} | {fmt_pct(a['correct_in_doc'], a['n_in_doc'])} | "
          f"{fmt_pct(a['abstention_correct'], a['n_off'])} | {a['mean_quality']} | {a['mean_quality_in_doc']} |")
    w("")
    w("## 4. 维度 × 检索臂（correct / n，括号内为平均质量）\n")
    dims = [d for d in DIM_ORDER if d in summary["by_dimension"]]
    w("| 维度 | " + " | ".join(ARM_ORDER) + " |")
    w("|---|" + "---|" * len(ARM_ORDER))
    for dim in dims:
        cells = []
        for arm in ARM_ORDER:
            v = (summary["by_dimension"].get(dim) or {}).get(arm)
            cells.append(f"{v['correct']}/{v['n']} ({v['quality']})" if v else "—")
        w(f"| {dim} | " + " | ".join(cells) + " |")
    w("")
    w("## 5. 逐题明细（judge correct / quality / L1）\n")
    w("| 题 | 维度 | " + " | ".join(ARM_ORDER) + " |")
    w("|---|" + "---|" * (len(ARM_ORDER) + 1))
    for q in qdoc["questions"]:
        qid = q["id"]
        cells = []
        for arm in ARM_ORDER:
            v = (judge["verdicts"].get(qid) or {}).get(arm)
            if not v:
                cells.append("—")
                continue
            l1 = ((judge["scores"].get(qid) or {}).get(arm) or {}).get("l1") or {}
            kw = l1.get("keyword_rate")
            cells.append(f"{v.get('correct')}/{v.get('quality')}"
                         f"{(' kw=' + str(kw)) if kw is not None else ''}")
        w(f"| {qid} | {q['dimension']} | " + " | ".join(cells) + " |")
    w("")
    w("## 6. 每臂工具调用数（实测，OMP 会话内 kb-mcp 工具调用）\n")
    w("| 题 | " + " | ".join(ARM_ORDER) + " |")
    w("|---|" + "---|" * len(ARM_ORDER))
    for q in qdoc["questions"]:
        qid = q["id"]
        cells = []
        for arm in ARM_ORDER:
            row = (results.get(qid) or {}).get(arm)
            cells.append(str(row.get("tool_call_count")) if row else "—")
        w(f"| {qid} | " + " | ".join(cells) + " |")
    w("")
    w("## 7. 方法与口径\n")
    w("- 每个单元 = 一个 OMP 进程（`ustc/qwen-flash`, thinking off, `--mode=json`），"
      "`--config` 覆盖层拒绝全部内置工具与本臂 kb-mcp 工具白名单之外的 kb 工具；模型在会话内自主调用 kb 工具并作答。")
    w("- 5 个检索臂对应系统的 5 条真实检索通道：hybrid（`kb_hybrid_search` 一站式双车道+Laya 判卷）、"
      "vector（`kb_search_vector` 传统稠密向量）、two_stage（`kb_search_two_stage` 关键词+图谱→向量）、"
      "librarian（`kb_list`→`kb_get_documents`→`kb_laya_judge`→`kb_doc_read` 逐级）、"
      "catalog（`kb_search` 仅元数据词法扫描）。")
    w("- 所有推理过程与作答均在知识库文档内，域外题必须如实拒答。")
    w("")
    w("## 8. 原始工件\n")
    w("- `dimension/dimension.json` — 汇总（每臂/每维度）")
    w("- `dimension/results.json` — 每个 (题,臂) 的完整 OMP 轨迹（工具调用、回答全文、耗时）")
    w("- `dimension/judge.json` — 判分（correct/quality/reason + L1 关键词/拒答信号）")
    w("- `dimension/ingest.json` / `ingest-create.json` — 入库链路证据")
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
