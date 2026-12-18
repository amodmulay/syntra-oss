"""Force close (cancel), purge, and the inbox's dismiss / forget.

Every GitHub call is faked (as in test_github_issues.py). Scratch data folders come from conftest.py.
"""

import json
import shutil
import subprocess
from contextlib import closing
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.base import empty_checkpoint

from factory import checkpoints, coder, config, events, github_issues, housekeeping, pipeline, review, sandbox, store, workspace
from factory.api import app

client = TestClient(app)
PID = "demo-alpha"
OTHER = "demo-beta"
GH = "gh-alpha"
INBOX = f"/projects/{GH}/connectors/github/inbox"
OLD = "2020-01-01T00:00:00+00:00"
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
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv(f"GITHUB_TOKEN_{GH.upper().replace('-', '_')}", raising=False)


@pytest.fixture(autouse=True)
def _fresh_connector_state():
    github_issues._state.clear()
    yield
    github_issues._state.clear()


@pytest.fixture
def fake_coder(monkeypatch):
    monkeypatch.setattr(coder, "propose_changes", lambda *a, **k: (CHANGES, {"agent": "coder"}))


class FakeGitHub:
    """Stands in for github_issues._fetch. Returns the issues it is given."""

    def __init__(self):
        self.items = []

    def __call__(self, url, headers, token):
        return 200, {}, json.dumps(self.items).encode()


@pytest.fixture
def fake_github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(github_issues, "_fetch", fake)
    return fake


def issue(number, title, labels=("factory",), body=""):
    return {"number": number, "title": title, "body": body, "labels": [{"name": n} for n in labels],
            "html_url": f"https://github.com/acme/app/issues/{number}"}


def _gh_project():
    response = client.post("/projects", json={"id": GH, "name": "GH Alpha", "github_repo": "acme/app", "github_mode": "issues"})
    assert response.status_code == 201, response.text


def _project():
    return config.load_projects()[GH]


def _inbox(status=None):
    return client.get(INBOX + (f"?status={status}" if status else "")).json()


def _make_stuck(item_id, decided_at):
    """The state a crash leaves: approved, decided at `decided_at`, no task."""
    with closing(store._connect(GH)) as con, con:
        con.execute("update issue_inbox set status = 'approved', task_id = null, decided_at = ? where id = ?",
                    (decided_at, item_id))


def _task(title="Add polite greeting", body=BODY, project=PID):
    return client.post(f"/projects/{project}/tasks", json={"title": title, "body": body}).json()


def _url(task_id, action="", project=PID):
    return f"/projects/{project}/tasks/{task_id}{action}"


def _stop_before_merge(monkeypatch):
    def stop(*args):
        raise pipeline._Stop()
    monkeypatch.setitem(pipeline.HANDLERS, "merge", stop)


def _view(task_id, project=PID):
    return next(v for v in pipeline.project_view(project) if v["task_id"] == task_id)


def _thread_exists(thread_id):
    return checkpoints.saver().get_tuple({"configurable": {"thread_id": thread_id}}) is not None


def _refs(git_dir):
    out = subprocess.run(["git", "--git-dir", str(git_dir), "for-each-ref", "--format=%(refname)"],
                         capture_output=True, text=True, check=True).stdout
    return sorted(out.split())


# --- A. force close ----------------------------------------------------------------------------

def test_close_stores_the_status_reason_by_and_time_on_the_task(fake_coder):
    task = _task()
    out = client.post(_url(task["id"], "/close"), json={"reason": "  not needed now  ", "by": "amod"})
    assert out.status_code == 200, out.text
    row = store.get_task(PID, task["id"])
    assert row["closed_status"] == "cancelled" and row["closed_reason"] == "not needed now"
    assert row["closed_by"] == "amod" and row["closed_at"]
    assert out.json()["task"]["closed"] == {"status": "cancelled", "reason": "not needed now", "by": "amod", "at": row["closed_at"]}
    assert any(e["kind"] == "task_closed" and e["task_id"] == task["id"] for e in events.log.since(0))


