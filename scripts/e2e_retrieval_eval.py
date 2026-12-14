# -*- coding: utf-8 -*-
"""e2e_retrieval_eval.py — 检索模式对照评测（真实 MCP 调用，无任何硬编码结果）。

对同一批问题分别跑四种检索模式，记录每个模式返回的文档列表，
与人工标注的 gold 文档比对，输出 Recall@1/@3/@5、MRR 与原始命中。

模式：
  lexical   kb_search            词法 name+description 扫描
  vector    kb_search_vector     稠密向量
  two_stage kb_search_two_stage  两阶段（关键词+图谱 → 向量）
  hybrid    kb_hybrid_search     双通道 + Laya 判卷 + 文档级裁剪

用法（在仓库根目录）：
  python -X utf8 scripts/e2e_retrieval_eval.py --kb-root 0a70d64b-... --out logs/e2e-20261211/retrieval-eval.json
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MCP_CALL = REPO / "scripts" / "mcp_call.py"

# 问题集：gold 用文档文件名关键词匹配（大小写不敏感、子串）
QUESTIONS = [
    {
        "qid": "Q1",
        "query": "RoBERTa 相比 BERT 在预训练策略上做了哪些改动",
        "rewrite": "RoBERTa improves BERT pretraining by removing next sentence prediction, "
                   "using dynamic masking, larger batches, more data and longer training.",
        "gold": ["roberta"],
        "type": "single",
    },
    {
        "qid": "Q2",
        "query": "word2vec 的 skip-gram 模型如何训练词向量",
        "rewrite": "word2vec skip-gram trains word vectors by predicting context words "
                   "from a center word, using negative sampling or hierarchical softmax.",
        "gold": ["word2vec"],
        "type": "single",
    },
    {
        "qid": "Q3",
        "query": "生成对抗网络的极小极大目标函数是什么",
        "rewrite": "Generative adversarial networks train a generator and a discriminator "
                   "with a minimax two-player game objective.",
        "gold": ["gan"],
        "type": "single",
    },
    {
        "qid": "Q4",
        "query": "残差网络解决了深层网络训练中的什么问题",
        "rewrite": "Residual networks use identity shortcut connections to ease the training "
                   "of very deep networks and address the degradation problem.",
        "gold": ["resnet"],
        "type": "single",
    },
    {
        "qid": "Q5",
        "query": "预训练语言模型和图像分类模型分别采用什么训练目标",
        "rewrite": "Pretrained language models use masked language modelling objectives while "
                   "image classification models use cross-entropy over class labels.",
        "gold": ["roberta", "resnet"],
        "type": "cross",
    },
    {
        "qid": "Q6",
        "query": "量子退火机的相干时间是多少",
        "rewrite": "What is the coherence time of a quantum annealer.",
        "gold": [],
        "type": "unanswerable",
    },
]


def mcp(tool: str, payload: dict, raw: bool = True, timeout: int = 300) -> dict:
    """调用 kb-mcp 工具，返回解析后的 JSON。"""
    args = [sys.executable, "-X", "utf8", str(MCP_CALL), tool, json.dumps(payload, ensure_ascii=False)]
    if raw:
        args.append("--raw")
    proc = subprocess.run(args, cwd=str(REPO), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
    out = (proc.stdout or "").strip()
    # mcp_call 可能打印前缀说明；取第一个 { 开始的 JSON
    idx = out.find("{")
    if idx < 0:
        return {"_error": "no json", "_stdout": out[:500], "_stderr": (proc.stderr or "")[:500]}
    try:
        return json.loads(out[idx:])
    except json.JSONDecodeError:
        # 可能是多个 JSON 对象串联（截断保护未开时不应出现）
        return {"_error": "bad json", "_stdout": out[:800]}


def norm(p: str) -> str:
    return (p or "").replace("\\", "/").lower()


def hit_rank(paths: list[str], gold: list[str]) -> list[int | None]:
    """每个 gold 文档在结果列表中的首次名次（1-based），未命中为 None。"""
    ranks = []
    for g in gold:
        r = None
        for i, p in enumerate(paths, 1):
            if g.lower() in norm(p):
                r = i
                break
        ranks.append(r)
    return ranks


def extract_paths(mode: str, data: dict) -> list[str]:
    """从各模式返回里取出有序的文档路径列表。"""
    if not isinstance(data, dict) or data.get("_error"):
        return []
    if mode == "lexical":
        rows = data.get("results") or data.get("documents") or []
    elif mode in ("vector", "two_stage"):
        rows = data.get("results") or []
    elif mode == "hybrid":
        rows = []
        for key in ("cut",):
            cut = data.get(key) or {}
            rows.extend(cut.get("kept") or [])
        if not rows:
            rows = data.get("merged") or data.get("candidates") or []
    else:
        rows = []
    paths = []
    for r in rows:
        if isinstance(r, dict):
            p = r.get("doc_path") or r.get("path") or r.get("document_path") or ""
            if p:
                paths.append(str(p))
    return paths


def run_mode(mode: str, q: dict, kb_id: str) -> dict:
    if mode == "lexical":
        return mcp("kb_search", {"query": q["query"], "top_k": 10})
    if mode == "vector":
        return mcp("kb_search_vector", {"query": q["rewrite"], "kb_id": kb_id,
                                        "top_k": 10, "score_threshold": 0.35,
                                        "balance_kbs": True, "slim": True})
    if mode == "two_stage":
        return mcp("kb_search_two_stage", {"query": q["rewrite"], "kb_id": kb_id,
                                           "stage1_top_k": 20, "stage2_top_k": 10,
                                           "score_threshold": 0.0, "slim": True})
    if mode == "hybrid":
        return mcp("kb_hybrid_search", {"query": q["rewrite"], "kb_scope": kb_id,
                                        "top_k": 30, "candidate_cap": 12,
                                        "judge_batch": 6, "read_top": 5,
                                        "enable_judge": True, "score_threshold": 0.35})
    raise ValueError(mode)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kb-root", required=True, help="父 KB uuid（检索其及子库）")
    ap.add_argument("--out", default="logs/e2e-20261211/retrieval-eval.json")
    ap.add_argument("--modes", default="lexical,vector,two_stage,hybrid")
    args = ap.parse_args()

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    report = {"kb_root": args.kb_root, "modes": modes, "questions": QUESTIONS, "runs": []}

    for q in QUESTIONS:
        for mode in modes:
            print(f"[run] {q['qid']} {mode} ...", flush=True)
            try:
                data = run_mode(mode, q, args.kb_root)
            except Exception as exc:  # noqa: BLE001
                data = {"_error": repr(exc)}
            paths = extract_paths(mode, data)
            ranks = hit_rank(paths, q["gold"])
            report["runs"].append({
                "qid": q["qid"], "type": q["type"], "mode": mode,
                "gold": q["gold"], "ranks": ranks,
                "n_results": len(paths), "top_paths": paths[:10],
                "raw_keys": sorted(data.keys()) if isinstance(data, dict) else None,
                "error": data.get("_error") if isinstance(data, dict) else None,
            })

    # 汇总
    summary = {}
    for mode in modes:
        rows = [r for r in report["runs"] if r["mode"] == mode and r["type"] != "unanswerable"]
        rec = {1: 0, 3: 0, 5: 0}
        rr_sum, gold_total = 0.0, 0
        for r in rows:
            for rk in r["ranks"]:
                gold_total += 1
                if rk is None:
                    continue
                rr_sum += 1.0 / rk
                for k in rec:
                    if rk <= k:
                        rec[k] += 1
        summary[mode] = {
            "gold_total": gold_total,
            "recall@1": round(rec[1] / gold_total, 4) if gold_total else None,
            "recall@3": round(rec[3] / gold_total, 4) if gold_total else None,
            "recall@5": round(rec[5] / gold_total, 4) if gold_total else None,
            "mrr": round(rr_sum / gold_total, 4) if gold_total else None,
        }
    report["summary"] = summary

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
