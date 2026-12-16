"""Stage 4 tests: changes go into a task worktree, tests gate the commit, and fixes are capped."""

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory import store, workspace
from factory.api import app

client = TestClient(app)
LONG_BODY = (
    "When a user greets someone, the message must include their name and end with an "
    "exclamation mark, so the greeting reads naturally on screen."
)
GOOD = 'def greet(name):\n    return f"Hello, {name}!"\n'
BAD = 'def greet(name):\n    return f"Hi {name}"\n'


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))


def _ready_task(title="Improve greeting") -> str:
    created = client.post(
        "/projects/demo-alpha/tasks",
        json={"title": title, "body": LONG_BODY},
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["id"]
    plan = client.post(f"/projects/demo-alpha/tasks/{task_id}/plan").json()
    assert plan["status"] == "ready", plan
    return task_id


def _change(content: str, path: str = "greeting.py") -> dict:
    return {"path": path, "content": content}


def _git_log(worktree: Path) -> list[str]:
    result = subprocess.run(
        ["git", "log", "--oneline"], cwd=worktree, capture_output=True, text=True, check=True
    )
    return result.stdout.strip().splitlines()


POLITE = 'def polite(name):\n    return f"Good day, {name}."\n'
POLITE_TEST = (
    "from polite import polite\n\n\n"
    "def test_polite():\n"
    '    assert polite("Ada") == "Good day, Ada."\n'
)


def test_a_passing_change_is_committed_on_the_task_branch():
    task_id = _ready_task()
    changes = [_change(POLITE, "polite.py"), _change(POLITE_TEST, "test_polite.py")]
    view = client.post(f"/projects/demo-alpha/tasks/{task_id}/code", json={"changes": changes}).json()
    assert view["status"] == "committed"
    assert view["branch"] == f"factory/{task_id}"
    assert view["commit"]
    assert view["attempts"] == 1
    assert {"polite.py", "test_polite.py"} <= set(view["written"])
    assert len(_git_log(Path(workspace.worktree_path("demo-alpha", task_id)))) == 2


def test_the_main_branch_is_untouched():
    task_id = _ready_task()
    client.post(
        f"/projects/demo-alpha/tasks/{task_id}/code",
        json={"changes": [_change(POLITE, "polite.py"), _change(POLITE_TEST, "test_polite.py")]},
    )
    main_log = _git_log(workspace.repo_path("demo-alpha"))
    assert len(main_log) == 1
    assert main_log[0].endswith("Initial demo codebase")


def test_a_no_op_change_commits_nothing_new():
    task_id = _ready_task()
    view = client.post(f"/projects/demo-alpha/tasks/{task_id}/code", json={"changes": [_change(GOOD)]}).json()
    assert view["status"] == "committed"
    assert len(_git_log(Path(workspace.worktree_path("demo-alpha", task_id)))) == 1


def test_failing_tests_pause_for_a_fix_and_then_commit():
    task_id = _ready_task()
    base = f"/projects/demo-alpha/tasks/{task_id}/code"
    first = client.post(base, json={"changes": [_change(BAD)]}).json()
    assert first["status"] == "needs_fix"
    assert first["pending"]["kind"] == "fix"
    assert "greet" in first["pending"]["test_output"] or "assert" in first["pending"]["test_output"]

    done = client.post(f"{base}/fix", json={"changes": [_change(GOOD)]}).json()
    assert done["status"] == "committed"
    assert done["attempts"] == 2


def test_three_failed_attempts_escalate_to_a_human():
    task_id = _ready_task()
    base = f"/projects/demo-alpha/tasks/{task_id}/code"
    client.post(base, json={"changes": [_change(BAD)]})
    client.post(f"{base}/fix", json={"changes": [_change(BAD)]})
    final = client.post(f"{base}/fix", json={"changes": [_change(BAD)]}).json()
    assert final["status"] == "escalated"
    assert final["attempts"] == 3
    assert final["pending"] is None


def test_fix_is_refused_when_nothing_is_waiting():
    task_id = _ready_task()
    response = client.post(
        f"/projects/demo-alpha/tasks/{task_id}/code/fix",
        json={"changes": [_change(GOOD)]},
    )
    assert response.status_code == 409


def test_code_is_refused_until_the_plan_is_ready():
    created = client.post(
        "/projects/demo-alpha/tasks",
        json={"title": "Add CSV export", "body": "Users want it."},
    ).json()
    response = client.post(
        f"/projects/demo-alpha/tasks/{created['id']}/code",
        json={"changes": [_change(GOOD)]},
    )
    assert response.status_code == 409


@pytest.mark.parametrize("path", ["../escape.py", "/etc/passwd", ".git/config", "a/../../b.py", ""])
def test_unsafe_paths_are_rejected_before_any_write(path):
    task_id = _ready_task()
    response = client.post(
        f"/projects/demo-alpha/tasks/{task_id}/code",
        json={"changes": [_change(GOOD, path=path)]},
    )
    assert response.status_code in (400, 422)
    assert not Path(workspace.worktree_path("demo-alpha", task_id)).exists()


def test_each_project_has_its_own_repo(tmp_path, monkeypatch):
    alpha = workspace.repo_path("demo-alpha")
    beta = workspace.repo_path("demo-beta")
    assert alpha != beta
    assert workspace.ensure_repo("demo-alpha") == alpha
    assert alpha.parent.name == "repos"


def test_oversize_content_is_refused():
    task_id = _ready_task()
    response = client.post(
        f"/projects/demo-alpha/tasks/{task_id}/code",
        json={"changes": [_change("x" * (workspace.MAX_FILE_CHARS + 1))]},
    )
    assert response.status_code == 422
