#!/usr/bin/env python3
"""BM25 baseline candidates: the backend's KeywordIndexService on the frozen fixture.

Runs with backend/.venv (jieba). Writes runs/<run>/bm25/bm25_candidates.json with
the BM25 score of every fixture document for every fixture question.

The index sees the document title and body only - no model-written description
and no tags - so it is the classical lexical baseline, not a second HMRS lane.
The service file is the one the running backend uses for its keyword stage; it
is loaded in place and never copied.

Run:  backend/.venv/Scripts/python.exe -X utf8 bm25_lane.py --run <name>
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import statistics
import sys
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--runs-root", default=None,
                        help="other directory to hold runs/<name>; used by the offline self-test")
    args = parser.parse_args()
    if args.runs_root:
        root = Path(args.runs_root).resolve()
        c.run_dir = lambda run: root / "runs" / run
    c.check_frozen(args.run)
    source = c.REPO / "backend/app/services/keyword_index_service.py"
    spec = importlib.util.spec_from_file_location("hmrs_keyword_index_service", source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    service = module.KeywordIndexService()
    fixture = json.loads(c.FIXTURE.read_bytes())
    documents = [{"path": f"{doc['collection']}/{doc['title']}.md", "name": doc["title"] + ".md",
                  "description": "", "content": doc["text"], "kb_id": doc["collection"],
                  "doc_id": doc["id"]} for doc in fixture["documents"]]
    service.build(documents)
    id_of = {doc["path"]: doc["doc_id"] for doc in documents}
    homes = {doc["collection"] for doc in fixture["documents"]}
    scores, scoped = {}, 0
    for question in fixture["questions"]:
        # The access mask of a restricted question is applied by the service's
        # own scoped search (postings and IDF inside the allowed shelves), not
        # by filtering a library-wide ranking afterwards.
        denied = set(question.get("denied_collections") or [])
        allowed = ({leaf for leaf in question["requested_collections"] if leaf not in denied}
                   if question.get("requested_collections") else homes - denied)
        scoped += bool(question.get("requested_collections"))
        hits = service.search(question["query"], top_k=len(documents), kb_ids=allowed)
        scores[question["id"]] = {id_of[hit["doc_path"]]: round(hit["score"], 6) for hit in hits}
    lengths = [len(doc["text"]) for doc in fixture["documents"]]
    result = {
        "fixture_sha256": c.sha(c.FIXTURE.read_bytes()),
        "service_path": str(source.relative_to(c.REPO)).replace("\\", "/"),
        "service_sha256": c.sha(source.read_bytes()),
        "parameters": {"k1": 1.5, "b": 0.75, "fields": ["name", "content"],
                       "tokenizer": "jieba.cut_for_search; tokens longer than one character; lowercased",
                       "bm25_max_content_chars": module.bm25_max_content_chars(),
                       "longest_document_chars": max(lengths),
                       "restricted_questions": "kb_ids = the shelves the access mask allows",
                       "score_rounding_decimals": 6},
        "documents": {doc["id"]: doc["collection"] for doc in fixture["documents"]},
        "scores": scores,
    }
    c.write_json(c.run_dir(args.run) / "bm25" / "bm25_candidates.json", result)
    counts = [len(value) for value in scores.values()]
    c.ledger(args.run, "bm25", "done", questions=len(scores), scoped_questions=scoped,
             mean_candidates=round(statistics.mean(counts), 2), min_candidates=min(counts),
             service_sha256=result["service_sha256"])
    print(f"bm25: {len(scores)} questions scored, candidates per question "
          f"{min(counts)}-{max(counts)} (mean {statistics.mean(counts):.1f})", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
