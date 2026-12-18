"""The automated pipeline: tasks walk the lifecycle, and stop at every human gate."""

import json
import shutil

import pytest
from fastapi.testclient import TestClient

from factory import code_phase, coder, config, deploy, events, llm, pipeline, review, sandbox, store
from factory.api import app

client = TestClient(app)
PID = "demo-alpha"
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


@pytest.fixture
def fake_coder(monkeypatch):
    calls = []

    def propose(project_id, task, requirements, model=None):
        calls.append(task["id"])
        return CHANGES, {"agent": "coder"}

    monkeypatch.setattr(coder, "propose_changes", propose)
    return calls


def _task(title="Add polite greeting", body=BODY, project=PID):
    return client.post(f"/projects/{project}/tasks", json={"title": title, "body": body}).json()


def _stages(project, task_id):
    view = next(t for t in pipeline.project_view(project) if t["task_id"] == task_id)
    return {s["stage"]: s["status"] for s in view["stages"]}, view


def test_a_task_walks_every_stage_to_an_observed_release(fake_coder):
    task = _task()
    view = pipeline.advance(PID, task["id"])
    stages, _ = _stages(PID, task["id"])
    assert set(stages.values()) == {"done"}, stages
    assert view["finished"] is True
    assert review.list_prs(PID)[0]["status"] == "merged"
    assert deploy.environment(PID, "staging")["state"]["current"]
    kinds = [(e["stage"], e["status"]) for e in events.log.since(0) if e["kind"] == "pipeline" and e["task_id"] == task["id"]]
    assert ("code", "done") in kinds and ("observe", "done") in kinds


def test_a_thin_task_waits_for_a_person_and_resumes_after_answers(fake_coder):
    task = _task(body="make it nicer")
    view = pipeline.advance(PID, task["id"])
    assert (view["current_stage"], view["current_status"]) == ("plan", "waiting_human")
    assert fake_coder == []  # the coder never ran on an unanswered plan

    client.post(f"/projects/{PID}/tasks/{task['id']}/plan/answers", json={"answers": ["it greets", "greet Ada"]})
    assert pipeline.advance(PID, task["id"])["finished"] is True


def test_a_task_that_needs_approval_is_never_approved_by_the_pipeline(fake_coder):
    client.post("/projects", json={"id": "strict-one", "name": "Strict", "default_tier": "low", "human_approval_from": "low",
                                   "github_repo": "acme/strict"})
    task = _task(project="strict-one")
    view = pipeline.advance("strict-one", task["id"])
    assert (view["current_stage"], view["current_status"]) == ("plan", "waiting_human")
    assert "approve" in view["reason"]
    assert fake_coder == []
    assert pipeline.advance("strict-one", task["id"])["current_status"] == "waiting_human"  # still waiting
    client.post(f"/projects/strict-one/tasks/{task['id']}/plan/decision", json={"decision": "approve"})
    view = pipeline.advance("strict-one", task["id"])
    assert (view["current_stage"], view["current_status"]) == ("review", "waiting_human")  # the PR gate holds too
    assert review.list_prs("strict-one")[0]["status"] == "awaiting_approval"


def test_no_ready_model_blocks_the_code_stage_and_resumes_when_one_is_ready(monkeypatch):
    task = _task()
    view = pipeline.advance(PID, task["id"])  # provider is "none" in tests
    assert (view["current_stage"], view["current_status"]) == ("code", "blocked")
    assert "no model" in view["reason"]
    assert _stages(PID, task["id"])[0]["plan"] == "done"

    monkeypatch.setattr(coder, "propose_changes", lambda *a, **k: (CHANGES, {}))
    assert pipeline.advance(PID, task["id"])["finished"] is True


def test_a_failed_stage_is_not_retried_by_itself(monkeypatch):
    calls = []

    def bad(*a, **k):
        calls.append(1)
        raise coder.CoderError("the coder returned no changes")

    monkeypatch.setattr(coder, "propose_changes", bad)
    task = _task()
    assert pipeline.advance(PID, task["id"])["current_status"] == "failed"
    pipeline.run_once()
    pipeline.run_once()
    assert len(calls) == 1


def test_a_stopped_sandbox_blocks_the_task_instead_of_failing_it(fake_coder, monkeypatch):
    def down(*a, **k):
        raise sandbox.SandboxError("Docker is not running")

    monkeypatch.setattr(sandbox, "run_tests", down)
    task = _task()
    view = pipeline.advance(PID, task["id"])
    assert view["current_status"] == "blocked" and "sandbox" in view["reason"]


def test_a_duplicate_task_is_skipped(fake_coder):
    first = _task()
    second = _task()
    assert second["duplicate"] is True and second["id"] == first["id"]
    pipeline.run_once()
    assert fake_coder == [first["id"]]


def test_the_inbox_turns_files_into_tasks(fake_coder):
    inbox = pipeline.inbox_dir(PID)
    inbox.mkdir(parents=True)
    (inbox / "a.md").write_text("# Add polite greeting\n" + BODY, encoding="utf-8")
    (inbox / "b.json").write_text(json.dumps({"title": "Another change", "body": BODY + " Twice."}), encoding="utf-8")
    (inbox / "bad.json").write_text("{not json", encoding="utf-8")
    result = pipeline.run_once(PID)
    assert len(result["ingested"]) == 2
    assert (inbox / "processed" / "a.md").exists() and (inbox / "rejected" / "bad.json").exists()
    assert {t["title"] for t in store.list_tasks(PID)} == {"Add polite greeting", "Another change"}
    assert len(result["advanced"]) == 2


def test_two_passes_never_overlap(fake_coder):
    assert pipeline._run_lock.acquire(blocking=False)
    try:
        with pytest.raises(pipeline.PipelineBusy):
            pipeline.run_once()
        assert client.post("/pipeline/run").status_code == 409
    finally:
        pipeline._run_lock.release()


def test_the_worker_is_off_until_asked_and_stops_when_asked():
    assert client.get("/pipeline").json()["autorun"] is False
    assert client.post("/pipeline/autorun", json={"enabled": True, "interval_seconds": 5}).json()["autorun"] is True
    assert client.post("/pipeline/autorun", json={"enabled": False}).json()["autorun"] is False


def test_the_pipeline_route_lists_tasks_with_every_stage(fake_coder):
    task = _task()
    rows = client.get(f"/projects/{PID}/pipeline").json()
    assert [s["stage"] for s in rows[0]["stages"]] == list(pipeline.STAGES)
    assert rows[0]["task_id"] == task["id"] and rows[0]["current_stage"] == "intake"
    assert client.get("/projects/nope/pipeline").status_code == 404


def test_another_projects_tasks_are_never_touched(fake_coder):
    other = _task(project="demo-beta")
    pipeline.run_once(PID)
    assert fake_coder == []
    assert _stages("demo-beta", other["id"])[0]["plan"] == "pending"
