"""The automated pipeline: every task, from intake to an observed release.

  intake -> plan -> code -> review -> merge -> deploy -> observe

`advance` walks one task as far as it can go. It only calls the same gated functions a person
would use through the API, and it never decides for anyone:

- a plan that asks questions or needs approval stops the task: `waiting_human`
- a pull request that awaits approval stops the task: `waiting_human`
- no ready model, a stopped sandbox, or failing tests stop the task: `blocked`
- a rejected plan or pull request, a merge conflict, or a failed deploy: `failed` / `stopped`

The pipeline never answers a question, never approves a plan or a pull request, and deploys only
to staging. Agent output is data: it can change a task's files on its own branch, never a gate.

Each stage's state is recorded (table task_stages) and announced on the live event log. A task that
is waiting on a person resumes the next time the pipeline runs after that person acts. Stages that
`failed` or were `stopped` are not retried by themselves, so a broken task cannot burn tokens in a loop.

Ingestion: besides the REST API and the webhooks, a folder data/inbox/<project>/ takes files. A
`.md` or `.txt` file is a task (first line is the title, the rest is the body); a `.json` file holds
{"title", "body"}. Ingested files move to processed/, and unreadable ones to rejected/.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from factory import code_phase, coder, deploy, llm, observe, review, sandbox, store, telemetry, workspace
from factory import plan as plan_mod
from factory.config import ProjectConfig, load_projects
from factory.events import log
from factory.intake import MAX_BODY_CHARS, intake_task

STAGES = ("intake", "plan", "code", "review", "merge", "deploy", "observe")
# done: finished. running: in progress. waiting_human: a person must act. blocked: cannot run
# right now, retried on the next pass. failed / stopped: ended, not retried by itself.
STATUSES = ("pending", "running", "done", "waiting_human", "blocked", "failed", "stopped", "skipped")
RETRY = ("pending", "running", "waiting_human", "blocked")
DEFAULT_INTERVAL = 30.0

_run_lock = threading.Lock()
_worker: dict = {"thread": None, "stop": None, "interval": DEFAULT_INTERVAL, "passes": 0, "last": None}


class PipelineBusy(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _set(project_id: str, task_id: str, stage: str, status: str, reason: str = "") -> None:
    store.set_stage(project_id, task_id, stage, status, reason[:500], _now())
    log.add(project_id, task_id, "pipeline", stage=stage, status=status, task_id=task_id, reason=reason[:200])


class _Stop(Exception):
    """Ends the walk for this task, after the stage was recorded."""


def _halt(project_id: str, task_id: str, stage: str, status: str, reason: str) -> None:
    _set(project_id, task_id, stage, status, reason)
    raise _Stop()


# --- ingestion ---------------------------------------------------------------------------

def inbox_dir(project_id: str) -> Path:
    return store.data_dir() / "inbox" / project_id


def _read_inbox_file(path: Path) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        data = json.loads(text)
        title, body = str(data["title"]), str(data.get("body", ""))
    else:
        lines = text.strip().splitlines()
        title = lines[0].lstrip("# ").strip() if lines else ""
        body = "\n".join(lines[1:]).strip()
    title = title.strip()
    if not title or len(title) > 200 or len(body) > MAX_BODY_CHARS:
        raise ValueError("a task needs a title of up to 200 characters and a shorter body")
    return title, body


def ingest_inbox(project: ProjectConfig) -> list[dict]:
    """Turn each file in the project's inbox into an intake task. Returns what was ingested."""
    folder = inbox_dir(project.id)
    if not folder.is_dir():
        return []
    ingested: list[dict] = []
    for path in sorted(p for p in folder.iterdir() if p.is_file() and p.suffix in (".md", ".txt", ".json")):
        try:
            title, body = _read_inbox_file(path)
            task = intake_task(project, "rest", title, body)
            ingested.append({"file": path.name, "task_id": task["id"], "duplicate": task.get("duplicate", False)})
            target = "processed"
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            target = "rejected"
        (folder / target).mkdir(exist_ok=True)
        path.replace(folder / target / path.name)
    return ingested


# --- one task ----------------------------------------------------------------------------

def _plan(project: ProjectConfig, task: dict) -> None:
    pid, tid = project.id, task["id"]
    view = plan_mod.plan_view(pid, tid)
    if view["status"] == "not_started":
        _set(pid, tid, "plan", "running")
        view = plan_mod.start_plan(pid, task, project.risk_policy.human_approval_from)
    status = view["status"]
    if status in ("ready", "approved"):
        _set(pid, tid, "plan", "done", f"plan {status}")
    elif status == "needs_answers":
        _halt(pid, tid, "plan", "waiting_human", "the analyst needs answers to its questions")
    elif status == "needs_approval":
        _halt(pid, tid, "plan", "waiting_human", f"risk tier {view['risk_tier']} needs a person to approve the plan")
    elif status == "rejected":
        _halt(pid, tid, "plan", "stopped", "the plan was rejected")
    else:
        _halt(pid, tid, "plan", "blocked", f"plan status '{status}'")