def test_close_checks_its_inputs_and_refuses_a_second_close(fake_coder):
    task = _task()
    assert client.post(_url(task["id"], "/close"), json={"reason": ""}).status_code == 422
    assert client.post(_url(task["id"], "/close"), json={"reason": "   "}).status_code == 422
    assert client.post(_url(task["id"], "/close"), json={"reason": "x" * 501}).status_code == 422
    assert client.post(_url(task["id"], "/close"), json={"reason": "ok", "by": "b" * 81}).status_code == 422
    assert client.post(f"/projects/nope/tasks/{task['id']}/close", json={"reason": "x"}).status_code == 404
    assert client.post(_url("nope", "/close"), json={"reason": "x"}).status_code == 404
    assert client.post(_url(task["id"], "/close"), json={"reason": "first"}).status_code == 200
    assert client.post(_url(task["id"], "/close"), json={"reason": "second"}).status_code == 409


def test_a_cancelled_task_is_never_advanced_by_a_pass_or_a_step(fake_coder):
    task = _task()
    client.post(_url(task["id"], "/step"))  # intake
    assert client.post(_url(task["id"], "/close"), json={"reason": "stop"}).status_code == 200
    assert task["id"] not in [a["task_id"] for a in pipeline.run_once(PID)["advanced"]]
    assert pipeline.step_task(PID, task["id"])["ran"] == []
    assert pipeline.advance(PID, task["id"])["ran"] == []
    assert client.post(_url(task["id"], "/step")).status_code == 409
    assert not [s for s in store.list_stages(PID) if s["task_id"] == task["id"] and s["stage"] != "intake"]
    view = _view(task["id"])
    assert view["current_status"] == "cancelled" and view["finished"] is True


def test_a_close_during_a_step_stops_the_walk_at_the_next_step(fake_coder, monkeypatch):
    task = _task()
    original = pipeline.HANDLERS["plan"]

    def plan_then_close(project, current, step, ctx):
        original(project, current, step, ctx)  # the running step finishes
        housekeeping.close_task(project, current["id"], "changed my mind", "tester")

    monkeypatch.setitem(pipeline.HANDLERS, "plan", plan_then_close)
    # The app runs every walk under the pipeline lock (run_once and step_task hold it), so a close made from a
    # step sees a pass running and keeps the worktree for purge. The test does the same.
    assert pipeline._run_lock.acquire(blocking=False)
    try:
        view = pipeline.advance(PID, task["id"])
    finally:
        pipeline._run_lock.release()
    assert "code" not in view["ran"]
    stages = {s["stage"]: s["status"] for s in view["stages"]}
    assert stages["plan"] == "done" and stages["code"] == "pending"
    assert not [s for s in store.list_stages(PID) if s["task_id"] == task["id"] and s["stage"] == "code"]
    assert view["current_status"] == "cancelled"


def test_closing_rejects_the_approved_pull_request_and_its_merge_is_409(fake_coder, monkeypatch):
    task = _task()
    _stop_before_merge(monkeypatch)
    pipeline.advance(PID, task["id"])
    pr = review.list_prs(PID)[0]
    assert pr["status"] == "approved"
    out = client.post(_url(task["id"], "/close"), json={"reason": "stop"}).json()
    assert out["pull_requests_rejected"] == [pr["number"]]
    assert store.get_pr(PID, pr["number"])["status"] == "rejected"
    merge = client.post(f"/projects/{PID}/prs/{pr['number']}/merge")
    assert merge.status_code == 409
    assert client.post(f"/projects/{PID}/prs/{pr['number']}/review").status_code == 409
    with pytest.raises(review.ReviewError):
        review.merge(PID, pr["number"])  # the module refuses too, so no gate depends on the route alone


