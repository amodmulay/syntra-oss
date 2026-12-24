"""The automated pipeline: every task, from intake to an observed release.

  intake -> plan -> code -> review -> merge -> deploy -> observe   (the default playbook)

The order is not in this file. Each project follows a playbook (factory/playbook.py; YAML in
config/playbooks/default.yaml or projects/<id>/playbook.yaml) that names the steps, the agent
each one directs and the handoffs. This module is the execution engine: it walks the playbook
and runs each step's action. A playbook can reorder or route steps but cannot add an action or
remove a gate, which live inside the actions.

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
{"title", "body"}. Ingested files move to processed/, and unreadable ones to rejected/. A project that
configures the GitHub pull connector (factory/github_issues.py) is polled at the start of each pass, at
most once a minute, when its mode is `issues` (a `git_only` project is never polled). The poll only fills that project's issue inbox; an issue becomes a task only after a
person approves it, so the pass never sees an unapproved issue. Its errors are logged as `connector_error`
and never stop the pass.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from factory import agent as agent_mod
from factory import code_phase, coder, deploy, github_autopilot, github_issues, llm, observe, review, sandbox, store, telemetry, workspace
from factory import plan as plan_mod
from factory import playbook as playbook_mod
from factory.config import ProjectConfig, load_projects
from factory.events import log
from factory.intake import MAX_BODY_CHARS, intake_task

# The stages of the default playbook (config/playbooks/default.yaml). A project's own playbook
# may name its steps differently; the views below read the playbook, not this tuple.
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


def _set(project_id: str, task_id: str, stage: str, status: str, reason: str = "", action: str | None = None) -> None:
    store.set_stage(project_id, task_id, stage, status, reason[:500], _now(), action)
    log.add(project_id, task_id, "pipeline", stage=stage, status=status, task_id=task_id, reason=reason[:200])
    github_autopilot.report_for(project_id, task_id, github_autopilot.state_for(status))  # never raises


class _Stop(Exception):
    """Ends the walk for this task, after the stage was recorded."""


def _halt(project_id: str, task_id: str, stage: str, status: str, reason: str, action: str | None = None) -> None:
    _set(project_id, task_id, stage, status, reason, action)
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
# Each handler runs one action for one playbook step. `step.id` is the stage name the dashboard
# shows, so a playbook can rename its steps. `ctx` carries what a step hands to a later one.

def _intake(project: ProjectConfig, task: dict, step: playbook_mod.Step, ctx: dict) -> None:
    pid, tid = project.id, task["id"]
    if task.get("duplicate_of"):
        _halt(pid, tid, step.id, "skipped", f"duplicate of {task['duplicate_of']}", action=step.action)
    _set(pid, tid, step.id, "done", f"{task['source']}, risk {task['risk_tier']}", action=step.action)


def _plan(project: ProjectConfig, task: dict, step: playbook_mod.Step, ctx: dict) -> None:
    pid, tid, sid = project.id, task["id"], step.id
    view = plan_mod.plan_view(pid, tid)
    if view["status"] == "not_started":
        _set(pid, tid, sid, "running", action=step.action)
        view = plan_mod.start_plan(pid, task, project.risk_policy.human_approval_from)
    status = view["status"]
    if status in ("ready", "approved"):
        _set(pid, tid, sid, "done", f"plan {status}", action=step.action)
    elif status == "needs_answers":
        _halt(pid, tid, sid, "waiting_human", "the analyst needs answers to its questions", action=step.action)
    elif status == "needs_approval":
        _halt(pid, tid, sid, "waiting_human", f"risk tier {view['risk_tier']} needs a person to approve the plan", action=step.action)
    elif status == "rejected":
        _halt(pid, tid, sid, "stopped", "the plan was rejected", action=step.action)
    else:
        _halt(pid, tid, sid, "blocked", f"plan status '{status}'", action=step.action)


def _code(project: ProjectConfig, task: dict, step: playbook_mod.Step, ctx: dict) -> None:
    pid, tid, sid = project.id, task["id"], step.id
    view = code_phase.code_view(pid, tid)
    if view["status"] == "not_started":
        _set(pid, tid, sid, "running", action=step.action)
        requirements = plan_mod.plan_view(pid, tid)["requirements"]
        try:
            changes, run = coder.propose_changes(pid, task, requirements)
        except llm.ModelUnavailable as exc:
            _halt(pid, tid, sid, "blocked", f"no model is ready: {exc}", action=step.action)
        except coder.CoderError as exc:
            _halt(pid, tid, sid, "failed", str(exc), action=step.action)
        try:
            view = code_phase.start_code(pid, tid, changes)
        except sandbox.SandboxError as exc:
            _halt(pid, tid, sid, "blocked", f"sandbox unavailable: {exc}", action=step.action)
    if view["status"] == "committed":
        reason = github_autopilot.guard(project, tid)  # an autopilot task that touches a protected path goes to a person
        if reason:
            _halt(pid, tid, sid, "waiting_human", reason, action=step.action)
        _set(pid, tid, sid, "done", f"committed {str(view.get('commit') or '')[:10]}", action=step.action)
    elif view["status"] == "needs_fix":
        _halt(pid, tid, sid, "waiting_human", "tests still fail after the automatic fixes; a person must fix the code", action=step.action)
    else:
        _halt(pid, tid, sid, "blocked", f"code status '{view['status']}'", action=step.action)


def _pr_for(project_id: str, task_id: str) -> dict | None:
    mine = [p for p in review.list_prs(project_id) if p["task_id"] == task_id]
    return mine[-1] if mine else None


def _review(project: ProjectConfig, task: dict, step: playbook_mod.Step, ctx: dict) -> None:
    pid, tid, sid = project.id, task["id"], step.id
    pr = _pr_for(pid, tid)
    try:
        if pr is None:
            _set(pid, tid, sid, "running", action=step.action)
            pr = review.open_pr(pid, tid)
        elif pr["status"] == "changes_requested":
            pr = review.review(pid, pr["number"])  # the person may have fixed it since
    except review.ReviewError as exc:
        _halt(pid, tid, sid, "blocked", str(exc), action=step.action)
    except sandbox.SandboxError as exc:
        _halt(pid, tid, sid, "blocked", f"sandbox unavailable: {exc}", action=step.action)
    status = pr["status"]
    if status in ("approved", "merged"):
        _set(pid, tid, sid, "done", f"PR #{pr['number']} {status}", action=step.action)
    elif status == "awaiting_approval":
        _halt(pid, tid, sid, "waiting_human", f"PR #{pr['number']} needs a person's approval", action=step.action)
    elif status == "changes_requested":
        _halt(pid, tid, sid, "blocked", f"PR #{pr['number']}: the automatic review asked for changes", action=step.action)
    else:
        _halt(pid, tid, sid, "stopped", f"PR #{pr['number']} is {status}", action=step.action)


def _merge(project: ProjectConfig, task: dict, step: playbook_mod.Step, ctx: dict) -> None:
    pid, tid, sid = project.id, task["id"], step.id
    pr = _pr_for(pid, tid)
    if pr is None:
        _halt(pid, tid, sid, "blocked", "no pull request to merge", action=step.action)
    if pr["status"] != "merged":
        reason = github_autopilot.guard(project, tid)  # checked again before the merge
        if reason:
            _halt(pid, tid, sid, "waiting_human", reason, action=step.action)
        _set(pid, tid, sid, "running", action=step.action)
        try:
            pr = review.merge(pid, pr["number"])  # refuses a pull request that is not approved
        except review.ReviewError as exc:
            conflict = "conflict" in str(exc)
            _halt(pid, tid, sid, "failed" if conflict else "blocked", str(exc), action=step.action)
    _set(pid, tid, sid, "done", f"merged {str(pr.get('merged_sha') or '')[:10]}", action=step.action)


def _deploy(project: ProjectConfig, task: dict, step: playbook_mod.Step, ctx: dict) -> None:
    pid, tid, sid = project.id, task["id"], step.id
    _set(pid, tid, sid, "running", action=step.action)
    try:
        result = deploy.deploy(pid, "staging")
    except deploy.DeployError as exc:
        _halt(pid, tid, sid, "blocked", str(exc), action=step.action)
    except sandbox.SandboxError as exc:
        _halt(pid, tid, sid, "blocked", f"sandbox unavailable: {exc}", action=step.action)
    if result["status"] in ("deployed", "unchanged"):
        _set(pid, tid, sid, "done", f"staging {result['status']}: {result.get('release_id', '')}", action=step.action)
    else:
        _halt(pid, tid, sid, "failed", f"deploy {result['status']}; the smoke test failed and staging was rolled back", action=step.action)


def _observe(project: ProjectConfig, task: dict, step: playbook_mod.Step, ctx: dict) -> None:
    pid, tid, sid = project.id, task["id"], step.id
    _set(pid, tid, sid, "running", action=step.action)
    try:
        result = observe.probe(pid, "staging")
    except deploy.DeployError as exc:
        _halt(pid, tid, sid, "blocked", str(exc), action=step.action)
    if result["status"] == "ok":
        _set(pid, tid, sid, "done", "integrity check passed", action=step.action)
    else:
        _halt(pid, tid, sid, "failed", f"probe {result['status']}; a follow-up task was opened", action=step.action)


# The actions a playbook can name. Adding one means adding code here and in playbook.ACTIONS.
HANDLERS = {"intake": _intake, "plan": _plan, "code": _code, "review": _review,
            "merge": _merge, "deploy": _deploy, "observe": _observe}


def _task_rows(project_id: str, task_id: str, step_ids: set[str]) -> dict[str, dict]:
    """This task's stage rows for the playbook's current step ids. Rows for ids the playbook no longer has are ignored."""
    return {s["stage"]: s for s in store.list_stages(project_id) if s["task_id"] == task_id and s["stage"] in step_ids}


def _done(rows: dict[str, dict], step: playbook_mod.Step) -> bool:
    """A step is done only if its row has the same id AND the same action. A row left by an edit that gave
    the id another action, or a row written before the action column existed, is not trusted: the step re-runs."""
    row = rows.get(step.id)
    return row is not None and row["status"] == "done" and row["action"] == step.action


def _view(project_id: str, task: dict, ran: list[str]) -> dict:
    fresh = store.get_task(project_id, task["id"]) or task  # a close made during the walk must show in the view
    view = task_view(project_id, fresh)
    view["ran"] = ran
    return view


def advance(project_id: str, task_id: str, max_steps: int | None = None) -> dict:
    """Walk one task through its project's playbook as far as it can go.

    The playbook is read afresh on every call, so a saved edit applies to the next step. A step is
    passed over only if its recorded row is done with the same id and action (see `_done`). With
    `max_steps` the walk stops after running that many steps (1 = one step at a time); a limited walk
    never marks the rest skipped. Steps the task's path never reaches (a routed playbook) are recorded as
    skipped once the walk reaches the end. A duplicate task runs nothing; its intake is recorded skipped once.
    """
    project = load_projects()[project_id]
    task = store.get_task(project_id, task_id)
    if task is None:
        raise KeyError(task_id)
    if task.get("closed_status"):  # cancelled: nothing runs, and a playbook edit cannot revive it
        return _view(project_id, task, [])
    book, _ = playbook_mod.load_for(project_id)
    rows = _task_rows(project_id, task_id, set(book.step_ids()))
    if task.get("duplicate_of"):
        first = book.steps[0]
        if first.id not in rows:
            _set(project_id, task_id, first.id, "skipped", f"duplicate of {task['duplicate_of']}", first.action)
        return _view(project_id, task, [])
    if any(r["status"] in ("failed", "stopped") for r in rows.values()):
        return _view(project_id, task, [])
    ctx: dict = {}
    ran: list[str] = []
    try:
        with telemetry.attribution(project_id, task_id):
            step_id, visited = book.steps[0].id, []
            while step_id != playbook_mod.END:
                step = book.step(step_id)
                visited.append(step_id)
                if not _done(rows, step):
                    if max_steps is not None and len(ran) >= max_steps:
                        break
                    # Re-read before each handler: a close during the previous step stops the walk here.
                    # A step that is already running finishes; nothing new starts.
                    if store.is_closed(project_id, task_id):
                        break
                    ran.append(step_id)
                    with agent_mod.tier_override(step.model_tier):  # the step's tier, or each agent's own
                        HANDLERS[step.action](project, task, step, ctx)
                step_id = book.next_step(step, task["risk_tier"])
            else:
                for sid in book.step_ids():
                    if sid not in visited:
                        _set(project_id, task_id, sid, "skipped",
                             "this task's path through the playbook does not use it", book.step(sid).action)
                github_autopilot.report(project, task_id, "local-done")
    except _Stop:
        pass
    except Exception as exc:  # recorded where the page shows it; never hidden
        current = _current_stage(project_id, task_id)
        action = book.step(current).action if current in book.step_ids() else None
        _set(project_id, task_id, current, "failed", f"{type(exc).__name__}: {str(exc)[:300]}", action)
    return _view(project_id, task, ran)


def step_task(project_id: str, task_id: str) -> dict:
    """Run exactly one playbook step for one task. Raises PipelineBusy if a pass is running.

    A duplicate or cancelled task runs nothing: it returns its view with `ran` empty.
    """
    if not _run_lock.acquire(blocking=False):
        raise PipelineBusy("a pipeline pass is already running")
    try:
        task = store.get_task(project_id, task_id)
        if task is not None and (task.get("duplicate_of") or task.get("closed_status")):
            return _view(project_id, task, [])
        return advance(project_id, task_id, max_steps=1)
    finally:
        _run_lock.release()


def _current_stage(project_id: str, task_id: str) -> str:
    rows = [s for s in store.list_stages(project_id) if s["task_id"] == task_id and s["status"] == "running"]
    return rows[-1]["stage"] if rows else "intake"


# --- views -------------------------------------------------------------------------------

def _step_ids(project_id: str) -> tuple[list[str], dict[str, str], str, str | None]:
    """The project's step ids and their actions, the playbook's name, and an error if its playbook is broken."""
    try:
        book, _ = playbook_mod.load_for(project_id)
        return book.step_ids(), {s.id: s.action for s in book.steps}, book.name, None
    except playbook_mod.PlaybookError as exc:
        return list(STAGES), {s: s for s in STAGES}, "default", str(exc)


def task_view(project_id: str, task: dict, stages: list[dict] | None = None, busy: bool | None = None) -> dict:
    """One task's view. `busy` is whether a pass is running; a caller that views many tasks passes it once."""
    rows = stages if stages is not None else store.list_stages(project_id)
    step_ids, actions, book_name, book_error = _step_ids(project_id)
    mine = {s["stage"]: s for s in rows if s["task_id"] == task["id"]}
    chips = []
    for name in step_ids:
        row = mine.get(name)
        # A row whose action differs from the step's is a record of an earlier step that had this id.
        if row is not None and row.get("action") not in (None, actions[name]):
            row = None
        chips.append({
            "stage": name,
            "status": row["status"] if row else "pending",
            "reason": row["reason"] if row else "",
            "updated_at": row["updated_at"] if row else None,
        })
    current = next((c for c in chips if c["status"] not in ("done", "skipped", "pending")), None)
    if current is None:
        done = [c for c in chips if c["status"] in ("done", "skipped")]
        current = chips[-1] if len(done) == len(step_ids) else (next((c for c in chips if c["status"] == "pending"), chips[-1]))
    closed = None
    if task.get("closed_status"):
        closed = {"status": task["closed_status"], "reason": task.get("closed_reason") or "",
                  "by": task.get("closed_by") or "", "at": task.get("closed_at")}
    status = "cancelled" if closed else current["status"]
    # stale: a step is marked running but no pass is running, so it was left behind (for example by a crash).
    stale = status == "running" and not (running() if busy is None else busy)
    return {
        "task_id": task["id"], "title": task["title"], "source": task["source"],
        "risk_tier": task["risk_tier"], "needs_human": task["needs_human"],
        "playbook": book_name, "playbook_error": book_error,
        "stages": chips, "current_stage": current["stage"], "current_status": status,
        "reason": current["reason"],
        "finished": True if closed else all(c["status"] in ("done", "skipped") for c in chips),
        "closed": closed,
        "stale": stale,
    }


