"""A task cancelled while its pull request is being reviewed or merged keeps that pull request rejected.

The cancel happens INSIDE the review or merge (the sandbox test run, or a git call), which is the window the
route-level check cannot see. Everything is local: the sandbox is faked and the remote is a local bare repository.
"""

import shutil

import pytest
from fastapi.testclient import TestClient

from factory import coder, config, housekeeping, pipeline, review, sandbox, store, workspace
from factory.api import app

client = TestClient(app)
PID = "demo-alpha"
BODY = ("When a user greets someone, the greeting must include their name and end with an "
        "exclamation mark, so it reads naturally on screen.")
CHANGES = [
    {"path": "polite.py", "content": 'def polite(name):\n    return f"Good day, {name}."\n'},
    {"path": "test_polite.py", "content": 'from polite import polite\n\n\ndef test_polite():\n    assert polite("Ada") == "Good day, Ada."\n'},
]


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path / "data"))
    projects = tmp_path / "projects"
    shutil.copytree(config.REPO_ROOT / "projects", projects)
    monkeypatch.setenv("FACTORY_PROJECTS_DIR", str(projects))
    monkeypatch.setattr(sandbox, "run_tests", lambda path, *a, **k: (True, "ok"))
    monkeypatch.setattr(coder, "propose_changes", lambda *a, **k: (CHANGES, {"agent": "coder"}))


def _approved_pr(monkeypatch):
    """A task whose pull request is approved (low risk, no person needed). The merge step is stopped."""
    task = client.post(f"/projects/{PID}/tasks", json={"title": "Add polite greeting", "body": BODY}).json()
    real_merge = pipeline.HANDLERS["merge"]

    def stop(*args):
        raise pipeline._Stop()

    monkeypatch.setitem(pipeline.HANDLERS, "merge", stop)
    pipeline.advance(PID, task["id"])
    monkeypatch.setitem(pipeline.HANDLERS, "merge", real_merge)  # the test below runs the real merge
    pr = review.list_prs(PID)[0]
    assert pr["status"] == "approved", pr
    return task, pr


def test_a_task_cancelled_inside_the_review_keeps_its_pull_request_rejected(monkeypatch):
    task, pr = _approved_pr(monkeypatch)

    def cancel_during_the_test_run(path, *args, **kwargs):
        housekeeping.close_task(config.load_projects()[PID], task["id"], "cancelled mid review", "tester")
        return True, "ok"

    monkeypatch.setattr(sandbox, "run_tests", cancel_during_the_test_run)
    out = client.post(f"/projects/{PID}/prs/{pr['number']}/review")
    assert out.status_code == 409, out.text
    assert store.get_pr(PID, pr["number"])["status"] == "rejected"
    queue = [p for p in review.list_prs(PID) if p["status"] in ("awaiting_approval", "approved")]
    assert queue == []  # not in the approval queue


def test_a_task_cancelled_just_before_the_merge_is_refused_and_nothing_is_merged(monkeypatch):
    task, pr = _approved_pr(monkeypatch)
    repo = workspace.repo_path(PID)
    main_before = workspace._git(["rev-parse", "main"], cwd=repo)
    real_git = workspace._git
    done = {"closed": False}

    def git_with_a_cancel(args, *rest, **kwargs):
        # merge() checks the working tree with `git status --porcelain` just before it merges: cancel right there.
        if list(args[:2]) == ["status", "--porcelain"] and not done["closed"]:
            done["closed"] = True
            housekeeping.close_task(config.load_projects()[PID], task["id"], "cancelled before the merge", "tester")
        return real_git(args, *rest, **kwargs)

    monkeypatch.setattr(workspace, "_git", git_with_a_cancel)
    out = client.post(f"/projects/{PID}/prs/{pr['number']}/merge")
    assert done["closed"] is True
    assert out.status_code == 409, out.text
    assert workspace._git(["rev-parse", "main"], cwd=repo) == main_before  # main did not move
    assert store.get_pr(PID, pr["number"])["status"] == "rejected"