def _code(project: ProjectConfig, task: dict) -> None:
    pid, tid = project.id, task["id"]
    view = code_phase.code_view(pid, tid)
    if view["status"] == "not_started":
        _set(pid, tid, "code", "running")
        requirements = plan_mod.plan_view(pid, tid)["requirements"]
        try:
            changes, run = coder.propose_changes(pid, task, requirements)
        except llm.ModelUnavailable as exc:
            _halt(pid, tid, "code", "blocked", f"no model is ready: {exc}")
        except coder.CoderError as exc:
            _halt(pid, tid, "code", "failed", str(exc))
        try:
            view = code_phase.start_code(pid, tid, changes)
        except sandbox.SandboxError as exc:
            _halt(pid, tid, "code", "blocked", f"sandbox unavailable: {exc}")
    if view["status"] == "committed":
        _set(pid, tid, "code", "done", f"committed {str(view.get('commit') or '')[:10]}")
    elif view["status"] == "needs_fix":
        _halt(pid, tid, "code", "waiting_human", "tests still fail after the automatic fixes; a person must fix the code")
    else:
        _halt(pid, tid, "code", "blocked", f"code status '{view['status']}'")


def _pr_for(project_id: str, task_id: str) -> dict | None:
    mine = [p for p in review.list_prs(project_id) if p["task_id"] == task_id]
    return mine[-1] if mine else None


def _review(project: ProjectConfig, task: dict) -> dict:
    pid, tid = project.id, task["id"]
    pr = _pr_for(pid, tid)
    try:
        if pr is None:
            _set(pid, tid, "review", "running")
            pr = review.open_pr(pid, tid)
        elif pr["status"] == "changes_requested":
            pr = review.review(pid, pr["number"])  # the person may have fixed it since
    except review.ReviewError as exc:
        _halt(pid, tid, "review", "blocked", str(exc))
    except sandbox.SandboxError as exc:
        _halt(pid, tid, "review", "blocked", f"sandbox unavailable: {exc}")
    status = pr["status"]
    if status in ("approved", "merged"):
        _set(pid, tid, "review", "done", f"PR #{pr['number']} {status}")
    elif status == "awaiting_approval":
        _halt(pid, tid, "review", "waiting_human", f"PR #{pr['number']} needs a person's approval")
    elif status == "changes_requested":
        _halt(pid, tid, "review", "blocked", f"PR #{pr['number']}: the automatic review asked for changes")
    else:
        _halt(pid, tid, "review", "stopped", f"PR #{pr['number']} is {status}")
    return pr


def _merge(project: ProjectConfig, task: dict, pr: dict) -> None:
    pid, tid = project.id, task["id"]
    if pr["status"] != "merged":
        _set(pid, tid, "merge", "running")
        try:
            pr = review.merge(pid, pr["number"])
        except review.ReviewError as exc:
            conflict = "conflict" in str(exc)
            _halt(pid, tid, "merge", "failed" if conflict else "blocked", str(exc))
    _set(pid, tid, "merge", "done", f"merged {str(pr.get('merged_sha') or '')[:10]}")


def _deploy(project: ProjectConfig, task: dict) -> None:
    pid, tid = project.id, task["id"]
    _set(pid, tid, "deploy", "running")
    try:
        result = deploy.deploy(pid, "staging")
    except deploy.DeployError as exc:
        _halt(pid, tid, "deploy", "blocked", str(exc))
    except sandbox.SandboxError as exc:
        _halt(pid, tid, "deploy", "blocked", f"sandbox unavailable: {exc}")
    if result["status"] in ("deployed", "unchanged"):
        _set(pid, tid, "deploy", "done", f"staging {result['status']}: {result.get('release_id', '')}")
    else:
        _halt(pid, tid, "deploy", "failed", f"deploy {result['status']}; the smoke test failed and staging was rolled back")


def _observe(project: ProjectConfig, task: dict) -> None:
    pid, tid = project.id, task["id"]
    _set(pid, tid, "observe", "running")
    try:
        result = observe.probe(pid, "staging")
    except deploy.DeployError as exc:
        _halt(pid, tid, "observe", "blocked", str(exc))
    if result["status"] == "ok":
        _set(pid, tid, "observe", "done", "integrity check passed")
    else:
        _halt(pid, tid, "observe", "failed", f"probe {result['status']}; a follow-up task was opened")


def advance(project_id: str, task_id: str) -> dict:
    """Walk one task as far as it can go. Safe to call again: finished stages are skipped."""
    project = load_projects()[project_id]
    task = store.get_task(project_id, task_id)
    if task is None:
        raise KeyError(task_id)
    stages = {s["stage"]: s["status"] for s in store.list_stages(project_id) if s["task_id"] == task_id}
    if any(status in ("failed", "stopped") for status in stages.values()):
        return task_view(project_id, task)
    if task.get("duplicate_of"):
        _set(project_id, task_id, "intake", "skipped", f"duplicate of {task['duplicate_of']}")
        return task_view(project_id, task)
    _set(project_id, task_id, "intake", "done", f"{task['source']}, risk {task['risk_tier']}")
    try:
        with telemetry.attribution(project_id, task_id):
            _plan(project, task)
            _code(project, task)
            pr = _review(project, task)
            _merge(project, task, pr)
            _deploy(project, task)
            _observe(project, task)
    except _Stop:
        pass
    except Exception as exc:  # recorded where the page shows it; never hidden
        current = _current_stage(project_id, task_id)
        _set(project_id, task_id, current, "failed", f"{type(exc).__name__}: {str(exc)[:300]}")
    return task_view(project_id, task)