def project_view(project_id: str) -> list[dict]:
    stages = store.list_stages(project_id)
    busy = running()  # asked once for the whole list, not once per task
    return [task_view(project_id, t, stages, busy) for t in store.list_tasks(project_id)]


# --- passes and the worker ---------------------------------------------------------------

def _eligible(task: dict, stages: list[dict], book: playbook_mod.Playbook) -> bool:
    """A task is worth a pass if it is not a duplicate or cancelled, has no failed or stopped step, and has a step left to settle."""
    if task.get("duplicate_of") or task.get("closed_status"):
        return False
    ids = set(book.step_ids())
    rows = {s["stage"]: s for s in stages if s["task_id"] == task["id"] and s["stage"] in ids}
    if any(r["status"] in ("failed", "stopped") for r in rows.values()):
        return False
    settled = sum(1 for step in book.steps
                  if step.id in rows and rows[step.id]["status"] in ("done", "skipped")
                  and rows[step.id]["action"] == step.action)
    return settled < len(book.steps)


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
            # The GitHub pull connector fills the issue inbox only (never approves). Issues-mode projects, once a minute.
            if project.github and project.github.mode == "issues" and github_issues.due(pid):
                try:
                    github_issues.sync(project)
                except github_issues.ConnectorError as exc:
                    log.add(pid, "connector", "connector_error", connector="github", error=str(exc)[:200])
                except Exception:  # never let a connector bug stop the pass; the message is fixed, not the exception text
                    log.add(pid, "connector", "connector_error", connector="github",
                            error="unexpected error during the GitHub read")
            if project.github and project.github.autopilot.enabled and github_autopilot.due(pid):
                try:
                    github_autopilot.promote(project)
                except Exception:  # fixed message: an autopilot bug or a GitHub error never stops the pass
                    log.add(pid, "autopilot", "autopilot_error", error="the autopilot read of GitHub failed")
            ingested += [{"project_id": pid, **i} for i in ingest_inbox(project)]
            try:
                book = playbook_mod.load_for(pid)[0]
            except playbook_mod.PlaybookError as exc:
                log.add(pid, "pipeline", "pipeline_error", error=f"playbook: {str(exc)[:200]}")
                continue
            stages = store.list_stages(pid)
            for task in store.list_tasks(pid):
                if task_id and task["id"] != task_id:
                    continue
                if _eligible(task, stages, book):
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
