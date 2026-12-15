#!/usr/bin/env python3
"""GHR vs traditional vector retrieval benchmark on the frozen hierarchy fixture.

Rebuilds the 24-document / 6-leaf / 2-parent fixture (retrieval/fixture.json,
with the recorded document descriptions/tags from r4 ingestion metadata) under
a temporary root KB in the live system, then runs the 18 answerable questions
through:
  - vector:    kb_search_vector(kb_id=root, top_k=12, slim=false)  (traditional dense retrieval)
  - two_stage: kb_search_two_stage(kb_id=root, stage1=20, stage2=12, slim=false)
  - ghr:       kb_hier_search(kb_scope=root, top_k=12, candidate_cap=12)

Measurements per question (deterministic, no LLM):
  - gold quote coverage: expected quotes found verbatim (whitespace-normalized)
    in the returned chunk contents (any / all / fraction)
  - expected document recall in returned chunks and MRR of first gold chunk
  - GHR route diagnostics (gold document in selected route docs, confidence,
    scope_fallback)
Finally deletes the temporary root KB tree and verifies the catalogue size
returns to its initial count.

Run with the kb-mcp venv Python from anywhere:
    python -X utf8 -B run_hier_benchmark.py --out results-hier.json
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXP = HERE.parent
REPO = next(p for p in EXP.parents if (p / "scripts/mcp_call.py").is_file())
PY = sys.executable
MCP = REPO / "scripts/mcp_call.py"
WEB_BASE = "http://127.0.0.1:6789"


def _web_token() -> str:
    # Prefer .env MCP_AUTH_TOKEN (the token the running backend was started
    # with); storage/loop-auth.json can hold a stale login token after restarts.
    try:
        for line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("MCP_AUTH_TOKEN=") and line.split("=", 1)[1].strip():
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    loop = REPO / "storage" / "loop-auth.json"
    if loop.exists():
        try:
            tok = json.loads(loop.read_text(encoding="utf-8")).get("token")
            if tok:
                return tok
        except Exception:
            pass
    return ""


def web_json(method: str, path: str, payload: dict, timeout: float = 120.0) -> dict:
    import urllib.request
    if not path.startswith("/api/kb/"):
        raise RuntimeError(f"refusing non-KB web path: {path!r}")
    req = urllib.request.Request(
        WEB_BASE + path, method=method,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + _web_token()})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def mcp(tool: str, arguments: dict, timeout: float = 180.0) -> dict:
    proc = subprocess.run(
        [PY, "-X", "utf8", str(MCP), tool, json.dumps(arguments, ensure_ascii=False), "--raw"],
        cwd=str(REPO), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
    out = proc.stdout or ""
    i, j = out.find("{"), out.rfind("}")
    if i < 0 or j <= i:
        raise RuntimeError(f"{tool}: no JSON in MCP output: {out[:300]!r} stderr={proc.stderr[:200]!r}")
    return json.loads(out[i:j + 1])


def norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def norm_path(p: str) -> str:
    return (p or "").replace("\\", "/").casefold()


def wait_task(task_id, seconds: float = 300.0) -> dict:
    if not task_id:
        return {"status": "missing"}
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        data = mcp("kb_task_status", {"task_id": task_id}, timeout=60)
        if data.get("status") in ("done", "failed", "error"):
            return data
        time.sleep(2)
    return {"status": "timeout"}


def ensure_kb(name: str, description: str, parent_id: str = "") -> str:
    """Create a KB with retry; tolerate a response timeout after server-side creation."""
    last = None
    for attempt in range(3):
        args = {"name": name, "description": description}
        if parent_id:
            args["parent_id"] = parent_id
        try:
            r = mcp("kb_create", args, timeout=240)
            kid = (r.get("knowledgeBase") or {}).get("id")
            if kid:
                return kid
            last = r
        except Exception as exc:  # response may time out after the KB was created
            last = exc
        try:
            rows = mcp("kb_list", {"lightweight": True}).get("catalog") or []
            for row in rows:
                if (row.get("name") == name
                        and (row.get("parent_id") or "") == (parent_id or "")):
                    return row.get("kb_id")
        except Exception:
            pass
        time.sleep(3)
    raise RuntimeError(f"kb_create {name!r} failed after retries: {last}")


def build_fixture(tag: str, decoys_per_doc: int = 0) -> dict:
    fixture = json.loads((EXP / "retrieval" / "fixture.json").read_text(encoding="utf-8"))
    ing = json.loads((EXP / "final-pipeline" / "runs" / "r4" / "retrieval" / "rep1"
                      / "ingestion.json").read_text(encoding="utf-8"))
    root_name = f"{tag}-root"
    root_id = ensure_kb(
        root_name,
        "Craft showcase field records: Show Setup (staging, printed signs, "
        "transport) and Sample Studio (ceramic, paper and textile samples).")
    kb_ids = {"__root__": root_id}
    try:
        for p in fixture["parents"]:
            kb_ids[p["id"]] = ensure_kb(p["name"], p["description"], root_id)
        for c in fixture["collections"]:
            kb_ids[c["id"]] = ensure_kb(c["name"], c["description"],
                                         kb_ids[c["parent"]])
        quotes_by_doc = {}
        for q in fixture.get("questions") or []:
            for g in q.get("expected") or []:
                quotes_by_doc.setdefault(g["doc"], []).append(g["quote"])
        coll_names = {c["id"]: c["name"] for c in fixture["collections"]}
        doc_paths = {}
        decoy_paths = []
        for d in fixture["documents"]:
            meta = (ing.get("documents") or {}).get(d["id"]) or {}
            name = Path(meta.get("path") or (d["title"] + ".md")).name
            r = web_json("POST", "/api/kb/documents/create", {
                "kbId": kb_ids[d["collection"]], "name": name, "content": d["text"],
                "description": meta.get("description") or f"{d['title']} ({d['collection']})",
            })
            if r.get("success") is False:
                raise RuntimeError(f"documents/create {d['id']} failed: {r}")
            doc = r.get("document") or {}
            path = doc.get("path") or doc.get("doc_path")
            if not path:
                docs = mcp("kb_get_documents", {"kb_id": kb_ids[d["collection"]],
                                                "lightweight": False})
                rows = docs.get("catalog") or docs.get("documents") or []
                hit = next((x for x in rows if x.get("name") == name), None)
                path = (hit or {}).get("path") or (hit or {}).get("doc_path") or ""
            if not path:
                raise RuntimeError(f"no path for fixture doc {d['id']}")
            doc_paths[d["id"]] = path
            if meta.get("tags") and path:
                try:
                    web_json("PATCH", "/api/kb/documents/tags",
                             {"kbId": kb_ids[d["collection"]], "docPath": path,
                              "tags": meta.get("tags") or []})
                except Exception:
                    pass
            if decoys_per_doc > 0:
                base = d["text"]
                for quote in quotes_by_doc.get(d["id"], []):
                    if quote and quote in base:
                        mid = max(1, len(quote) // 2)
                        mutated = quote[:mid] + " (draft variant) " + quote[mid:]
                        base = base.replace(quote, mutated)
                # Repeat the draft body so each near-duplicate yields several
                # chunks (content crowding for dense retrieval) while never
                # containing any gold quote.
                draft_body = (base + "\n\n" +
                              "Draft variant notes: superseded working copy, not the approved "
                              "production record, no verified measurements. " + base)
                stem = Path(name).stem
                for k in range(1, decoys_per_doc + 1):
                    dname = f"{stem} (draft variant {k}).md"
                    dr = web_json("POST", "/api/kb/documents/create", {
                        "kbId": kb_ids[d["collection"]], "name": dname, "content": draft_body,
                        "description": f"Draft variant {k} of {d['title']} ({coll_names.get(d['collection'], '')} shelf); unapproved working notes superseded by the production record.",
                    })
                    if dr.get("success") is False:
                        raise RuntimeError(f"documents/create decoy {d['id']}/{k} failed: {dr}")
                    dd = dr.get("document") or {}
                    decoy_paths.append(dd.get("path") or dd.get("doc_path") or dname)
        # Backend reindex is per KB (it does not recurse into sub-KBs): rebuild every leaf.
        reindex_status = {}
        for c in fixture["collections"]:
            kid = kb_ids[c["id"]]
            task = mcp("kb_reindex", {"kb_id": kid, "force": True}, timeout=300)
            tid = task.get("task_id") or (task.get("result") or {}).get("task_id")
            settled = wait_task(tid, 600)
            reindex_status[c["id"]] = settled.get("status")
        settled = {"status": "done" if all(v == "done" for v in reindex_status.values())
                   else reindex_status}
        # Warm the lazily rebuilt BM25 index so two-stage lanes do not time out.
        import urllib.request
        try:
            mcp("kb_search_two_stage", {"query": "warm", "kb_id": root_id,
                                          "stage1_top_k": 2, "stage2_top_k": 1,
                                          "response_budget_ms": 1000}, timeout=30)
        except Exception:
            pass
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen("http://127.0.0.1:8770/api/v1/health", timeout=5) as rr:
                    h = json.loads(rr.read().decode("utf-8", "replace"))
                k = h.get("keyword_index") or {}
                if k.get("ready") and not k.get("building"):
                    break
            except Exception:
                pass
            time.sleep(5)
        probe = mcp("kb_search_vector", {
            "query": "craft showcase fixture probe", "kb_id": root_id,
            "top_k": 3, "score_threshold": 0.0, "slim": False,
            "wait_budget_ms": 30000}, timeout=120)
        return {"root_id": root_id, "root_name": root_name, "kb_ids": kb_ids,
                "doc_paths": doc_paths, "decoy_paths": decoy_paths,
                "reindex": settled.get("status"), "probe_count": probe.get("count")}
    except Exception:
        cleanup(kb_ids)
        raise


def cleanup(kb_ids: dict) -> None:
    # delete leaves -> parents -> root (children first)
    order = [k for k in kb_ids if k not in ("__root__",) and k.startswith("c")] + \
            [k for k in kb_ids if k.startswith("p")] + ["__root__"]
    for key in order:
        kid = kb_ids.get(key)
        if not kid:
            continue
        try:
            mcp("kb_delete", {"kb_id": kid}, timeout=120)
        except Exception:
            pass


def score_results(question: dict, results: list, doc_paths: dict) -> dict:
    expected = question.get("expected") or []
    chunks = [norm_text(r.get("content") or "") for r in results]
    paths = [norm_path(r.get("doc_path") or "") for r in results]
    quote_ranks = []
    for g in expected:
        qn = norm_text(g["quote"])
        rank = None
        for i, ch in enumerate(chunks, 1):
            if qn and qn in ch:
                rank = i
                break
        quote_ranks.append(rank)
    exp_paths = [norm_path(doc_paths.get(g["doc"], "")) for g in expected]
    doc_hits = []
    for p in exp_paths:
        rank = next((i for i, rp in enumerate(paths, 1) if p and rp == p), None)
        doc_hits.append(rank)
    ranks = [r for r in quote_ranks if r is not None]
    covered = len(ranks)
    first = min(ranks) if ranks else None
    return {
        "n_expected": len(expected),
        "quotes_covered": covered,
        "quote_coverage": round(covered / len(expected), 3) if expected else None,
        "any_gold": covered > 0,
        "all_gold": bool(expected) and covered == len(expected),
        "first_hit_rank": first,
        "doc_hits": sum(1 for r in doc_hits if r is not None),
        "doc_recall": round(sum(1 for r in doc_hits if r is not None) / len(exp_paths), 3)
        if exp_paths else None,
        "doc_first_rank": min((r for r in doc_hits if r is not None), default=None),
        "returned_chunks": len(results),
        "returned_chars": sum(len(r.get("content") or "") for r in results),
    }


def aggregate(rows: list[dict], arm: str) -> dict:
    vals = [r["arms"][arm]["metrics"] for r in rows]
    got = [v for v in vals if v.get("quote_coverage") is not None]
    n = len(vals)
    firsts = [v["first_hit_rank"] for v in vals if v.get("first_hit_rank")]
    return {
        "questions": n,
        "any_gold_questions": sum(1 for v in vals if v["any_gold"]),
        "all_gold_questions": sum(1 for v in vals if v["all_gold"]),
        "any_gold_rate": round(sum(1 for v in vals if v["any_gold"]) / n, 3) if n else None,
        "all_gold_rate": round(sum(1 for v in vals if v["all_gold"]) / n, 3) if n else None,
        "mean_quote_coverage": round(sum(v["quote_coverage"] for v in got) / len(got), 3)
        if got else None,
        "total_quotes_covered": sum(v["quotes_covered"] for v in vals),
        "total_quotes": sum(v["n_expected"] for v in vals),
        "mean_doc_recall": round(sum(v["doc_recall"] for v in vals if v["doc_recall"] is not None)
                                 / len(vals), 3) if vals else None,
        "mrr_first_gold": round(sum(1.0 / f for f in firsts) / n, 3) if n else None,
        "mean_first_hit_rank": round(sum(firsts) / len(firsts), 2) if firsts else None,
        "mean_returned_chunks": round(sum(v["returned_chunks"] for v in vals) / n, 2),
        "mean_returned_chars": round(sum(v["returned_chars"] for v in vals) / n, 1),
        "mean_latency_s": round(sum(r["arms"][arm]["seconds"] for r in rows) / n, 2),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="hmrs-ghr-eval-20261216")
    ap.add_argument("--out", default=str(HERE / "results-hier.json"))
    ap.add_argument("--top-k", type=int, default=12)
    ap.add_argument("--decoys-per-doc", type=int, default=0)
    args = ap.parse_args()

    before = mcp("kb_list", {"lightweight": True})
    before_count = before.get("count")
    print(f"catalogue before: {before_count}", flush=True)
    fixture = json.loads((EXP / "retrieval" / "fixture.json").read_text(encoding="utf-8"))
    built = None
    try:
        built = build_fixture(args.tag, decoys_per_doc=args.decoys_per_doc)
        print(f"fixture built root={built['root_id']} docs={len(built['doc_paths'])} "
              f"decoys={len(built.get('decoy_paths') or [])} "
              f"reindex={built['reindex']} probe={built['probe_count']}", flush=True)
        if built["probe_count"] <= 0:
            raise RuntimeError("fixture probe returned no vector hits")
        root_id = built["root_id"]
        doc_paths = built["doc_paths"]
        questions = [q for q in fixture["questions"]
                     if q.get("expected_status") == "answered" and not q.get("requested_collections")]
        rows = []
        for qi, q in enumerate(questions, 1):
            entry = {"id": q["id"], "query": q["query"],
                     "question_class": q.get("question_class"), "arms": {}}
            for arm in ("vector", "two_stage", "ghr"):
                t0 = time.perf_counter()
                if arm == "vector":
                    data = mcp("kb_search_vector", {
                        "query": q["query"], "kb_id": root_id, "top_k": args.top_k,
                        "score_threshold": 0.3, "slim": False}, timeout=120)
                    results = data.get("results") or []
                elif arm == "two_stage":
                    data = mcp("kb_search_two_stage", {
                        "query": q["query"], "kb_id": root_id, "stage1_top_k": 20,
                        "stage2_top_k": args.top_k, "score_threshold": 0.3,
                        "slim": False, "response_budget_ms": 30000}, timeout=120)
                    results = ((data.get("stage2") or {}).get("results") or [])
                else:
                    data = mcp("kb_hier_search", {
                        "query": q["query"], "kb_scope": root_id, "top_k": args.top_k,
                        "candidate_cap": args.top_k, "score_threshold": 0.3,
                        "stage1_top_k": 20, "stage2_top_k": 5}, timeout=120)
                    results = data.get("results") or []
                seconds = round(time.perf_counter() - t0, 2)
                metrics = score_results(q, results, doc_paths)
                arm_row = {"seconds": seconds, "metrics": metrics,
                           "count": len(results),
                           "error": data.get("error") if data.get("success") is False else None}
                if arm == "ghr":
                    route = data.get("route") or {}
                    ret = data.get("retrieval") or {}
                    exp_paths = {norm_path(doc_paths.get(g["doc"], ""))
                                 for g in (q.get("expected") or [])}
                    sel = {norm_path(p) for p in (route.get("selected_docs") or [])}
                    cand = {norm_path(x.get("doc_path") or "")
                            for x in (route.get("candidate_docs") or []) if isinstance(x, dict)}
                    arm_row["ghr"] = {
                        "route_confidence": route.get("confidence"),
                        "route_gold_selected": bool(exp_paths & sel),
                        "route_gold_candidate": bool(exp_paths & cand),
                        "scope_fallback": ret.get("scope_fallback"),
                        "lanes": ret.get("lanes"),
                        "degraded": ret.get("degraded"),
                        "errors": ret.get("errors"),
                    }
                entry["arms"][arm] = arm_row
            rows.append(entry)
            g = entry["arms"]["ghr"]["metrics"]
            v = entry["arms"]["vector"]["metrics"]
            t = entry["arms"]["two_stage"]["metrics"]
            print(f"{q['id']} vec={v['quotes_covered']}/{v['n_expected']} "
                  f"ts={t['quotes_covered']}/{t['n_expected']} "
                  f"ghr={g['quotes_covered']}/{g['n_expected']} "
                  f"route={entry['arms']['ghr']['ghr']['route_gold_selected']}", flush=True)
        summary = {arm: aggregate(rows, arm) for arm in ("vector", "two_stage", "ghr")}
        ghr_route = {
            "route_gold_selected": sum(1 for r in rows
                                       if r["arms"]["ghr"]["ghr"]["route_gold_selected"]),
            "route_gold_candidate": sum(1 for r in rows
                                        if r["arms"]["ghr"]["ghr"]["route_gold_candidate"]),
            "questions": len(rows),
        }
        out = {"tag": args.tag, "root_id": root_id, "catalogue_before": before_count,
               "questions": len(questions), "top_k": args.top_k,
               "decoys_per_doc": args.decoys_per_doc,
               "build": {k: built[k] for k in ("root_name", "reindex", "probe_count")},
               "summary": summary, "ghr_route": ghr_route, "rows": rows}
        Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        print("SUMMARY", json.dumps(summary, ensure_ascii=False, indent=1))
        print("GHR ROUTE", ghr_route)
    finally:
        if built:
            cleanup(built["kb_ids"])
            after = mcp("kb_list", {"lightweight": True})
            print(f"cleanup done; catalogue after: {after.get('count')}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
