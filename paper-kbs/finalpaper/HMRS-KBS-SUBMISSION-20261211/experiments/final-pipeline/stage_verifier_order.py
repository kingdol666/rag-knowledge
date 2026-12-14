#!/usr/bin/env python3
"""S4 evidence-only diagnostic: verifier-score order against retrieval rank.

For each answerable unrestricted question the pool is the eight RRF candidates
(dense and BM25 lists). Every pooled document is read with the recorded read
budget and scored by the real Laya engine. The same pool is then ordered three
ways - dense score, RRF score, Laya verifier score - and compared on gold rank
and on gold passages inside the pack. No answer is regenerated, so this
describes candidate order on this fixture and says nothing about answer quality.

Run with the kb-mcp Python environment:  stage_verifier_order.py --run <name> --rep N
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
from datetime import timedelta
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

base = c.load_canonical("run", "retrieval/run.py")
ORDERS = ("dense", "rrf", "verifier")
RRF_K = 60
METRICS = ("gold_in_top3", "gold_in_top5", "all_gold_covered_top3")


def fusion(dense: dict, lexical: dict) -> dict:
    """Reciprocal-rank fusion over the union of two scored lists (k = 60)."""
    dense_rank = sorted(dense, key=lambda doc: (-dense[doc], doc))
    lexical_rank = sorted(lexical, key=lambda doc: (-lexical[doc], doc))
    score = {}
    for doc in set(dense) | set(lexical):
        value = 0.0
        if doc in dense_rank:
            value += 1 / (RRF_K + dense_rank.index(doc) + 1)
        if doc in lexical_rank:
            value += 1 / (RRF_K + lexical_rank.index(doc) + 1)
        score[doc] = value
    return score


def summarize(payload: dict) -> dict:
    rows = list(payload["questions"].values())
    summary: dict = {"questions": len(rows), "orders": {}}
    for order in ORDERS:
        values = [row["orders"][order] for row in rows]
        ranks = [value["gold_doc_rank"] for value in values if value["gold_doc_rank"] is not None]
        summary["orders"][order] = {
            "gold_in_top3": sum(value["gold_in_top3"] for value in values),
            "gold_in_top5": sum(value["gold_in_top5"] for value in values),
            "all_gold_covered_top3": sum(value["all_gold_covered_top3"] for value in values),
            "gold_passages_covered_top3": sum(value["gold_passages_covered_top3"] for value in values),
            "mean_gold_doc_rank": round(statistics.mean(ranks), 2) if ranks else None,
            "mean_pack_chars_top3": round(statistics.mean(value["pack_chars_top3"] for value in values), 1)}
    summary["paired"] = {
        f"{left}_vs_{right}": {
            metric: c.mcnemar_exact([row["orders"][left][metric] for row in rows],
                                    [row["orders"][right][metric] for row in rows])
            for metric in METRICS}
        for left, right in (("rrf", "verifier"), ("dense", "verifier"), ("dense", "rrf"))}
    scored = [(item["laya"], item["doc"] in row["gold_docs"])
              for row in rows for item in row["pool"] if item["laya"] is not None]
    unscored = sum(item["laya"] is None for row in rows for item in row["pool"])
    every = [score for score, _ in scored]
    gold = [score for score, is_gold in scored if is_gold]
    other = [score for score, is_gold in scored if not is_gold]
    summary["laya"] = {
        "pool_documents": len(scored) + unscored, "scored": len(scored), "unscored": unscored,
        "score_min": min(every, default=None), "score_median": statistics.median(every) if every else None,
        "score_max": max(every, default=None),
        "at_or_above_0_5": sum(score >= 0.5 for score in every),
        "mean_gold_documents": round(statistics.mean(gold), 4) if gold else None,
        "mean_other_documents": round(statistics.mean(other), 4) if other else None}
    return summary


async def collect(rep_dir, lexical: dict) -> dict:
    fixture = json.loads(c.FIXTURE.read_bytes())
    searches = base.load("searches.json")
    questions = [q for q in fixture["questions"]
                 if q["expected_status"] == "answered" and not q.get("requested_collections")]
    cache: dict[str, dict] = {}

    async def read(doc):
        if doc not in cache:
            cache[doc] = await runner.read(doc)
        return cache[doc]

    output: dict = {"model": base.MODEL, "fixture_sha256": base.sha("fixture.json"),
                    "pool": "eight RRF candidates (dense and BM25 lists)",
                    "questions": {}}
    with TemporaryDirectory(prefix="hmrs-omp-order-") as scratch:
        async with base.sse_client("http://127.0.0.1:8000/sse", sse_read_timeout=900) as (read_, write):
            async with base.ClientSession(read_, write, read_timeout_seconds=timedelta(seconds=150)) as session:
                await session.initialize()
                runner = base.Experiment(session, scratch)
                for q in questions:
                    qid = q["id"]
                    dense = {doc: score for leaf in searches[qid]
                             for doc, score in searches[qid][leaf].get("hits", {}).items()}
                    lexical_scores = lexical["scores"].get(qid, {})
                    merged = fusion(dense, lexical_scores)
                    pool = sorted(merged, key=lambda doc: (-merged[doc], doc))[:8]
                    laya: dict[str, float] = {}
                    for start in range(0, len(pool), 4):
                        batch = pool[start:start + 4]
                        inputs = [dict(doc_path=runner.documents[doc]["path"],
                                       content=(await read(doc))["text"]) for doc in batch]
                        reply = await runner.call(
                            "kb_laya_judge", query=q["query"], documents=json.dumps(inputs),
                            criterion="evidence", threshold=0.5, max_evidence_chars=8000,
                            include_text=True)
                        data = reply.get("jev", reply)
                        c.require(data.get("real_engine") is True and data.get("status") == "ok",
                                  f"{qid}: Laya failed to score every supplied passage")
                        for record in data.get("scores") or []:
                            doc = runner.path_ids[base.normalize_path(record["doc_path"])]
                            score = record.get("score")
                            if isinstance(score, (int, float)):
                                laya[doc] = max(laya.get(doc, float("-inf")), float(score))
                    orders = {
                        "dense": sorted(pool, key=lambda d: (-(dense.get(d) or -1.0), d)),
                        "rrf": list(pool),
                        "verifier": sorted(pool, key=lambda d: (laya.get(d) is None, -(laya.get(d) or 0.0), d))}
                    gold_docs = {gold["doc"] for gold in q["expected"]}
                    metrics = {}
                    for label, order in orders.items():
                        pack = runner.pack([cache[doc] for doc in order[:3]], False)
                        covered = sum(any(gold["quote"] in span["text"] for span in pack
                                          if span["doc"] == gold["doc"]) for gold in q["expected"])
                        found = [position for position, doc in enumerate(order) if doc in gold_docs]
                        metrics[label] = {
                            "order": order, "gold_in_top3": bool(gold_docs & set(order[:3])),
                            "gold_in_top5": bool(gold_docs & set(order[:5])),
                            "gold_doc_rank": found[0] + 1 if found else None,
                            "gold_passages_covered_top3": covered,
                            "all_gold_covered_top3": covered == len(q["expected"]),
                            "pack_chars_top3": sum(len(span["text"]) for span in pack)}
                    output["questions"][qid] = {
                        "query": q["query"], "question_class": q["question_class"],
                        "gold_docs": sorted(gold_docs),
                        "pool": [{"doc": doc, "dense": dense.get(doc), "bm25": lexical_scores.get(doc),
                                  "rrf": round(merged[doc], 8), "laya": laya.get(doc)} for doc in pool],
                        "orders": metrics}
                    print(f"{qid}: gold rank dense={metrics['dense']['gold_doc_rank']} "
                          f"rrf={metrics['rrf']['gold_doc_rank']} verifier={metrics['verifier']['gold_doc_rank']}",
                          flush=True)
    output["summary"] = summarize(output)
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--rep", type=int, required=True)
    args = parser.parse_args()
    c.check_frozen(args.run)
    if c.done(args.run, "verifier-order", rep=args.rep):
        print(f"verifier-order rep{args.rep}: already done")
        return 0
    rep_dir = c.run_dir(args.run) / "retrieval" / f"rep{args.rep}"
    c.require((rep_dir / "searches.json").is_file(), "run stage_retrieval for this replicate first")
    lexical = c.load_json(c.run_dir(args.run) / "bm25" / "bm25_candidates.json")
    base.HERE = rep_dir
    c.require(lexical["fixture_sha256"] == base.sha("fixture.json"), "BM25 candidates used another fixture")
    c.ledger(args.run, "verifier-order", "start", rep=args.rep, scripts=c.script_hashes())
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    try:
        output = asyncio.run(collect(rep_dir, lexical))
    except Exception as exc:
        c.ledger(args.run, "verifier-order", "fail", rep=args.rep, error=f"{type(exc).__name__}: {exc}"[:300])
        raise
    c.write_json(rep_dir / "verifier-order.json", output)
    c.ledger(args.run, "verifier-order", "done", rep=args.rep, summary=output["summary"])
    print(json.dumps(output["summary"]["orders"], indent=1), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