def test_closing_removes_the_worktree_and_keeps_the_branch(fake_coder, monkeypatch):
    task = _task()
    _stop_before_merge(monkeypatch)
    pipeline.advance(PID, task["id"])
    worktree = workspace.worktree_path(PID, task["id"])
    assert worktree.exists()
    out = client.post(_url(task["id"], "/close"), json={"reason": "stop"}).json()
    assert out["worktree_removed"] is True and not worktree.exists()
    branch = workspace._git(["branch", "--list", f"factory/{task['id']}"], cwd=workspace.repo_path(PID))
    assert f"factory/{task['id']}" in branch


def test_a_close_keeps_the_worktree_while_a_pass_runs_and_purge_removes_it(fake_coder, monkeypatch):
    task = _task()
    _stop_before_merge(monkeypatch)
    pipeline.advance(PID, task["id"])
    worktree = workspace.worktree_path(PID, task["id"])
    assert worktree.exists()
    assert pipeline._run_lock.acquire(blocking=False)  # a pass is running
    try:
        out = client.post(_url(task["id"], "/close"), json={"reason": "stop"})
    finally:
        pipeline._run_lock.release()
    assert out.status_code == 200, out.text
    assert out.json()["worktree_removed"] is False
    assert "pipeline pass is running" in out.json()["worktree_error"]
    assert worktree.exists()  # never removed out from under a running step
    purged = client.post(_url(task["id"], "/purge"), json={"confirm": task["id"]})
    assert purged.status_code == 200 and purged.json()["worktree_removed"] is True
    assert not worktree.exists()


def test_a_cancelled_task_stays_cancelled_after_a_playbook_edit_removes_its_steps(fake_coder):
    task = _task()
    client.post(_url(task["id"], "/step"))  # intake
    client.post(_url(task["id"], "/step"))  # plan
    client.post(_url(task["id"], "/close"), json={"reason": "stop"})
    renamed = "\n".join([
        "name: custom", "steps:",
        "  - id: start", "    action: intake", "    next: plan",
        "  - id: plan", "    action: plan", "    next: code",
        "  - id: code", "    action: code", "    next: review",
        "  - id: review", "    action: review", "    next: merge",
        "  - id: merge", "    action: merge", "    next: deploy",
        "  - id: deploy", "    action: deploy", "    next: observe",
        "  - id: observe", "    action: observe", "    next: end",
    ])
    assert client.put(f"/projects/{PID}/playbook", json={"yaml": renamed}).status_code == 200
    assert pipeline.step_task(PID, task["id"])["ran"] == []
    assert task["id"] not in [a["task_id"] for a in pipeline.run_once(PID)["advanced"]]
    assert _view(task["id"])["current_status"] == "cancelled"


@pytest.mark.parametrize("method, action, body", [
    ("post", "/plan", None),
    ("post", "/plan/answers", {"answers": ["yes"]}),
    ("post", "/plan/decision", {"decision": "approve"}),
    ("post", "/code", {"changes": [{"path": "a.py", "content": "x = 1\n"}]}),
    ("post", "/code/generate", None),
    ("post", "/code/fix", {"changes": [{"path": "a.py", "content": "x = 1\n"}]}),
    ("post", "/pr", None),
    ("post", "/step", None),
])
def test_the_task_routes_answer_409_for_a_cancelled_task(method, action, body, fake_coder):
    task = _task()
    client.post(_url(task["id"], "/close"), json={"reason": "stop"})
    out = client.request(method.upper(), _url(task["id"], action), json=body)
    assert out.status_code == 409, out.text
    assert out.json()["detail"] == "task is cancelled"


def test_resubmitting_a_cancelled_request_creates_a_new_task(fake_coder):
    task = _task()
    client.post(_url(task["id"], "/close"), json={"reason": "not now"})
    again = _task()
    assert again["id"] != task["id"] and again["duplicate"] is False
    assert _task()["id"] == again["id"] and _task()["duplicate"] is True  # an open copy still dedupes


