#!/usr/bin/env python3
"""S3 — matched retrieval (RQ3): the recorded run.py and run_fallback.py, per replicate.

Each replicate gets its own directory holding byte-identical copies of the
frozen fixture and of the filing ledger, and makes its own routing, selection
and answer calls. Nothing is shared between replicates except the live library
and the recorded protocol code, which is loaded in place.

Run with the kb-mcp Python environment:  stage_retrieval.py --run <name> --rep N
"""
from __future__ import annotations

import argparse
import asyncio
import sys

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

ARMS = ("hierarchical", "faceted", "global", "no_shelf", "gate_rank", "ungated_short", "gate_short")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--rep", type=int, required=True)
    args = parser.parse_args()
    c.check_frozen(args.run)
    if c.done(args.run, "retrieval", rep=args.rep):
        print(f"retrieval rep{args.rep}: already done")
        return 0
    record = c.manifest(args.run)
    c.require(1 <= args.rep <= int(record["replicates"]), "replicate outside the registered range")
    filing = c.run_dir(args.run) / "filing" / "ingestion.json"
    c.require(c.load_json(filing).get("status") == "ready",
              "filing has not verified every body and vector receipt")
    base = c.load_canonical("run", "retrieval/run.py")
    fb = c.load_canonical("run_fallback", "retrieval/run_fallback.py")
    recorded_dir = fb.HERE
    fb.check_instructions()  # reads the recorded run.py next to its own file
    rep_dir = c.run_dir(args.run) / "retrieval" / f"rep{args.rep}"
    rep_dir.mkdir(parents=True, exist_ok=True)
    for source, name in ((c.FIXTURE, "fixture.json"), (filing, "ingestion.json")):
        if not (rep_dir / name).exists():
            (rep_dir / name).write_bytes(source.read_bytes())
    base.HERE = rep_dir
    fb.HERE = rep_dir

    # run_fallback.main() repeats its instruction check against the run.py
    # "next to its own file", which is the recorded directory, not the
    # replicate directory. Keep that check pointed where the file is.
    original_check = fb.check_instructions

    def check_against_recorded() -> None:
        fb.HERE, keep = recorded_dir, fb.HERE
        try:
            original_check()
        finally:
            fb.HERE = keep

    fb.check_instructions = check_against_recorded
    c.ledger(args.run, "retrieval", "start", rep=args.rep, scripts=c.script_hashes())
    try:
        sys.argv = ["run.py", *(("--resume",) if (rep_dir / "trials.json").exists() else [])]
        asyncio.run(base.main())
        trials = c.load_json(rep_dir / "trials.json")["trials"]
        c.require(all(sum(row["arm"] == arm for row in trials) == 30 for arm in ARMS),
                  "the recorded run did not complete all seven arms")
        asyncio.run(fb.main())
        expanded = c.load_json(rep_dir / "trials-fallback.json")["trials"]
        c.require(len(expanded) == 30, "scope verification did not cover the fixture")
    except Exception as exc:
        c.ledger(args.run, "retrieval", "fail", rep=args.rep, error=f"{type(exc).__name__}: {exc}"[:300])
        raise
    calls = c.load_json(rep_dir / "model_calls.json") + c.load_json(rep_dir / "model_calls_fallback.json")
    c.ledger(args.run, "retrieval", "done", rep=args.rep, model_calls=len(calls),
             error_rows=sum(row["status"] == "error" for row in trials + expanded))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
