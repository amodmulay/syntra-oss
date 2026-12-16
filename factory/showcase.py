"""Stage 10: one command walks the whole factory, from a task to an observed release.

  python -m factory.showcase

It runs against a temporary data folder, so your real data is not touched. It uses the
same HTTP routes a person would use, and it checks the status at every step. It exits
with status 1 if any step does not give the expected result.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from factory import checkpoints, deploy
from factory.api import app
from factory.events import log

PROJECT = "demo-alpha"
BODY = (
    "When a user greets someone, the message must include their name and end with an "
    "exclamation mark, so the greeting reads naturally on screen."
)
POLITE = 'def polite(name):\n    return f"Good day, {name}."\n'
POLITE_TEST = (
    "from polite import polite\n\n\n"
    "def test_polite():\n"
    '    assert polite("Ada") == "Good day, Ada."\n'
)


class ShowcaseFailed(Exception):
    pass


def _step(number: int, title: str, response, expected_status: int | None = None, expected: str | None = None) -> dict:
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if response.status_code >= 400:
        raise ShowcaseFailed(f"step {number} ({title}): HTTP {response.status_code} {body}")
    status = body.get("status") if isinstance(body, dict) else None
    if expected is not None and status != expected:
        raise ShowcaseFailed(f"step {number} ({title}): expected status '{expected}', got '{status}'")
    print(f"{number:>2}. {title:<42} {status or ''}")
    return body


def run(client: TestClient) -> dict:
    base = f"/projects/{PROJECT}"

    task = _step(1, "Intake: create the task", client.post(f"{base}/tasks", json={
        "source": "rest", "title": "Add polite greeting", "body": BODY}), 201)
    if task.get("risk_tier") != "low":
        raise ShowcaseFailed(f"step 1: expected risk 'low', got '{task.get('risk_tier')}'")
    print(f"    risk tier {task['risk_tier']}, needs a human: {task['needs_human']}")
    tid = task["id"]
    tbase = f"{base}/tasks/{tid}"

    _step(2, "Plan: requirements and design", client.post(f"{tbase}/plan"), 201, "ready")
    _step(3, "Code: two files, tests in the sandbox", client.post(f"{tbase}/code", json={"changes": [
        {"path": "polite.py", "content": POLITE},
        {"path": "test_polite.py", "content": POLITE_TEST},
    ]}), 201, "committed")
    pr = _step(4, "Review: open a pull request", client.post(f"{tbase}/pr"), 201, "approved")
    _step(5, "Merge: into main, pushed to the local remote",
          client.post(f"{base}/prs/{pr['number']}/merge"), None, "merged")
    _step(6, "Deploy: staging, smoke test passed", client.post(f"{base}/deployments"), 201, "deployed")

    _step(7, "Observe: probe the live release",
          client.post(f"{base}/environments/staging/probe"), None, "ok")

    live = client.get(f"{base}/environments/staging").json()["state"]["current"]
    (deploy.release_dir(PROJECT, live) / "polite.py").write_text("X = 1\n", encoding="utf-8")
    probe = _step(8, "Observe: change the live release, probe again",
                  client.post(f"{base}/environments/staging/probe"), None, "failed")
    print(f"    the failed probe became task {probe['task']['id']} (source {probe['task']['source']})")

    fb = _step(9, "Feedback: a person's report", client.post(f"{base}/feedback", json={
        "text": "The greeting should also use the person's first name only."}), 201)
    print(f"    feedback became task {fb['task']['id']} (source {fb['task']['source']})")

    return {
        "tasks": len(client.get(f"{base}/tasks").json()),
        "prs": len(client.get(f"{base}/prs").json()),
        "deployments": len(client.get(f"{base}/deployments").json()),
        "observations": len(client.get(f"{base}/observations").json()),
        "events": len([e for e in log.since(0) if e.get("project_id") == PROJECT]),
    }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="factory-showcase-") as tmp:
        os.environ["FACTORY_DATA_DIR"] = tmp
        print(f"AI Factory showcase on {PROJECT} (data in a temporary folder)\n")
        try:
            totals = run(TestClient(app))
        except ShowcaseFailed as exc:
            print(f"\nFAILED: {exc}")
            checkpoints.close_all()
            return 1
        checkpoints.close_all()
        print(f"\ntasks {totals['tasks']}, pull requests {totals['prs']}, deployments {totals['deployments']}, "
              f"observations {totals['observations']}, events {totals['events']}")
        print("showcase ok")
        return 0


if __name__ == "__main__":
    sys.exit(main())