def test_a_running_step_with_no_pass_is_marked_stale(fake_coder):
    task = _task()
    store.set_stage(PID, task["id"], "plan", "running", "", "2020-01-01T00:00:00+00:00", "plan")
    assert _view(task["id"])["stale"] is True
    assert _view(task["id"])["current_status"] == "running"
    assert pipeline._run_lock.acquire(blocking=False)
    try:
        assert pipeline.task_view(PID, store.get_task(PID, task["id"]))["stale"] is False  # a pass is running
    finally:
        pipeline._run_lock.release()


# --- B. purge ----------------------------------------------------------------------------------

def test_purge_is_refused_for_a_task_that_has_not_ended(fake_coder):
    task = _task()
    client.post(_url(task["id"], "/step"))  # intake only
    out = client.post(_url(task["id"], "/purge"), json={"confirm": task["id"]})
    assert out.status_code == 409
    assert "force close it first" in out.json()["detail"]
    assert store.get_task(PID, task["id"]) is not None


def test_purge_needs_the_exact_task_id_as_confirm(fake_coder):
    task = _task()
    client.post(_url(task["id"], "/close"), json={"reason": "stop"})
    assert client.post(_url(task["id"], "/purge"), json={"confirm": "nope"}).status_code == 422
    assert client.post(_url(task["id"], "/purge"), json={"confirm": task["id"] + "x"}).status_code == 422
    assert client.post(_url(task["id"], "/purge"), json={}).status_code == 422
    assert store.get_task(PID, task["id"]) is not None


def test_purge_is_409_while_a_pipeline_pass_runs(fake_coder):
    task = _task()
    client.post(_url(task["id"], "/close"), json={"reason": "stop"})
    assert pipeline._run_lock.acquire(blocking=False)
    try:
        out = client.post(_url(task["id"], "/purge"), json={"confirm": task["id"]})
        assert out.status_code == 409
    finally:
        pipeline._run_lock.release()
    assert store.get_task(PID, task["id"]) is not None


def test_a_cancelled_task_that_never_ran_can_be_purged(fake_coder):
    task = _task()
    client.post(_url(task["id"], "/close"), json={"reason": "stop"})
    out = client.post(_url(task["id"], "/purge"), json={"confirm": task["id"]})
    assert out.status_code == 200, out.text
    assert out.json()["rows_deleted"]["tasks"] == 1
    assert store.get_task(PID, task["id"]) is None
    assert client.get(_url(task["id"])).status_code == 404


def test_purge_deletes_the_rows_and_this_tasks_two_checkpoint_threads_only(fake_coder):
    task = _task()
    pipeline.advance(PID, task["id"])  # finished: every step done
    other_task = _task(project=OTHER)
    tid = task["id"]
    plan_thread, code_thread = f"{PID}:plan:{tid}", f"{PID}:code:{tid}"
    decoy = f"{OTHER}:plan:{tid}"  # the same task id, in another project: must survive
    checkpoints.saver().put({"configurable": {"thread_id": decoy, "checkpoint_ns": ""}},
                            empty_checkpoint(), {"source": "input", "step": -1, "parents": {}}, {})
    assert _thread_exists(plan_thread) and _thread_exists(code_thread) and _thread_exists(decoy)
    assert store.list_prs(PID)

    out = client.post(_url(tid, "/purge"), json={"confirm": tid})
    assert out.status_code == 200, out.text
    body = out.json()
    assert body["checkpoint_threads_deleted"] == 2
    assert body["rows_deleted"]["tasks"] == 1 and body["rows_deleted"]["pull_requests"] == 1
    assert body["rows_deleted"]["task_stages"] >= 1

    assert not _thread_exists(plan_thread) and not _thread_exists(code_thread)
    assert _thread_exists(decoy)
    assert store.get_task(PID, tid) is None
    assert not [s for s in store.list_stages(PID) if s["task_id"] == tid]
    assert not [p for p in store.list_prs(PID) if p["task_id"] == tid]
    assert store.get_task(OTHER, other_task["id"]) is not None  # another project's task is untouched
    assert any(e["kind"] == "task_purged" and e["task_id"] == tid for e in events.log.since(0))


