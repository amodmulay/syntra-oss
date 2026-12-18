"""A redelivered GitHub or Slack event does not make a second task, even after its first task was cancelled.

REST keeps the rule that a resubmitted request after a cancel is a new task (see test_housekeeping.py).
"""

import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from factory import store
from factory.api import app

client = TestClient(app)
PID = "demo-alpha"
SECRET = "test-webhook-secret-not-real"
GITHUB_ISSUE = {"action": "opened", "issue": {"title": "Add a polite greeting",
                                              "body": "Greet by name and end with an exclamation mark."}}
SLACK_MESSAGE = {"type": "event_callback", "event": {"type": "message", "text": "Add a farewell message\nIt says goodbye."}}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WEBHOOK_SECRET_DEMO_ALPHA", SECRET)


def _github(payload):
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    return client.post(f"/webhooks/github/{PID}", content=body, headers={
        "X-Hub-Signature-256": signature, "X-GitHub-Event": "issues", "Content-Type": "application/json"})


def _slack(payload):
    body = json.dumps(payload).encode()
    timestamp = str(int(time.time()))
    base = b"v0:" + timestamp.encode() + b":" + body
    signature = "v0=" + hmac.new(SECRET.encode(), base, hashlib.sha256).hexdigest()
    return client.post(f"/webhooks/slack/{PID}", content=body, headers={
        "X-Slack-Request-Timestamp": timestamp, "X-Slack-Signature": signature, "Content-Type": "application/json"})


def _titled(title):
    return [t for t in store.list_tasks(PID) if t["title"] == title]


def _cancel(task_id):
    assert client.post(f"/projects/{PID}/tasks/{task_id}/close", json={"reason": "not now"}).status_code == 200


def test_a_redelivered_github_issue_after_cancel_is_the_same_task_as_a_duplicate():
    first = _github(GITHUB_ISSUE)
    assert first.status_code == 200, first.text
    assert first.json()["duplicate"] is False
    _cancel(first.json()["id"])
    again = _github(GITHUB_ISSUE)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"] and again.json()["duplicate"] is True
    assert len(_titled("Add a polite greeting")) == 1  # no second task


def test_a_redelivered_slack_message_after_cancel_is_the_same_task_as_a_duplicate():
    first = _slack(SLACK_MESSAGE)
    assert first.status_code == 200, first.text
    _cancel(first.json()["id"])
    again = _slack(SLACK_MESSAGE)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"] and again.json()["duplicate"] is True
    assert len(_titled("Add a farewell message")) == 1


def test_a_rest_resubmit_after_cancel_still_creates_a_new_task():
    body = {"title": "Add a polite greeting", "body": "Greet by name and end with an exclamation mark."}
    first = client.post(f"/projects/{PID}/tasks", json=body).json()
    _cancel(first["id"])
    again = client.post(f"/projects/{PID}/tasks", json=body).json()
    assert again["id"] != first["id"] and again["duplicate"] is False
