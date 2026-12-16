"""Stage 3 tests: questions pause the plan, high risk waits for a human, and no path skips the gate."""

import pytest
from fastapi.testclient import TestClient

from factory.api import app
from factory.config import load_projects
from factory.intake import intake_task
from factory.plan import rescore

client = TestClient(app)
LONG_BODY = (
    "When a user exports the list, the CSV file must include every column and "
    "open in a spreadsheet without errors."
)


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))


@pytest.fixture
def alpha():
    return load_projects()["demo-alpha"]  # low default, human approval from high


def _task(project, title, body):
    return intake_task(project, "rest", title, body)


def test_thin_task_asks_questions_first(alpha):
    task = _task(alpha, "Add CSV export", "Users want it.")
    view = client.post(f"/projects/demo-alpha/tasks/{task['id']}/plan").json()
    assert view["status"] == "needs_answers"
    assert view["pending"]["kind"] == "questions"
    assert len(view["pending"]["questions"]) == 2


def test_answers_resume_the_plan_to_ready(alpha):
    task = _task(alpha, "Add CSV export", "Users want it.")
    base = f"/projects/demo-alpha/tasks/{task['id']}/plan"
    client.post(base)
    view = client.post(f"{base}/answers", json={"answers": [LONG_BODY, "Export opens cleanly."]}).json()
    assert view["status"] == "ready"  # low risk: no human gate
    assert view["design"]["test_plan"]
    assert any(line.startswith("Acceptance:") for line in view["requirements"])


def test_high_risk_waits_for_approval(alpha):
    task = _task(alpha, "Change login flow", LONG_BODY)
    base = f"/projects/demo-alpha/tasks/{task['id']}/plan"
    view = client.post(base).json()
    assert view["status"] == "needs_approval"
    assert view["pending"]["design"]["risk_tier"] == "high"


def test_approve_finishes_the_plan(alpha):
    task = _task(alpha, "Change login flow", LONG_BODY)
    base = f"/projects/demo-alpha/tasks/{task['id']}/plan"
    client.post(base)
    view = client.post(f"{base}/decision", json={"decision": "approve"}).json()
    assert view["status"] == "approved"


def test_reject_stops_the_plan(alpha):
    task = _task(alpha, "Change login flow", LONG_BODY)
    base = f"/projects/demo-alpha/tasks/{task['id']}/plan"
    client.post(base)
    view = client.post(f"{base}/decision", json={"decision": "reject"}).json()
    assert view["status"] == "rejected"


def test_decision_is_refused_when_nothing_is_waiting(alpha):
    task = _task(alpha, "Fix typo", LONG_BODY)
    base = f"/projects/demo-alpha/tasks/{task['id']}/plan"
    client.post(base)  # ready, nothing pending
    response = client.post(f"{base}/decision", json={"decision": "approve"})
    assert response.status_code == 409


def test_starting_twice_does_not_restart(alpha):
    task = _task(alpha, "Add CSV export", "Users want it.")
    base = f"/projects/demo-alpha/tasks/{task['id']}/plan"
    first = client.post(base).json()
    second = client.post(base).json()
    assert first["pending"] == second["pending"]


def test_design_can_raise_risk_but_not_lower_it():
    assert rescore("low", "Store the user password hash") == "critical"
    assert rescore("high", "Fix a typo") == "high"


def test_unknown_task_is_404(alpha):
    assert client.post("/projects/demo-alpha/tasks/nope/plan").status_code == 404