def test_purge_keeps_the_usage_rows_of_the_task(fake_coder):
    task = _task()
    pipeline.advance(PID, task["id"])
    store.insert_usage(PID, {"ts": "2026-01-01T00:00:00+00:00", "task_id": task["id"], "stage": "plan",
                             "agent": "architect", "tier": "local", "mode": "local", "provider": "none",
                             "model": "none", "tokens_in": 10, "tokens_out": 5, "cost_usd": 0.0,
                             "duration_ms": 1, "trace_id": None, "span_id": None})
    before = store.list_usage(PID)
    assert client.post(_url(task["id"], "/purge"), json={"confirm": task["id"]}).status_code == 200
    after = store.list_usage(PID)
    assert after == before
    assert [r for r in after if r["task_id"] == task["id"]]


def test_purge_deletes_only_the_local_branch_and_no_remote_ref(fake_coder):
    task = _task()
    pipeline.advance(PID, task["id"])
    tid = task["id"]
    remote = review.remote_path(PID)
    remote_refs = _refs(remote)
    assert f"refs/heads/factory/{tid}" in remote_refs  # pushed by open_pr
    out = client.post(_url(tid, "/purge"), json={"confirm": tid}).json()
    assert out["branch_deleted"] is True
    assert f"factory/{tid}" not in workspace._git(["branch", "--list"], cwd=workspace.repo_path(PID))
    assert _refs(remote) == remote_refs  # the bare remote is untouched


def test_purge_tombstones_the_inbox_row_that_made_the_task(fake_github):
    _gh_project()
    fake_github.items = [issue(12, "Make the greeting warmer", body="Please.")]
    github_issues.sync(_project())
    item = _inbox()[0]
    approved = client.post(f"{INBOX}/{item['id']}/approve")
    assert approved.status_code == 200, approved.text
    tid = approved.json()["task_id"]
    assert client.post(f"/projects/{GH}/tasks/{tid}/close", json={"reason": "stop"}).status_code == 200
    assert client.post(f"/projects/{GH}/tasks/{tid}/purge", json={"confirm": tid}).status_code == 200
    row = store.inbox_get(GH, item["id"])
    assert row["status"] == "dismissed" and row["title"] == "" and row["body"] == ""
    assert github_issues.sync(_project())["new_in_inbox"] == 0  # the issue is not pulled again


# --- C. inbox: dismiss, bulk dismiss, forget --------------------------------------------------

def test_a_dismissed_issue_is_not_added_again_by_sync(fake_github):
    _gh_project()
    fake_github.items = [issue(12, "Old request", labels=("factory",), body="details")]
    github_issues.sync(_project())
    item = _inbox()[0]
    assert client.post(f"{INBOX}/{item['id']}/dismiss").status_code == 200
    summary = github_issues.sync(_project())
    assert summary["new_in_inbox"] == 0 and summary["already_known"] == 1
    assert _inbox() == []
    row = _inbox("dismissed")[0]
    assert row["title"] == "" and row["body"] == "" and row["labels"] == [] and row["decided_at"]
    assert row["external_id"] == "acme/app#12"


def test_forget_needs_the_issue_id_and_only_a_dismissed_row_can_be_forgotten(fake_github):
    _gh_project()
    fake_github.items = [issue(12, "Old request")]
    github_issues.sync(_project())
    item = _inbox()[0]
    # The id has a '#', so it is sent as a query parameter (a bare '#' would start a URL fragment).
    assert client.delete(f"{INBOX}/{item['id']}", params={"confirm": "acme/app#12"}).status_code == 409  # pending
    client.post(f"{INBOX}/{item['id']}/dismiss")
    assert client.delete(f"{INBOX}/{item['id']}", params={"confirm": "wrong"}).status_code == 422
    assert client.delete(f"{INBOX}/{item['id']}").status_code == 422
    assert client.delete(f"{INBOX}/{item['id']}", params={"confirm": "acme/app#12"}).status_code == 200
    assert github_issues.sync(_project())["new_in_inbox"] == 1  # forgotten, so the next sync pulls it again


