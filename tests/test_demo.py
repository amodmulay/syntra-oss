"""The control room's demo run: one at a time, and the page wires to it."""

import threading
import time

from fastapi.testclient import TestClient

from factory import demo
from factory.api import app

client = TestClient(app)


def _wait_idle(timeout: float = 5.0) -> None:
    end = time.time() + timeout
    while time.time() < end and demo.status()["running"]:
        time.sleep(0.02)


def test_status_starts_idle():
    body = client.get("/demo/status").json()
    assert body["running"] is False
    assert isinstance(body["runs"], list)


def test_a_run_starts_in_the_background_and_is_recorded(monkeypatch):
    def fake(run, stamp):
        demo._record(run, "intake", True, "task t-1, risk low")
        run["outcome"] = "coded"

    monkeypatch.setattr(demo, "_execute", fake)
    response = client.post("/demo/run")
    assert response.status_code == 202
    _wait_idle()
    last = client.get("/demo/status").json()["runs"][-1]
    assert last["outcome"] == "coded"
    assert last["steps"][0]["step"] == "intake"
    assert last["finished"]


def test_a_second_run_is_refused_while_one_is_active(monkeypatch):
    release = threading.Event()

    def slow(run, stamp):
        release.wait(5)
        run["outcome"] = "coded"

    monkeypatch.setattr(demo, "_execute", slow)
    first = client.post("/demo/run")
    assert first.status_code == 202
    second = client.post("/demo/run")
    assert second.status_code == 409
    release.set()
    _wait_idle()


def test_a_failure_is_recorded_not_hidden(monkeypatch):
    def failing(run, stamp):
        demo._record(run, "error", False, "sandbox is down")
        run["outcome"] = "failed"

    monkeypatch.setattr(demo, "_execute", failing)
    client.post("/demo/run")
    _wait_idle()
    last = client.get("/demo/status").json()["runs"][-1]
    assert last["outcome"] == "failed"
    assert last["steps"][-1]["ok"] is False


def test_the_control_room_wires_to_the_live_stream_and_the_demo():
    html = client.get("/control-room").text
    assert "EventSource" in html
    assert 'id="run-demo"' in html
    assert "/demo/run" in html
    assert "/demo/status" in html
