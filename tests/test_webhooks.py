"""Stage 1 tests: signatures, payload mapping, and the webhook routes."""

import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from factory import adapters
from factory.api import app

client = TestClient(app)
SECRET = "test-secret"


@pytest.fixture(autouse=True)
def _private_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WEBHOOK_SECRET_DEMO_ALPHA", SECRET)
    monkeypatch.delenv("WEBHOOK_SECRET_DEMO_BETA", raising=False)


def _github_sig(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def _slack_sig(body: bytes, ts: str) -> str:
    base = b"v0:" + ts.encode() + b":" + body
    return "v0=" + hmac.new(SECRET.encode(), base, hashlib.sha256).hexdigest()


def test_github_signature_checks():
    body = b'{"x": 1}'
    assert adapters.verify_github(SECRET, body, _github_sig(body))
    assert not adapters.verify_github(SECRET, body + b" ", _github_sig(body))
    assert not adapters.verify_github(SECRET, body, None)


def test_slack_signature_and_replay_window():
    body = b"{}"
    now = time.time()
    ts = str(int(now))
    assert adapters.verify_slack(SECRET, body, ts, _slack_sig(body, ts), now=now)
    old = str(int(now) - 1000)
    assert not adapters.verify_slack(SECRET, body, old, _slack_sig(body, old), now=now)


def test_github_issue_mapping_and_ignored_events():
    payload = {"action": "opened", "issue": {"title": "Add export", "body": None}}
    fields = adapters.github_issue_to_task("issues", payload)
    assert fields == {"source": "github", "title": "Add export", "body": ""}
    assert adapters.github_issue_to_task("push", payload) is None
    assert adapters.github_issue_to_task("issues", {"action": "closed"}) is None


def test_slack_bot_messages_are_skipped():
    bot = {"event": {"type": "message", "bot_id": "B1", "text": "hi"}}
    assert adapters.slack_event_to_task(bot) is None


def test_github_webhook_creates_a_task():
    body = json.dumps(
        {"action": "opened", "issue": {"title": "Login broken", "body": "auth fails"}}
    ).encode()
    response = client.post(
        "/webhooks/github/demo-alpha",
        content=body,
        headers={
            "X-Hub-Signature-256": _github_sig(body),
            "X-GitHub-Event": "issues",
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 200
    task = response.json()
    assert task["source"] == "github"
    assert task["risk_tier"] == "high"  # "login" is a high-risk keyword


def test_github_webhook_rejects_bad_signature():
    body = b'{"action": "opened", "issue": {"title": "x"}}'
    response = client.post(
        "/webhooks/github/demo-alpha",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=wrong", "X-GitHub-Event": "issues"},
    )
    assert response.status_code == 401


def test_webhook_refuses_when_no_secret_is_set():
    body = b"{}"
    response = client.post(
        "/webhooks/github/demo-beta",
        content=body,
        headers={"X-Hub-Signature-256": _github_sig(body), "X-GitHub-Event": "issues"},
    )
    assert response.status_code == 503


def test_slack_url_verification_and_message():
    challenge = {"type": "url_verification", "challenge": "abc123"}
    body = json.dumps(challenge).encode()
    ts = str(int(time.time()))
    headers = {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": _slack_sig(body, ts)}
    assert client.post("/webhooks/slack/demo-alpha", content=body, headers=headers).json() == {
        "challenge": "abc123"
    }

    message = {"type": "event_callback", "event": {"type": "message", "text": "Please add dark mode"}}
    body = json.dumps(message).encode()
    headers = {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": _slack_sig(body, ts)}
    task = client.post("/webhooks/slack/demo-alpha", content=body, headers=headers).json()
    assert task["source"] == "slack"
    assert task["risk_tier"] == "low"  # no risk keyword, so demo-alpha's default applies