def test_a_stuck_row_is_dismissed_and_then_its_approval_is_refused(fake_github):
    _gh_project()
    fake_github.items = [issue(45, "Stuck")]
    github_issues.sync(_project())
    item = _inbox()[0]
    _make_stuck(item["id"], OLD)
    assert client.post(f"{INBOX}/{item['id']}/dismiss").status_code == 200
    refused = client.post(f"{INBOX}/{item['id']}/approve")
    assert refused.status_code == 409 and "already dismissed" in refused.json()["detail"]


def test_a_stuck_row_claimed_by_a_retry_cannot_be_dismissed(fake_github):
    _gh_project()
    fake_github.items = [issue(45, "Stuck")]
    github_issues.sync(_project())
    item = _inbox()[0]
    _make_stuck(item["id"], OLD)
    stale_before = github_issues._stale_before()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    assert store.inbox_claim(GH, item["id"], "approved", "", now, stale_before=stale_before)  # the retry won
    assert store.inbox_dismiss(GH, item["id"], now, stale_before) is False
    assert client.post(f"{INBOX}/{item['id']}/dismiss").status_code == 409


def test_a_fresh_approval_with_no_task_is_not_dismissed(fake_github):
    _gh_project()
    fake_github.items = [issue(45, "Fresh")]
    github_issues.sync(_project())
    item = _inbox()[0]
    _make_stuck(item["id"], datetime.now(timezone.utc).isoformat(timespec="seconds"))
    assert client.post(f"{INBOX}/{item['id']}/dismiss").status_code == 409


def test_dismiss_is_refused_for_an_approval_that_became_a_task(fake_github):
    _gh_project()
    fake_github.items = [issue(12, "Real work")]
    github_issues.sync(_project())
    item = _inbox()[0]
    assert client.post(f"{INBOX}/{item['id']}/approve").status_code == 200
    refused = client.post(f"{INBOX}/{item['id']}/dismiss")
    assert refused.status_code == 409 and "close that task" in refused.json()["detail"]


def test_bulk_dismiss_of_rejected_needs_the_exact_count(fake_github):
    _gh_project()
    fake_github.items = [issue(46, "First"), issue(47, "Second")]
    github_issues.sync(_project())
    for item in _inbox():
        assert client.post(f"{INBOX}/{item['id']}/reject").status_code == 200
    bulk = f"{INBOX}/dismiss"
    assert client.post(bulk, json={"status": "rejected", "confirm": "1"}).status_code == 422
    assert len(store.inbox_list(GH, "rejected")) == 2
    out = client.post(bulk, json={"status": "rejected", "confirm": "2"})
    assert out.status_code == 200 and out.json() == {"dismissed": 2, "kind": "rejected"}
    counts = client.get(f"/projects/{GH}/connectors").json()["github"]["inbox"]
    assert counts["dismissed"] == 2 and counts["rejected"] == 0


def test_bulk_dismiss_of_stuck_counts_only_stale_approvals(fake_github):
    _gh_project()
    fake_github.items = [issue(50, "Old stuck"), issue(51, "Fresh stuck"), issue(52, "Not stuck")]
    github_issues.sync(_project())
    by_number = {i["number"]: i for i in _inbox()}
    _make_stuck(by_number[50]["id"], OLD)
    _make_stuck(by_number[51]["id"], datetime.now(timezone.utc).isoformat(timespec="seconds"))
    assert client.post(f"{INBOX}/dismiss", json={"status": "stuck", "confirm": "2"}).status_code == 422
    assert client.post(f"{INBOX}/dismiss", json={"status": "stuck", "confirm": "1"}).json()["dismissed"] == 1
    assert store.inbox_get(GH, by_number[51]["id"])["status"] == "approved"  # fresh: not touched
    assert store.inbox_get(GH, by_number[52]["id"])["status"] == "pending"  # never stuck: not touched
    assert client.post(f"{INBOX}/dismiss", json={"status": "bogus", "confirm": "1"}).status_code == 422


