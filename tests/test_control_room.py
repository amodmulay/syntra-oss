"""Stage 2 tests: the graph view, live events, and the control room page."""

import json

import pytest
from fastapi.testclient import TestClient

from factory.api import _event_stream, app
from factory.config import load_projects
from factory.events import log
from factory.intake import intake_task

client = TestClient(app)
INTAKE_NODES = ["normalise", "screen", "score_risk", "dedupe", "store"]


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))


def test_graph_view_matches_the_code():
    view = client.get("/graphs/intake").json()
    for node in INTAKE_NODES:
        assert node in view["nodes"]
    pairs = {(e["source"], e["target"]) for e in view["edges"]}
    assert ("normalise", "screen") in pairs
    assert ("store", "__end__") in pairs


def test_a_run_emits_its_nodes_in_order():
    project = load_projects()["demo-alpha"]
    task = intake_task(project, "rest", "Live event check", "")

    finished = [e for e in log.since(0) if e["kind"] == "run_finished" and e.get("task_id") == task["id"]]
    assert finished, "run_finished event missing"
    run_id = finished[-1]["run_id"]

    events = [e for e in log.since(0) if e["run_id"] == run_id]
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "run_started"
    assert kinds[-1] == "run_finished"
    assert [e["node"] for e in events if e["kind"] == "node"] == INTAKE_NODES


def test_events_endpoint_filters_by_sequence():
    project = load_projects()["demo-alpha"]
    intake_task(project, "rest", "Sequence check", "")
    last = log.since(0)[-1]["seq"]
    assert client.get(f"/events?after={last}").json() == []
    assert all(e["seq"] > 0 for e in client.get("/events?after=0").json())


def test_sse_generator_pushes_a_new_event():
    start = log.since(0)[-1]["seq"] if log.since(0) else 0
    log.add("demo-alpha", "sse01", "node", node="screen")
    stream = _event_stream(start)
    chunk = next(stream)
    assert chunk.startswith("data: ")
    payload = json.loads(chunk[len("data: "):].strip())
    assert payload["run_id"] == "sse01"
    assert payload["node"] == "screen"


def test_control_room_page_is_served():
    response = client.get("/control-room")
    assert response.status_code == 200
    assert "control room" in response.text.lower()
    assert "EventSource" in response.text
