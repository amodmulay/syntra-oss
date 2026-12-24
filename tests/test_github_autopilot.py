"""GitHub Issues autopilot. Every HTTP call is faked: nothing reaches the network."""

import hashlib
import hmac
import json
import shutil

import pytest
from fastapi.testclient import TestClient

from factory import config, github_autopilot, github_issues, store
from factory.api import app
from factory.config import AutopilotConfig

client = TestClient(app)
PID = "gh-auto"
SECRET = "autopilot-test-secret"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path / "data"))
    projects = tmp_path / "projects"
    shutil.copytree(config.REPO_ROOT / "projects", projects)
    monkeypatch.setenv("FACTORY_PROJECTS_DIR", str(projects))
    for name in ("GITHUB_TOKEN", "GITHUB_TOKEN_GH_AUTO", "GITHUB_WRITE_TOKEN_GH_AUTO"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN_GH_AUTO", "read-token")
    monkeypatch.setenv("WEBHOOK_SECRET_GH_AUTO", SECRET)
    github_issues._state.clear()
    github_autopilot._last_promote.clear()
    return projects


class FakeGitHub:
    """Stands in for github_issues._fetch: the issue list for the ready label, and each issue's events."""

    def __init__(self):
        self.issues = []
        self.events = {}  # number -> list of events
        self.events_status = 200
        self.calls = []

    def __call__(self, url, headers, token):
        self.calls.append(url)
        if "/events" in url:
            if self.events_status != 200:
                return self.events_status, {}, b"{}"
            number = int(url.split("/issues/")[1].split("/")[0])
            return 200, {}, json.dumps(self.events.get(number, [])).encode()
        return 200, {}, json.dumps(self.issues).encode()


@pytest.fixture
def fake(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(github_issues, "_fetch", fake)
    return fake


def issue(number, title="Add a thing", labels=("factory:ready",), body="Do it."):
    return {"number": number, "title": title, "body": body, "labels": [{"name": n} for n in labels],
            "html_url": f"https://github.com/acme/app/issues/{number}"}


def labeled(login, label="factory:ready"):
    return {"event": "labeled", "label": {"name": label}, "actor": {"login": login}}


def project(autopilot=None):
    response = client.post("/projects", json={"id": PID, "name": "GH Auto", "github_repo": "acme/app", "github_mode": "issues"})
    assert response.status_code == 201, response.text
    if autopilot is not None:
        patched = client.patch(f"/projects/{PID}/github", json={"autopilot": autopilot})
        assert patched.status_code == 200, patched.text
    return config.load_projects()[PID]


ON = {"enabled": True, "allowed_labelers": ["alice"]}


def test_off_by_default_changes_nothing(fake):
    p = project()
    assert p.github.autopilot.enabled is False
    assert github_autopilot.promote(p) == {"enabled": False, "fetched": 0, "approved": 0, "skipped": {}}
    assert fake.calls == [] and store.list_tasks(PID) == []


def test_allowlisted_labeler_is_approved_into_one_task(fake):
    p = project(ON)
    fake.issues = [issue(7)]
    fake.events[7] = [labeled("alice")]
    assert github_autopilot.promote(p)["approved"] == 1
    (task,) = store.list_tasks(PID)
    assert task["source"] == "github"
    item = store.inbox_for_task(PID, task["id"])
    assert item["comment"].startswith("autopilot:") and "alice" in item["comment"]


def test_duplicate_trigger_does_nothing_more(fake):
    p = project(ON)
    fake.issues = [issue(7)]
    fake.events[7] = [labeled("alice")]
    github_autopilot.promote(p)
    again = github_autopilot.promote(p)
    assert again["approved"] == 0 and again["skipped"] == {"already_decided": 1}
    assert len(store.list_tasks(PID)) == 1


def test_labeler_not_on_allowlist_is_not_approved(fake):
    p = project(ON)
    fake.issues = [issue(7)]
    fake.events[7] = [labeled("mallory")]
    result = github_autopilot.promote(p)
    assert result["approved"] == 0 and result["skipped"] == {"labeler_not_allowed": 1}
    assert store.list_tasks(PID) == []


def test_empty_allowlist_means_nobody(fake):
    p = project({"enabled": True})
    fake.issues = [issue(7)]
    fake.events[7] = [labeled("alice")]
    assert github_autopilot.promote(p)["skipped"] == {"empty_allowlist": 1}


def test_latest_labeler_counts_and_an_unlabel_removes_readiness(fake):
    p = project(ON)
    fake.issues = [issue(7), issue(8)]
    fake.events[7] = [labeled("alice"), {"event": "unlabeled", "label": {"name": "factory:ready"}, "actor": {"login": "alice"}}]
    fake.events[8] = [labeled("alice"), labeled("mallory")]  # the latest labeler is the one that counts
    assert github_autopilot.promote(p)["approved"] == 0


def test_events_failure_fails_closed(fake):
    p = project(ON)
    fake.issues = [issue(7)]
    fake.events_status = 500
    assert github_autopilot.promote(p)["approved"] == 0


def test_pending_issue_labelled_later_is_promoted_with_fresh_text(fake):
    p = project(ON)
    store.inbox_insert(PID, {"connector": "github", "external_id": "acme/app#7", "number": 7, "title": "old title",
                             "body": "old", "url": "", "labels": ["factory"], "fetched_at": "2026-01-01T00:00:00+00:00"})
    fake.issues = [issue(7, title="New title", body="new body")]
    fake.events[7] = [labeled("alice")]
    assert github_autopilot.promote(p)["approved"] == 1
    (task,) = store.list_tasks(PID)
    assert task["title"] == "New title"


def test_open_task_cap(fake):
    p = project({**ON, "max_open_tasks": 1})
    fake.issues = [issue(7, "First thing"), issue(8, "Second, different thing")]
    fake.events[7] = fake.events[8] = [labeled("alice")]
    result = github_autopilot.promote(p)
    assert result["approved"] == 1 and result["skipped"] == {"too_many_open_tasks": 1}


def test_protected_paths_and_file_limit():
    patterns = AutopilotConfig().protected_paths
    assert github_autopilot.protected_hit(["src/app.py", ".github/workflows/ci.yml"], patterns) == ".github/workflows/ci.yml"
    assert github_autopilot.protected_hit(["web/.env.local"], patterns) == "web/.env.local"
    assert github_autopilot.protected_hit(["factory/auth.py"], patterns) == "factory/auth.py"
    assert github_autopilot.protected_hit(["src/app.py", "tests/test_app.py"], patterns) is None


def test_guard_sends_a_protected_change_to_a_person(fake, monkeypatch):
    p = project({**ON, "max_files": 2})
    fake.issues = [issue(7)]
    fake.events[7] = [labeled("alice")]
    github_autopilot.promote(p)
    (task,) = store.list_tasks(PID)
    monkeypatch.setattr(github_autopilot.workspace, "worktree_path", lambda *_: ".")
    for files, expect in (("a.py\nb.py\n", None), (".github/x.yml\n", "protected path"), ("a.py\nb.py\nc.py\n", "limit of 2")):
        monkeypatch.setattr(github_autopilot.workspace, "_git", lambda *a, _f=files, **k: _f)
        reason = github_autopilot.guard(p, task["id"])
        assert (reason is None) if expect is None else (expect in reason)
    monkeypatch.setattr(github_autopilot.workspace, "_git", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert "could not be inspected" in github_autopilot.guard(p, task["id"])  # fails closed


def test_guard_ignores_a_task_autopilot_did_not_approve(fake):
    p = project(ON)
    task = store.list_tasks(PID)
    assert task == [] and github_autopilot.guard(p, "no-such-task") is None


def _autopilot_task(fake):
    p = project(ON)
    fake.issues = [issue(7)]
    fake.events[7] = [labeled("alice")]
    github_autopilot.promote(p)
    return p, store.list_tasks(PID)[0]["id"]


def test_status_is_written_back_once_per_change(fake, monkeypatch):
    p, tid = _autopilot_task(fake)
    monkeypatch.setenv("GITHUB_WRITE_TOKEN_GH_AUTO", "write-token")
    sent = []
    monkeypatch.setattr(github_autopilot, "_send", lambda method, url, token, payload: sent.append((method, url, payload)) or 200)
    github_autopilot.report(p, tid, "running")
    github_autopilot.report(p, tid, "running")  # unchanged: nothing more is posted
    posts = [s for s in sent if s[0] == "POST"]
    assert len(posts) == 2 and posts[0][2] == {"labels": ["factory:running"]}
    assert posts[1][2]["body"] == github_autopilot.COMMENTS["running"]
    assert any(s[0] == "DELETE" and s[1].endswith("factory%3Aneeds-human") for s in sent)
    github_autopilot.report(p, tid, "needs-human")
    assert len([s for s in sent if s[0] == "POST"]) == 4


def test_no_write_token_means_no_write(fake, monkeypatch):
    p, tid = _autopilot_task(fake)
    monkeypatch.setattr(github_autopilot, "_send", lambda *a: pytest.fail("must not write without the write token"))
    github_autopilot.report(p, tid, "running")


def test_a_failed_write_never_raises_and_is_retried(fake, monkeypatch):
    p, tid = _autopilot_task(fake)
    monkeypatch.setenv("GITHUB_WRITE_TOKEN_GH_AUTO", "write-token")
    monkeypatch.setattr(github_autopilot, "_send", lambda *a: 403)
    github_autopilot.report(p, tid, "running")
    monkeypatch.setattr(github_autopilot, "_send", lambda *a: (_ for _ in ()).throw(OSError("down")))
    github_autopilot.report(p, tid, "running")  # must not raise
    assert github_autopilot._load_state(PID) == {}  # nothing was recorded, so the next change tries again


def test_state_mapping():
    assert github_autopilot.state_for("running") == "running"
    for status in ("waiting_human", "blocked", "failed", "stopped"):
        assert github_autopilot.state_for(status) == "needs-human"
    assert github_autopilot.state_for("done") is None


def _signed(body: bytes) -> dict:
    return {"X-Hub-Signature-256": "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()}


def test_trigger_endpoint(fake):
    project(ON)
    fake.issues = [issue(7)]
    fake.events[7] = [labeled("alice")]
    url = f"/projects/{PID}/autopilot/trigger"
    body = b'{"issue": 7}'
    assert client.post(url, content=body).status_code == 401
    assert client.post(url, content=body, headers={"X-Hub-Signature-256": "sha256=00"}).status_code == 401
    bad = b'{"issue": "7"}'
    assert client.post(url, content=bad, headers=_signed(bad)).status_code == 400
    ok = client.post(url, content=body, headers=_signed(body))
    assert ok.status_code == 200 and ok.json()["approved"] == 1
    assert client.post(url, content=body, headers=_signed(body)).json()["approved"] == 0


def test_trigger_refused_when_autopilot_is_off(fake):
    project()
    body = b'{"issue": 7}'
    assert client.post(f"/projects/{PID}/autopilot/trigger", content=body, headers=_signed(body)).status_code == 409


def test_patch_validates_autopilot_settings(fake):
    project()
    base = f"/projects/{PID}/github"
    assert client.patch(base, json={"autopilot": {"max_files": 0}}).status_code == 422
    assert client.patch(base, json={"autopilot": {"allowed_labelers": ["bad name"]}}).status_code == 422
    assert client.patch(base, json={"autopilot": {"token": "x"}}).status_code == 422
    body = client.patch(base, json={"autopilot": {"enabled": True, "allowed_labelers": ["alice"]}}).json()
    assert body["autopilot"]["enabled"] is True and body["autopilot"]["ready_label"] == "factory:ready"
