"""Stage 5 tests: review, pull requests and merge, against a local bare remote."""

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory import review, workspace
from factory.api import app

client = TestClient(app)
LONG_BODY = (
    "When a user exports the list, the CSV file must include every column and "
    "open in a spreadsheet without errors."
)
POLITE = 'def polite(name):\n    return f"Good day, {name}."\n'
POLITE_TEST = (
    "from polite import polite\n\n\n"
    "def test_polite():\n"
    '    assert polite("Ada") == "Good day, Ada."\n'
)


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))


def _committed_task(title="Add polite greeting", body=LONG_BODY) -> str:
    created = client.post("/projects/demo-alpha/tasks", json={"title": title, "body": body}).json()
    task_id = created["id"]
    base = f"/projects/demo-alpha/tasks/{task_id}"
    plan = client.post(f"{base}/plan").json()
    assert plan["status"] in ("ready", "needs_approval"), plan
    if plan["status"] == "needs_approval":
        client.post(f"{base}/plan/decision", json={"decision": "approve"})
    code = client.post(
        f"{base}/code",
        json={"changes": [
            {"path": "polite.py", "content": POLITE},
            {"path": "test_polite.py", "content": POLITE_TEST},
        ]},
    ).json()
    assert code["status"] == "committed", code
    return task_id


def _open(task_id):
    return client.post(f"/projects/demo-alpha/tasks/{task_id}/pr")


def _git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def test_open_pr_pushes_to_the_local_remote_and_passes_review(tmp_path):
    task_id = _committed_task()
    response = _open(task_id)
    assert response.status_code == 201, response.text
    pr = response.json()
    assert pr["status"] == "approved"
    assert pr["review"]["passed"] is True
    assert [c["name"] for c in pr["review"]["checks"]] == ["size", "paths", "tests"]

    bare = review.remote_path("demo-alpha")
    assert bare.is_relative_to(tmp_path)
    assert _git(["rev-parse", "--verify", f"factory/{task_id}"], cwd=bare) == pr["head_sha"]


def test_the_remote_is_the_only_remote_and_it_is_local(tmp_path):
    _committed_task()
    review.ensure_remote("demo-alpha")
    url = _git(["remote", "get-url", "origin"], cwd=workspace.repo_path("demo-alpha"))
    assert Path(url).is_relative_to(tmp_path)
    assert "://" not in url and "@" not in url


def test_merge_lands_on_main_and_main_is_pushed():
    task_id = _committed_task()
    number = _open(task_id).json()["number"]
    merged = client.post(f"/projects/demo-alpha/prs/{number}/merge").json()
    assert merged["status"] == "merged"
    assert merged["merged_sha"]

    repo = workspace.repo_path("demo-alpha")
    bare = review.remote_path("demo-alpha")
    assert (repo / "polite.py").exists()
    assert _git(["rev-parse", "main"], cwd=bare) == _git(["rev-parse", "main"], cwd=repo)


def test_high_risk_waits_for_a_human_then_merges():
    task_id = _committed_task(title="Change login flow")
    pr = _open(task_id).json()
    assert pr["status"] == "awaiting_approval"

    refused = client.post(f"/projects/demo-alpha/prs/{pr['number']}/merge")
    assert refused.status_code == 409

    approved = client.post(f"/projects/demo-alpha/prs/{pr['number']}/decision", json={"decision": "approve"}).json()
    assert approved["status"] == "approved"
    assert client.post(f"/projects/demo-alpha/prs/{pr['number']}/merge").json()["status"] == "merged"


def test_a_rejected_pr_cannot_merge():
    task_id = _committed_task(title="Change login flow")
    number = _open(task_id).json()["number"]
    rejected = client.post(f"/projects/demo-alpha/prs/{number}/decision", json={"decision": "reject"}).json()
    assert rejected["status"] == "rejected"
    assert client.post(f"/projects/demo-alpha/prs/{number}/merge").status_code == 409


def test_a_branch_that_moved_after_review_cannot_merge():
    task_id = _committed_task()
    number = _open(task_id).json()["number"]
    worktree = workspace.worktree_path("demo-alpha", task_id)
    (worktree / "extra.py").write_text("X = 1\n", encoding="utf-8")
    workspace.commit_all(worktree, "sneaky change after review")

    response = client.post(f"/projects/demo-alpha/prs/{number}/merge")
    assert response.status_code == 409
    assert "changed after review" in response.json()["detail"]


def test_a_failing_test_at_review_time_blocks_the_pr():
    task_id = _committed_task()
    worktree = workspace.worktree_path("demo-alpha", task_id)
    (worktree / "polite.py").write_text('def polite(name):\n    return "rude"\n', encoding="utf-8")
    workspace.commit_all(worktree, "break the greeting")

    pr = _open(task_id).json()
    assert pr["status"] == "changes_requested"
    tests = next(c for c in pr["review"]["checks"] if c["name"] == "tests")
    assert tests["ok"] is False


def test_size_limit_blocks_large_changes(monkeypatch):
    monkeypatch.setattr(review, "MAX_FILES", 1)
    task_id = _committed_task()
    pr = _open(task_id).json()
    assert pr["status"] == "changes_requested"
    size = next(c for c in pr["review"]["checks"] if c["name"] == "size")
    assert size["ok"] is False


def test_a_remote_pointing_elsewhere_is_refused():
    task_id = _committed_task()
    review.ensure_remote("demo-alpha")
    repo = workspace.repo_path("demo-alpha")
    _git(["remote", "set-url", "origin", "https://example.com/owner/repo.git"], cwd=repo)
    response = _open(task_id)
    assert response.status_code == 500
    assert "refusing" in response.json()["detail"]


def test_open_pr_needs_committed_code_first():
    created = client.post(
        "/projects/demo-alpha/tasks", json={"title": "Add CSV export", "body": "Users want it."}
    ).json()
    assert _open(created["id"]).status_code == 409
