"""Shared helpers for the final-pipeline stage scripts (standard library only).

Every stage imports this module first. It locates the repository, pins the
frozen fixture and the recorded protocol files, and loads the recorded modules
in place so that no copy of the protocol exists inside this directory.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
REPO = next(p for p in HERE.parents if (p / "scripts/mcp_call.py").is_file())
CANON = REPO / "paper-kbs/finalpaper/HMRS-KBS-SUBMISSION-20261211/experiments"
FIXTURE = CANON / "retrieval/fixture.json"
FIXTURE_SHA = "63e02fdbc8bf8455c41589dce513b1fcb8ba7138868f22984db29e31646804fc"
PROTOCOL = (
    "retrieval/ingest.py",
    "retrieval/run.py",
    "retrieval/run_fallback.py",
    "retrieval/evaluate.py",
    "retrieval/tabulate.py",
    "retrieval/tabulate_fallback.py",
    "management/run_lifecycle.py",
)
MODEL = "ustc/qwen-flash"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require(value, detail: str) -> None:
    if not value:
        raise RuntimeError(detail)


def load_json(path: Path):
    return json.loads(Path(path).read_bytes())


def write_json(path: Path, payload) -> None:
    """Replace ``path`` atomically so an interrupted stage leaves no half file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temp, path)


def run_dir(run: str) -> Path:
    return HERE / "runs" / run


def manifest(run: str) -> dict:
    return load_json(run_dir(run) / "run.json")


def script_hashes() -> dict:
    """SHA-256 of the scripts a run executes. The offline self-test and the
    install helper are not part of a run and are left out, so adding them
    cannot make two stages of the same run look different."""
    return {name: sha((HERE / name).read_bytes()) for name in RUN_SCRIPTS}


RUN_SCRIPTS = ("pipeline.py", "stage_common.py", "stage_filing.py", "stage_lifecycle.py",
               "bm25_lane.py", "stage_retrieval.py", "stage_ext_arms.py", "stage_verifier_order.py",
               "stage_upper_bound.py", "stage_dimension.py", "stage_laya_ab.py",
               "summarize.py", "render_report.py")


def check_frozen(run: str) -> None:
    """Refuse to continue if the fixture or a recorded protocol file changed."""
    record = manifest(run)
    require(sha(FIXTURE.read_bytes()) == record["fixture_sha256"] == FIXTURE_SHA,
            "fixture.json differs from the frozen fixture")
    for rel, digest in record["protocol_sha256"].items():
        require(sha((CANON / rel).read_bytes()) == digest, f"recorded protocol file changed: {rel}")


def ledger(run: str, stage: str, event: str, **data) -> None:
    path = run_dir(run) / "ledger.jsonl"
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({"utc": now(), "stage": stage, "event": event, **data},
                                ensure_ascii=False) + "\n")


def done(run: str, stage: str, **match) -> bool:
    path = run_dir(run) / "ledger.jsonl"
    if not path.is_file():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row.get("stage") == stage and row.get("event") == "done" and all(
                row.get(k) == v for k, v in match.items()):
            return True
    return False


def load_canonical(name: str, rel: str):
    """Import a recorded protocol file under ``name`` without copying it."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, CANON / rel)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def mcnemar_exact(left: list[bool], right: list[bool]) -> dict:
    """Exact two-sided McNemar test on paired binary outcomes."""
    require(len(left) == len(right), "paired outcomes differ in length")
    left_only = sum(a and not b for a, b in zip(left, right))
    right_only = sum(b and not a for a, b in zip(left, right))
    discordant = left_only + right_only
    p_value = None
    if discordant:
        tail = sum(_choose(discordant, k) for k in range(min(left_only, right_only) + 1))
        p_value = min(1.0, (2 * tail) / (2 ** discordant))
    return {"paired": len(left), "left_only": left_only, "right_only": right_only,
            "both": sum(a and b for a, b in zip(left, right)),
            "neither": sum(not a and not b for a, b in zip(left, right)),
            "p_exact_two_sided": p_value}


def _choose(n: int, k: int) -> int:
    result = 1
    for i in range(min(k, n - k)):
        result = result * (n - i) // (i + 1)
    return result


def wilson(successes: int, trials: int, z: float = 1.96) -> list[float] | None:
    """Wilson score interval for a single proportion (95% at the default z)."""
    if not trials:
        return None
    p = successes / trials
    denom = 1 + z * z / trials
    centre = (p + z * z / (2 * trials)) / denom
    half = z * ((p * (1 - p) / trials + z * z / (4 * trials * trials)) ** 0.5) / denom
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]