def test_inbox_list_accepts_dismissed_and_counts_include_it(fake_github):
    _gh_project()
    fake_github.items = [issue(12, "One")]
    github_issues.sync(_project())
    client.post(f"{INBOX}/{_inbox()[0]['id']}/dismiss")
    assert [i["status"] for i in _inbox("dismissed")] == ["dismissed"]
    assert client.get(f"{INBOX}?status=bogus").status_code == 422
    assert client.get(f"/projects/{GH}/connectors").json()["github"]["inbox"]["dismissed"] == 1


def test_the_factory_room_has_the_close_purge_and_dismiss_controls():
    html = client.get("/factory-room").text
    for needle in ('data-pipe-close', 'data-pipe-purge', "Type the task id to purge", "Close task",
                   "cancelled", "stale", 'id="gh-clear-rejected"', 'id="gh-clear-stuck"', 'id="gh-dismissed"',
                   "data-gh-dismiss", "data-gh-forget", "/dismiss", "/purge", "/close"):
        assert needle in html, needle


# --- D. fixes from review: orphan pull requests, close during a purge, one pass check, dismiss after close ---

def test_an_orphan_pull_request_of_a_missing_task_counts_as_cancelled(fake_coder):
    orphan = "0123456789ab"  # no task row: a purged task must not leave its pull request 'open'
    number = store.insert_pr(PID, {"task_id": orphan, "branch": f"factory/{orphan}", "title": "Orphan",
                                   "status": "approved", "head_sha": None, "review": {}, "merged_sha": None,
                                   "created_at": OLD, "updated_at": OLD})
    assert store.is_closed(PID, orphan) is True
    for action in ("review", "merge"):
        out = client.post(f"/projects/{PID}/prs/{number}/{action}")
        assert out.status_code == 409 and out.json()["detail"] == "task is cancelled", out.text


def test_close_answers_from_its_own_data_even_if_a_purge_lands_during_it(fake_coder, monkeypatch):
    task = _task()
    project = config.load_projects()[PID]

    def purge_during_close(pid, task_id):
        store.purge_task_rows(pid, task_id, OLD)  # a purge that lands between the close and the reply
        return False, None

    monkeypatch.setattr(housekeeping, "_remove_worktree_if_idle", purge_during_close)
    out = housekeeping.close_task(project, task["id"], "stop", "tester")
    assert out["task"]["task_id"] == task["id"]
    assert out["task"]["closed"]["status"] == "cancelled"
    assert store.get_task(PID, task["id"]) is None


def test_a_project_view_asks_for_the_pass_state_once_not_once_per_task(fake_coder, monkeypatch):
    tasks = [_task(title=f"Greeting variant {i}", body=f"{BODY} Variant {i}.") for i in range(5)]
    for task in tasks:
        store.set_stage(PID, task["id"], "plan", "running", "", OLD, "plan")
    calls = []
    real_running = pipeline.running
    monkeypatch.setattr(pipeline, "running", lambda: calls.append(1) or real_running())
    views = pipeline.project_view(PID)
    assert len(calls) <= 1, f"running() was asked {len(calls)} times for {len(tasks)} tasks"
    ours = [v for v in views if v["task_id"] in {t["id"] for t in tasks}]
    assert len(ours) == 5 and all(v["stale"] is True for v in ours)


def test_a_row_whose_task_was_cancelled_can_be_dismissed(fake_github):
    _gh_project()
    fake_github.items = [issue(12, "Real work")]
    github_issues.sync(_project())
    item = _inbox()[0]
    tid = client.post(f"{INBOX}/{item['id']}/approve").json()["task_id"]
    assert client.post(f"/projects/{GH}/tasks/{tid}/close", json={"reason": "stop"}).status_code == 200
    out = client.post(f"{INBOX}/{item['id']}/dismiss")
    assert out.status_code == 200, out.text
    assert out.json()["status"] == "dismissed"
    assert _inbox() == []
