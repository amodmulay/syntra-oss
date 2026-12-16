"""Paused work survives a restart: checkpoints live on disk, not in memory."""

import pytest
from fastapi.testclient import TestClient

from factory import checkpoints, code_phase, plan
from factory.api import app
from factory.config import load_projects
from factory.intake import intake_task

client = TestClient(app)


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))


def _restart():
    """Forget everything held in this process, as a restart would."""
    checkpoints._savers.clear()
    checkpoints._graphs.clear()


def test_a_paused_plan_survives_a_restart():
    alpha = load_projects()["demo-alpha"]
    task = intake_task(alpha, "rest", "Add CSV export", "Users want it.")
    base = f"/projects/demo-alpha/tasks/{task['id']}/plan"
    assert client.post(base).json()["status"] == "needs_answers"

    _restart()

    view = client.get(base).json()
    assert view["status"] == "needs_answers"
    assert len(view["pending"]["questions"]) == 2

    # And it can still be resumed after the restart.
    done = client.post(f"{base}/answers", json={"answers": ["A long enough answer here.", "Opens cleanly."]}).json()
    assert done["status"] == "ready"


def test_a_paused_fix_survives_a_restart():
    alpha = load_projects()["demo-alpha"]
    task = intake_task(
        alpha,
        "rest",
        "Improve greeting",
        "When a user greets someone, the message must include their name and end with an exclamation mark, so it reads naturally.",
    )
    base = f"/projects/demo-alpha/tasks/{task['id']}"
    client.post(f"{base}/plan")
    bad = 'def greet(name):\n    return f"Hi {name}"\n'
    first = client.post(f"{base}/code", json={"changes": [{"path": "greeting.py", "content": bad}]}).json()
    assert first["status"] == "needs_fix"

    _restart()

    view = client.get(f"{base}/code").json()
    assert view["status"] == "needs_fix"
    assert view["attempts"] == 1


def test_checkpoints_are_a_file_in_the_data_folder(tmp_path):
    alpha = load_projects()["demo-alpha"]
    intake_task(alpha, "rest", "Add CSV export", "Users want it.")
    task = intake_task(alpha, "rest", "Second task", "Users want it.")
    client.post(f"/projects/demo-alpha/tasks/{task['id']}/plan")
    assert (tmp_path / "checkpoints.sqlite3").exists()
    assert plan.plan_view("demo-alpha", task["id"])["status"] == "needs_answers"
    assert code_phase.code_view("demo-alpha", task["id"])["status"] == "not_started"
