#!/usr/bin/env python3
"""Unified experiment report for the 2026-12-15 re-run: r2 + r3 + r4 (+ r4dim).

Reads only the run artefacts (report/summary.json, dimension/dimension.json,
dimension/judge.json). Produces a single Markdown document that states every
family of evidence with the exact numbers:

  1. verification ledger per run (VERIFY OK / acceptance checks / script hashes)
  2. restart + preflight evidence
  3. RQ1 filing, RQ2 lifecycle, RQ3 matched retrieval (13 policies x 2 reps)
  4. self-ablation + baselines + upper bound
  5. RQ4 question-dimension experiment (new long doc, 5 retrieval arms)
  6. what changed between r2/r3 and r4 (the December-15 system fixes)

    python -X utf8 -B build_unified_report.py --runs r2 r3 r4 --primary r4 --dim-run r4dim
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

ARM_ORDER = ("hierarchical", "faceted", "global", "no_shelf", "gate_rank",
             "ungated_short", "gate_short", "fallback", "parent_top1",
             "fallback_global", "bm25_flat", "rrf_flat", "full_context")


def load(run: str, rel: str):
    p = c.run_dir(run) / rel
    return json.loads(p.read_bytes()) if p.is_file() else None


def _row(table: list[dict]) -> dict:
    return {r["arm"]: r for r in table}


def _pct(a, b):
    return f"{a}/{b}" if b else "—"


def sec_pipeline(run: str, data: dict) -> list[str]:
    s = data
    L = []
    w = L.append
    w(f"## {run} — 冻结管线（S1–S5）\n")
    proc = s.get("process") or {}
    if proc.get("available"):
        checks = proc.get("checks") or {}
        comps = proc.get("components") or {}
        pids = []
        for k, v in comps.items():
            old = [p.get("pid") for p in (v.get("before") or [])]
            new = [p.get("pid") for p in (v.get("after") or [])]
            pids.append(f"{k} {old}→{new}{'' if v.get('restarted') else '(!)'}")
        w(f"- 重启预检：pass={proc.get('pass')}；" + "；".join(pids))
        w(f"- 金丝雀：pass={proc.get('canary', {}).get('pass')} 步骤 "
          f"{len(proc.get('canary_steps') or [])} 用时 {proc.get('canary', {}).get('seconds')}s；"
          f"目录 before==after {proc.get('same_collection_set')}")
        w(f"- 模型探针：{proc.get('model', {}).get('provider')}/{proc.get('model', {}).get('model')} "
          f"pass={proc.get('model', {}).get('pass')}")
    f = s.get("filing") or {}
    if f.get("available"):
        st = f.get("stability") or {}
        w(f"- **RQ1 归档**：content 三遍 {st.get('content_passes')}；title-only 三遍 "
          f"{st.get('title_only_passes')}；正文回读 {f.get('bodies_verified_byte_for_byte')}/24；"
          f"索引回执 {f.get('vector_receipts_confirmed')}/24；"
          f"McNemar p={((f.get('tests') or {}).get('content_vs_title_only_live_pass') or {}).get('p_exact_two_sided')}")
    life = s.get("lifecycle") or {}
    if life.get("available"):
        t = life.get("totals") or {}
        vis = life.get("visibility") or {}
        w(f"- **RQ2 生命周期**：record {t.get('record', {}).get('passed')}/{t.get('record', {}).get('planned')}，"
          f"pagination {t.get('pagination', {}).get('passed')}/{t.get('pagination', {}).get('planned')}，"
          f"statistics {t.get('statistics', {}).get('passed')}/{t.get('statistics', {}).get('planned')}，"
          f"UUID {t.get('uuid_read_or_404', {}).get('passed')}/{t.get('uuid_read_or_404', {}).get('planned')}，"
          f"写回执 {t.get('write_receipt', {}).get('passed')}/{t.get('write_receipt', {}).get('planned')}，"
          f"四路可见性 {life.get('visibility_passed')}/{life.get('visibility_planned')}；"
          f"三试验 × 10 检查点，misses={len(life.get('misses') or [])}")
    reps = s.get("replicates") or {}
    if reps:
        w("\n### RQ3 匹配检索（13 策略 × 2 重复）\n")
        w("| 策略 | " + " | ".join(f"{rep} exact/18 · gold/30 · chars" for rep in reps) + " |")
        w("|---|" + "---|" * len(reps))
        for arm in ARM_ORDER:
            cells = []
            for rep, d in reps.items():
                t = _row(d.get("arm_table") or [])
                if arm in t:
                    r = t[arm]
                    cells.append(f"{r['exact_answerable']}/18 · {r['presented_pack_named_gold_passages']}/30 · "
                                 f"{r['mean_read_chars']:.0f}")
                else:
                    cells.append("—")
            w(f"| {arm} | " + " | ".join(cells) + " |")
        w("")
        # expectations
        for rep, d in reps.items():
            ex = {e["id"]: e["holds"] for e in (d.get("expectations") or [])}
            w(f"- {rep} expectations: " + ", ".join(f"E{k}={'成立' if v else '证伪'}" for k, v in ex.items()))
            fn = d.get("scope_funnel") or {}
            w(f"- {rep} scope funnel: parent {fn.get('parent_stage_covers_gold')} → "
              f"leaf {fn.get('hierarchical_covers_gold')} → facets {fn.get('faceted_covers_gold')}")
    ps = s.get("pipeline_scripts") or {}
    w(f"- 脚本哈希：{len(ps.get('sha256') or {})} 个脚本在各阶段一致 = {ps.get('identical_across_stages')}")
    m = s.get("model") or {}
    w(f"- 模型审计：providers={m.get('providers')}；检索调用 tokens={m.get('retrieval_tokens')}")
    w("")
    return L


def sec_dimension(dim_run: str) -> list[str]:
    root = c.run_dir(dim_run) / "dimension"
    summary = load(dim_run, "dimension/dimension.json")
    if not summary:
        return [f"## RQ4 问题维度实验（{dim_run}）\n\n未找到 dimension.json。\n"]
    judge = load(dim_run, "dimension/judge.json") or {}
    results = load(dim_run, "dimension/results.json") or {}
    doc = summary.get("document") or {}
    L = []
    w = L.append
    w(f"## RQ4 问题维度 × 检索策略（run `{dim_run}`）\n")
    w(f"- 文档：{doc.get('title')}（{doc.get('chars'):,} 字符，新文档，>60k 阈值，A2.5 切分后直接入库）")
    w(f"- 入库：split={doc.get('split')} part_count={doc.get('part_count')} "
      f"strategy={doc.get('strategy')} planner={doc.get('planner')} kb={doc.get('kb_id')}")
    w(f"- 问题：{summary.get('questions')} 题（6 维度）；检索臂：{summary.get('arms')}；"
      f"每格 = OMP `{summary.get('model')}` 一次真实会话（kb-mcp 工具白名单）\n")
    w("| 检索臂 | 正确(全部) | 正确(文档内) | 拒答正确 | 平均质量 | 平均质量(文档内) |")
    w("|---|---:|---:|---:|---:|---:|")
    for arm in summary.get("arms") or []:
        a = summary["per_arm"][arm]
        w(f"| {arm} | {a['correct']}/{a['n']} | {a['correct_in_doc']}/{a['n_in_doc']} | "
          f"{a['abstention_correct']}/{a['n_off']} | {a['mean_quality']} | {a['mean_quality_in_doc']} |")
    w("")
    w("### 维度 × 检索臂（correct/n (quality)）\n")
    by = summary.get("by_dimension") or {}
    arms = summary.get("arms") or []
    w("| 维度 | " + " | ".join(arms) + " |")
    w("|---|" + "---|" * len(arms))
    for dim in by:
        cells = []
        for arm in arms:
            v = (by[dim] or {}).get(arm)
            cells.append(f"{v['correct']}/{v['n']} ({v['quality']})" if v else "—")
        w(f"| {dim} | " + " | ".join(cells) + " |")
    w("")
    w("### 逐题明细（judge correct/quality，工具调用数）\n")
    qdoc = c.load_json(c.CANON / "dimension" / "questions.json")
    w("| 题 | 维度 | " + " | ".join(arms) + " |")
    w("|---|" + "---|" * (len(arms) + 1))
    for q in qdoc["questions"]:
        qid = q["id"]
        cells = []
        for arm in arms:
            v = ((judge.get("verdicts") or {}).get(qid) or {}).get(arm) or {}
            r = ((results.get(qid) or {}).get(arm) or {})
            if not v and not r:
                cells.append("—")
            else:
                cells.append(f"{v.get('correct')}/{v.get('quality')} (t{r.get('tool_call_count', 0)})")
        w(f"| {qid} | {q['dimension']} | " + " | ".join(cells) + " |")
    w("")
    # anomalies / retries (recorded, never edited)
    n_verdicts = sum(len((judge.get("verdicts") or {}).get(q["id"]) or {}) for q in qdoc["questions"])
    n_none = sum(1 for q in qdoc["questions"]
                 for a in arms if ((judge.get("verdicts") or {}).get(q["id"]) or {}).get(a, {}).get("correct") is None)
    short = []
    retried = []
    flagged = []
    for q in qdoc["questions"]:
        qid = q["id"]
        for arm in arms:
            r = (results.get(qid) or {}).get(arm) or {}
            ans = (r.get("answer") or "").strip()
            if ans and len(ans) < 40:
                short.append(f"{qid}/{arm}: {ans[:60]!r}")
            atts = r.get("attempts") or []
            if len(atts) > 1:
                retried.append(f"{qid}/{arm} x{len(atts)}")
            if r.get("answer_malformed_after_retries"):
                flagged.append(f"{qid}/{arm}")
    w("### 异常与重试记录（原样保留，未删改）\n")
    w(f"- judge 有效判定：{n_verdicts} 格中 correct 为 null 的 {n_none} 格")
    w(f"- 重试过的格（畸形/空回答重跑，attempts>1）：{len(retried)}"
      + (f" — {', '.join(retried)}" if retried else ""))
    w(f"- 重试后仍畸形：{len(flagged)}" + (f" — {', '.join(flagged)}" if flagged else "（无）"))
    w(f"- 退化短回答（<40 字符，原样计分）：{len(short)}" + (f" — {'; '.join(short)}" if short else "（无）"))
    w("")
    return L


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--runs", nargs="+", default=["r2", "r3", "r4"])
    ap.add_argument("--primary", default="r4")
    ap.add_argument("--dim-run", default="r4dim")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    L = ["# HMRS 实验统一结果报告（2026-12-15 重跑轮）\n",
         "数据来源：`experiments/final-pipeline/runs/`（每个数字由 build_unified_report.py 从 "
         "report/summary.json、dimension/dimension.json 等原始工件读取，未手工填写）。\n",
         "模型与 harness：所有模型决策 OMP `ustc/qwen-flash`；夹具与协议文件冻结（SHA-256 校验）。\n"]
    for run in args.runs:
        s = load(run, "report/summary.json")
        if not s:
            L.append(f"## {run}\n\n未找到 report/summary.json（summarize 尚未完成）。\n")
            continue
        L += sec_pipeline(run, s)
        L.append("")
    L += sec_dimension(args.dim_run)
    text = "\n".join(L)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")
        print(f"written {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
