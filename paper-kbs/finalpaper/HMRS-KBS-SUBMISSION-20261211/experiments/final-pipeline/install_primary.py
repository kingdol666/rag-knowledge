#!/usr/bin/env python3
"""Install one replicate of a finished run as the recorded-shape experiment directory.

The recorded analyses (`tabulate.py`, `tabulate_fallback.py`) and the figure
renderer read a directory that holds the frozen fixture, the filing ledger and
the artefacts of the seven recorded arms plus scope verification. A replicate
of this pipeline holds all of that and more. This script copies the replicate
into a target directory without touching the run, splits the trial file so that
`trials.json` again holds exactly the seven recorded arms (the arms added by
this pipeline go to `trials-extended.json`), runs the two recorded tabulations
in place, and writes `PROVENANCE.json` with the SHA-256 of every file.

    python -X utf8 -B install_primary.py --run <name> --rep 1 --target <dir>
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.dont_write_bytecode = True
import stage_common as c  # noqa: E402

RECORDED_ARMS = ("hierarchical", "faceted", "global", "no_shelf", "gate_rank", "ungated_short",
                 "gate_short")
COPIED = ("fixture.json", "ingestion.json", "metadata_snapshot.json", "routes.json",
          "routes-parent_top1.json", "searches.json", "candidates.json", "candidates-parent_top1.json",
          "candidates-bm25_flat.json", "candidates-rrf_flat.json", "source_reads.json",
          "gate_traces.json", "model_calls.json", "model_calls_fallback.json", "fallback-trace.json",
          "trials-fallback.json", "trials-fallback_global.json", "fallback_global-trace.json",
          "trials-full_context.json", "verifier-order.json")
REQUIRED = ("fixture.json", "ingestion.json", "routes.json", "searches.json", "candidates.json",
            "source_reads.json", "gate_traces.json", "model_calls.json", "model_calls_fallback.json",
            "fallback-trace.json", "trials-fallback.json", "trials-fallback_global.json",
            "fallback_global-trace.json", "trials-full_context.json", "verifier-order.json")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--rep", type=int, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--runs-root", default=None,
                        help="other directory that holds runs/<name>; used by the offline self-test")
    args = parser.parse_args()
    if args.runs_root:
        root = Path(args.runs_root).resolve()
        c.run_dir = lambda run: root / "runs" / run
    c.check_frozen(args.run)
    record = c.manifest(args.run)
    source = c.run_dir(args.run) / "retrieval" / f"rep{args.rep}"
    target = Path(args.target).resolve()
    c.require(1 <= args.rep <= int(record["replicates"]), "replicate outside the registered range")
    c.require(all((source / name).is_file() for name in REQUIRED),
              "the replicate is not complete (retrieval, ext-arms, verifier-order and upper-bound)")
    # The frozen protocol files (six .py modules and fixture.json) already live in the
    # recorded directory and are hash-checked by check_frozen; the installer fills the
    # directory with the replicate's data around them.
    frozen = {"evaluate.py", "ingest.py", "run.py", "run_fallback.py", "tabulate.py",
              "tabulate_fallback.py", "fixture.json"}
    unexpected = [p.name for p in target.iterdir()] if target.exists() else []
    c.require(all(name in frozen for name in unexpected),
              "the target directory holds files other than the frozen protocol files; "
              "archive its content first or choose another directory")
    target.mkdir(parents=True, exist_ok=True)

    digests = {}
    for name in COPIED:
        path = source / name
        if path.is_file():
            shutil.copy(path, target / name)
            digests[name] = c.sha((target / name).read_bytes())
            c.require(digests[name] == c.sha(path.read_bytes()), f"{name}: copy differs from the run")
    lexical = c.run_dir(args.run) / "bm25" / "bm25_candidates.json"
    shutil.copy(lexical, target / "bm25_candidates.json")
    digests["bm25_candidates.json"] = c.sha((target / "bm25_candidates.json").read_bytes())
    c.require(json.loads((target / "bm25_candidates.json").read_bytes())["fixture_sha256"]
              == c.sha((target / "fixture.json").read_bytes()), "BM25 candidates used another fixture")

    trials = json.loads((source / "trials.json").read_bytes())
    recorded = [row for row in trials["trials"] if row["arm"] in RECORDED_ARMS]
    extended = [row for row in trials["trials"] if row["arm"] not in RECORDED_ARMS]
    c.require(len(recorded) == len(RECORDED_ARMS) * 30, "the seven recorded arms are not complete")
    for name, rows in (("trials.json", recorded), ("trials-extended.json", extended)):
        c.write_json(target / name, {"model": trials["model"], "fixture_sha256": trials["fixture_sha256"],
                                     "trials": rows})
        digests[name] = c.sha((target / name).read_bytes())

    # The recorded modules import each other by name; register them in order.
    c.load_canonical("evaluate", "retrieval/evaluate.py")
    tabulate = c.load_canonical("tabulate", "retrieval/tabulate.py")
    fallback = c.load_canonical("tabulate_fallback", "retrieval/tabulate_fallback.py")
    c.require(tabulate.main([str(target / "trials.json"), "--fixture", str(target / "fixture.json"),
                             "--gate-traces", str(target / "gate_traces.json"),
                             "--output", str(target / "summary.json"),
                             "--csv", str(target / "summary.csv")]) == 0, "recorded tabulation failed")
    c.require(fallback.main(["--recorded", str(target / "trials.json"),
                             "--fallback", str(target / "trials-fallback.json"),
                             "--fixture", str(target / "fixture.json"),
                             "--gate-traces", str(target / "gate_traces.json"),
                             "--routes", str(target / "routes.json"),
                             "--trace", str(target / "fallback-trace.json"),
                             "--output", str(target / "summary-fallback.json"),
                             "--csv", str(target / "summary-fallback.csv")]) == 0,
              "recorded verification tabulation failed")
    for name in ("summary.json", "summary.csv", "summary-fallback.json", "summary-fallback.csv"):
        digests[name] = c.sha((target / name).read_bytes())

    provenance = {
        "run": args.run, "replicate": args.rep, "installed_utc": c.now(),
        "source": str(source.relative_to(c.REPO)).replace("\\", "/") if source.is_relative_to(c.REPO)
        else str(source),
        "git_head": record.get("git_head"), "git_branch": record.get("git_branch"),
        "git_diff_sha256_at_init": record.get("git_diff_sha256"),
        "fixture_sha256": record["fixture_sha256"], "protocol_sha256": record["protocol_sha256"],
        "model": record.get("model", c.MODEL),
        "rule": ("Replicate 1 is the primary run quoted in the manuscript. Replicate 2 is an "
                 "independent repeat and is reported next to it, including where it disagrees."),
        "trials_json": "the seven recorded arms only; parent_top1, bm25_flat and rrf_flat are in "
                       "trials-extended.json, fallback_global and full_context in their own files",
        "files_sha256": dict(sorted(digests.items())),
    }
    c.write_json(target / "PROVENANCE.json", provenance)
    print(f"installed {source} -> {target} ({len(digests)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
