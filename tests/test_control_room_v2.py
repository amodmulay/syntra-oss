"""Stage 8 tests: every state change is visible in the event log, and the control room shows each panel."""

import pytest
from fastapi.testclient import TestClient

from factory.api import app
from factory.events import log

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


def _events_for(run_id: str, kind: str) -> list[dict]:
    return [e for e in log.since(0) if e.get("run_id") == run_id and e.get("kind") == kind]


def test_a_plan_emits_an_event():
    task = client.post("/projects/demo-alpha/tasks", json={"title": "Add CSV export", "body": "Users want it."}).json()
    client.post(f"/projects/demo-alpha/tasks/{task['id']}/plan")
    events = _events_for(task["id"], "plan")
    assert events and events[-1]["status"] == "needs_answers"


def test_a_deploy_emits_an_event_with_the_release():
    dep = client.post("/projects/demo-alpha/deployments").json()
    events = _events_for(f"deploy-{dep['release_id']}", "deploy")
    assert events and events[-1]["status"] == "deployed"


def test_a_pr_and_its_merge_emit_review_events():
    task = client.post("/projects/demo-alpha/tasks", json={"title": "Add polite greeting", "body": LONG_BODY}).json()
    base = f"/projects/demo-alpha/tasks/{task['id']}"
    client.post(f"{base}/plan")
    client.post(f"{base}/code", json={"changes": [
        {"path": "polite.py", "content": POLITE},
        {"path": "test_polite.py", "content": POLITE_TEST},
    ]})
    pr = client.post(f"{base}/pr").json()
    merged = client.post(f"/projects/demo-alpha/prs/{pr['number']}/merge").json()
    events = _events_for(f"pr-{pr['number']}", "review")
    assert [e["status"] for e in events][-2:] == ["approved", "merged"]
    assert merged["status"] == "merged"


def test_a_probe_failure_emits_an_observe_event():
    dep = client.post("/projects/demo-alpha/deployments").json()
    from factory import deploy
    (deploy.release_dir("demo-alpha", dep["release_id"]) / "greeting.py").write_text("x = 1\n", encoding="utf-8")
    client.post("/projects/demo-alpha/environments/staging/probe")
    events = [e for e in log.since(0) if e.get("kind") == "observe" and e.get("status") == "failed"]
    assert events


def test_the_control_room_has_every_panel():
    page = client.get("/control-room").text
    for panel in ("Live run", "Board", "Tasks", "Pull requests", "Environments", "Observations", "How it works",
                  "Intake graph", "Live events"):
        assert panel in page
    assert 'id="project"' in page
    assert "EventSource" in page
    assert "/projects/${projectId}/prs" in page


def test_the_control_room_reads_the_project_list_it_needs():
    assert client.get("/projects").status_code == 200
    assert client.get("/projects/demo-alpha/deployments").status_code == 200
    assert client.get("/projects/demo-alpha/observations").status_code == 200
