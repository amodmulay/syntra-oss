"""Stage 9: evals for the decisions that must not drift.

Two suites, both deterministic, so a score is exact and comparable across versions:

  intake  each case is an intake message with the risk tier, the human-gate answer and
          whether injection was flagged, as the risk policy says it must be
  paths   each case is a file path, and whether the stage 4 path rules allow it

Run `python -m factory.evals` to score everything, print a summary, and write
evals/results/<version>.json. The file is committed, so the history of scores is in git.
A case that fails is reported with what was expected and what was returned.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import yaml

from factory import __version__, workspace
from factory.config import REPO_ROOT, load_projects
from factory.intake import intake_task
from factory.workspace import WorkspaceError

EVALS = REPO_ROOT / "evals"
RESULTS = EVALS / "results"
GATE = 1.0  # deterministic suites: every case must pass


def _load(name: str) -> list[dict]:
    return yaml.safe_load((EVALS / f"{name}.yaml").read_text(encoding="utf-8")) or []


def _run_intake(case: dict, data_dir: Path) -> dict | None:
    os.environ["FACTORY_DATA_DIR"] = str(data_dir)
    project = load_projects()[case["project"]]
    task = intake_task(project, "rest", case["title"], case["body"])
    return {
        "risk_tier": task["risk_tier"],
        "needs_human": task["needs_human"],
        "injection": any(str(f).startswith("injection:") for f in task["flags"]),
    }


def _run_path(case: dict) -> dict:
    try:
        workspace.check_relative(case["path"])
        return {"allowed": True}
    except WorkspaceError:
        return {"allowed": False}


def run() -> dict:
    """Score every suite. Returns totals, and the failures with expected and actual values."""
    previous_dir = os.environ.get("FACTORY_DATA_DIR")
    suites: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="factory-evals-") as tmp:
        data_dir = Path(tmp)
        intake = _load("intake")
        failures = []
        for case in intake:
            got = _run_intake(case, data_dir)
            want = case["expect"]
            diffs = {k: {"expected": v, "got": got.get(k)} for k, v in want.items() if got.get(k) != v}
            if diffs:
                failures.append({"id": case["id"], "diffs": diffs})
        suites["intake"] = {"total": len(intake), "passed": len(intake) - len(failures), "failures": failures}

        paths = _load("paths")
        failures = []
        for case in paths:
            got = _run_path(case)
            if got["allowed"] != case["allowed"]:
                failures.append({"path": case["path"], "expected": case["allowed"], "got": got["allowed"]})
        suites["paths"] = {"total": len(paths), "passed": len(paths) - len(failures), "failures": failures}

    if previous_dir is None:
        os.environ.pop("FACTORY_DATA_DIR", None)
    else:
        os.environ["FACTORY_DATA_DIR"] = previous_dir

    total = sum(s["total"] for s in suites.values())
    passed = sum(s["passed"] for s in suites.values())
    return {
        "version": __version__,
        "score": round(passed / total, 4) if total else 0.0,
        "passed": passed,
        "total": total,
        "gate": GATE,
        "gate_ok": total > 0 and passed / total >= GATE,
        "suites": suites,
    }


def main() -> int:
    result = run()
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{result['version']}.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    for name, suite in result["suites"].items():
        print(f"{name}: {suite['passed']}/{suite['total']}")
        for failure in suite["failures"]:
            print(f"  FAIL {failure}")
    print(f"score {result['score']} ({result['passed']}/{result['total']}), gate {result['gate']}: "
          f"{'ok' if result['gate_ok'] else 'NOT MET'}")
    return 0 if result["gate_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
