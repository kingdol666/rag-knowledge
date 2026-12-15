#!/usr/bin/env python3
"""S8 cleanup: remove ONLY the collections this run created.

Reads the catalogue through kb_list, selects the run's own KBs (name prefix of
the run manifest, plus every descendant of one of them), deletes them
children-first through the normal kb_delete tool, and records before/after
catalogue digests. Not part of a run's executed script set (not in
RUN_SCRIPTS).

    python -X utf8 -B cleanup_run.py --runs r4 r4dim [--apply]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

PY = sys.executable
MCP = c.REPO / "scripts" / "mcp_call.py"


def mcp(tool: str, arguments: dict, timeout: int = 300) -> dict:
    proc = subprocess.run([PY, "-X", "utf8", str(MCP), tool, json.dumps(arguments), "--raw"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout)
    out = proc.stdout or ""
    i, j = out.find("{"), out.rfind("}")
    c.require(i >= 0 and j > i, f"{tool}: no JSON in MCP output: {out[:200]!r}")
    return json.loads(out[i:j + 1])


def catalog() -> list[dict]:
    data = mcp("kb_list", {"lightweight": True}, timeout=180)
    return data.get("catalog") or []


def digest(rows: list[dict]) -> str:
    canon = sorted((str(r.get("kb_id")), str(r.get("name")), str(r.get("parent_id") or ""))
                   for r in rows)
    return c.sha(json.dumps(canon, ensure_ascii=False).encode())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", nargs="+", required=True)
    ap.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    ap.add_argument("--out", default="", help="report path (default runs/cleanup-20261215.json)")
    args = ap.parse_args()

    prefixes = [c.manifest(r)["prefix"] for r in args.runs]
    before = catalog()
    by_id = {x["kb_id"]: x for x in before}
    targets = {x["kb_id"] for x in before
               if any(str(x.get("name", "")).startswith(p) for p in prefixes)}
    # descendants: any KB whose parent chain reaches a target
    changed = True
    while changed:
        changed = False
        for x in before:
            if x["kb_id"] not in targets and x.get("parent_id") in targets:
                targets.add(x["kb_id"])
                changed = True

    report = {
        "utc": c.now(), "runs": args.runs, "prefixes": prefixes,
        "catalog_before": {"count": len(before), "sha256": digest(before)},
        "targets": [{"kb_id": x["kb_id"], "name": x.get("name"), "doc_count": x.get("doc_count"),
                     "parent_id": x.get("parent_id")} for x in before if x["kb_id"] in targets],
        "applied": bool(args.apply),
    }
    print(f"targets: {len(report['targets'])} of {len(before)} KBs")
    for t in report["targets"]:
        print(f"  {t['kb_id'][:8]} {t['name']} docs={t['doc_count']} parent={str(t['parent_id'])[:8]}")
    if not args.apply:
        return 0

    # children first: depth = number of ancestors still present
    depth = {}
    for x in before:
        d, cur = 0, x
        while cur and cur.get("parent_id") in by_id:
            d += 1
            cur = by_id[cur["parent_id"]]
        depth[x["kb_id"]] = d
    order = sorted(targets, key=lambda i: -depth.get(i, 0))
    removed = []
    for kid in order:
        res = mcp("kb_delete", {"kb_id": kid})
        ok = res.get("success") is not False
        removed.append({"kb_id": kid, "name": by_id[kid].get("name"), "success": ok,
                        "error": None if ok else str(res.get("error"))[:200]})
        print(f"delete {kid[:8]} {by_id[kid].get('name')} -> {ok}", flush=True)
        if not ok:
            break
        time.sleep(0.5)
    after = catalog()
    report["deleted"] = removed
    report["catalog_after"] = {"count": len(after), "sha256": digest(after)}
    report["all_deleted"] = all(r["success"] for r in removed) and len(removed) == len(targets)
    report["leftover"] = [{"kb_id": x["kb_id"], "name": x.get("name")} for x in after
                          if x["kb_id"] in targets]
    out = (Path(args.out) if args.out else c.HERE / "runs" / "cleanup-20261215.json")
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print("written", out)
    print("before", report["catalog_before"], "after", report["catalog_after"],
          "all_deleted", report["all_deleted"])
    return 0 if report["all_deleted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
