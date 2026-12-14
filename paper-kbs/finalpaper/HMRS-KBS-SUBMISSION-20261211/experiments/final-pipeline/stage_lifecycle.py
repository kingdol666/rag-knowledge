#!/usr/bin/env python3
"""S2 — lifecycle (RQ2): the recorded run_lifecycle.py, three independent trials.

The recorded module is loaded in place; only its output directory and fixture
prefix change. It creates its own disposable collections under the run prefix
and refuses any write outside them, so nothing else in the library is touched.

Run with the kb-mcp Python environment:  stage_lifecycle.py --run <name>
"""
from __future__ import annotations

import argparse
import csv
import sys

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--trials", type=int, choices=range(1, 9), default=3)
    args = parser.parse_args()
    c.check_frozen(args.run)
    if c.done(args.run, "lifecycle"):
        print("lifecycle: already done")
        return 0
    record = c.manifest(args.run)
    life = c.load_canonical("lifecycle_canon", "management/run_lifecycle.py")
    out = c.run_dir(args.run) / "lifecycle"
    out.mkdir(parents=True, exist_ok=True)
    life.HERE = out
    life.PREFIX = record["prefix"] + "-life"
    sys.argv = ["run_lifecycle.py", "--confirm-live", "--trials", str(args.trials)]
    c.ledger(args.run, "lifecycle", "start", trials=args.trials, scripts=c.script_hashes())
    try:
        code = life.main()
    except Exception as exc:
        c.ledger(args.run, "lifecycle", "fail", error=f"{type(exc).__name__}: {exc}"[:300])
        raise
    runs = sorted(path for path in out.glob("run-*") if (path / "summary.csv").is_file())
    c.require(runs, "lifecycle produced no summary")
    with (runs[-1] / "summary.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    c.ledger(args.run, "lifecycle", "done" if code == 0 else "fail", trials=args.trials,
             run_dir=runs[-1].name, checks=len(rows),
             failed=sum(int(row["failed"]) for row in rows),
             not_observed=sum(int(row["not_observed"]) for row in rows))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