def _current_stage(project_id: str, task_id: str) -> str:
    rows = [s for s in store.list_stages(project_id) if s["task_id"] == task_id and s["status"] == "running"]
    return rows[-1]["stage"] if rows else "intake"


# --- views -------------------------------------------------------------------------------

def task_view(project_id: str, task: dict, stages: list[dict] | None = None) -> dict:
    rows = stages if stages is not None else store.list_stages(project_id)
    mine = {s["stage"]: s for s in rows if s["task_id"] == task["id"]}
    chips = [{
        "stage": name,
        "status": mine[name]["status"] if name in mine else "pending",
        "reason": mine[name]["reason"] if name in mine else "",
        "updated_at": mine[name]["updated_at"] if name in mine else None,
    } for name in STAGES]
    current = next((c for c in chips if c["status"] not in ("done", "skipped", "pending")), None)
    if current is None:
        done = [c for c in chips if c["status"] in ("done", "skipped")]
        current = chips[-1] if len(done) == len(STAGES) else (next((c for c in chips if c["status"] == "pending"), chips[-1]))
    return {
        "task_id": task["id"], "title": task["title"], "source": task["source"],
        "risk_tier": task["risk_tier"], "needs_human": task["needs_human"],
        "stages": chips, "current_stage": current["stage"], "current_status": current["status"],
        "reason": current["reason"],
        "finished": all(c["status"] in ("done", "skipped") for c in chips),
    }


def project_view(project_id: str) -> list[dict]:
    stages = store.list_stages(project_id)
    return [task_view(project_id, t, stages) for t in store.list_tasks(project_id)]


# --- passes and the worker ---------------------------------------------------------------

def _eligible(project_id: str, task: dict, stages: list[dict]) -> bool:
    mine = [s["status"] for s in stages if s["task_id"] == task["id"]]
    if any(s in ("failed", "stopped") for s in mine):
        return False
    if len([s for s in mine if s in ("done", "skipped")]) >= len(STAGES):
        return False
    return not task.get("duplicate_of")


def run_once(project_id: str | None = None, task_id: str | None = None) -> dict:
    """One pass: ingest inboxes, then advance every task that is not finished or ended.

    Raises PipelineBusy if a pass is already running, so passes never overlap.
    """
    if not _run_lock.acquire(blocking=False):
        raise PipelineBusy("a pipeline pass is already running")
    try:
        projects = load_projects()
        ids = [project_id] if project_id else sorted(projects)
        ingested: list[dict] = []
        advanced: list[dict] = []
        for pid in ids:
            project = projects[pid]
            ingested += [{"project_id": pid, **i} for i in ingest_inbox(project)]
            stages = store.list_stages(pid)
            for task in store.list_tasks(pid):
                if task_id and task["id"] != task_id:
                    continue
                if _eligible(pid, task, stages):
                    view = advance(pid, task["id"])
                    advanced.append({"project_id": pid, "task_id": task["id"],
                                     "stage": view["current_stage"], "status": view["current_status"]})
        _worker["passes"] += 1
        _worker["last"] = _now()
        return {"ingested": ingested, "advanced": advanced}
    finally:
        _run_lock.release()


def running() -> bool:
    if _run_lock.acquire(blocking=False):
        _run_lock.release()
        return False
    return True


def worker_status() -> dict:
    thread = _worker["thread"]
    return {
        "autorun": bool(thread and thread.is_alive()),
        "interval_seconds": _worker["interval"],
        "passes": _worker["passes"],
        "last_pass": _worker["last"],
        "pass_running": running(),
    }


def start_worker(interval: float = DEFAULT_INTERVAL) -> dict:
    """Run a pass every `interval` seconds in a background thread. Never starts on import."""
    interval = max(1.0, float(interval))
    if _worker["thread"] and _worker["thread"].is_alive():
        _worker["interval"] = interval
        return worker_status()
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            try:
                run_once()
            except PipelineBusy:
                pass
            except Exception as exc:
                log.add("-", "pipeline", "pipeline_error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            stop.wait(_worker["interval"])

    _worker.update(stop=stop, interval=interval)
    _worker["thread"] = threading.Thread(target=loop, name="factory-pipeline", daemon=True)
    _worker["thread"].start()
    return worker_status()


def stop_worker() -> dict:
    if _worker["stop"]:
        _worker["stop"].set()
    thread = _worker["thread"]
    if thread:
        thread.join(timeout=2)
    _worker["thread"] = None
    return worker_status()
