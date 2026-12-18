"""Housekeeping: force close (cancel) a task, and purge a task that has ended.

close_task   Marks a task cancelled. It stops for good: the pipeline never runs it again, a playbook edit
             cannot revive it, and the task routes answer 409. Its open pull requests are rejected (review
             and merge already refuse a rejected pull request), and its worktree is removed. Its branch stays,
             so the work is never lost. A cancelled task cannot be reopened (v1).

purge_task   Deletes a task that has ended (cancelled, or a step failed or stopped, or finished) and its rows
             in the project's database, and the two checkpoint threads the task owns. It keeps llm_usage rows,
             so cost history stays true. Its local branch factory/<task-id> is deleted; no remote ref is touched.
             Refused while a pipeline pass runs.

`by` on a close is self-declared. The API has no authentication, so it is a label, not a verified identity.
Every change writes a line to the event log.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from factory import checkpoints, pipeline, store, workspace
from factory.config import ProjectConfig
from factory.events import log
from factory.workspace import WorkspaceError

REASON_MAX_CHARS = 500
BY_MAX_CHARS = 80
# Pull requests that are still live. Closing a task rejects them; a merged one is history and is left alone.
LIVE_PR_STATUSES = ("open", "awaiting_approval", "approved", "changes_requested")
TERMINAL_STEP_STATUSES = ("failed", "stopped")
# Only a task id made by intake (uuid4 hex, 12 characters) names a local branch that purge may delete.
TASK_ID_PATTERN = re.compile(r"[0-9a-f]{12}")


class HousekeepingError(Exception):
    """A refused change. `status` is the HTTP status the API answers; the message is safe to show."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(value: str | None, limit: int, field: str) -> str:
    text = (value or "").strip()
    if len(text) > limit:
        raise HousekeepingError(422, f"{field} is longer than {limit} characters")
    return text


def _require_task(project_id: str, task_id: str) -> dict:
    task = store.get_task(project_id, task_id)
    if task is None:
        raise HousekeepingError(404, f"unknown task '{task_id}'")
    return task


def _remove_worktree(project_id: str, task_id: str) -> tuple[bool, str | None]:
    """Remove the task's worktree folder. The branch stays. Returns (removed, error message or None)."""
    if not workspace.worktree_path(project_id, task_id).exists():
        return False, None
    try:
        workspace.remove_worktree(project_id, task_id)
    except WorkspaceError as exc:
        return False, str(exc)[:300]
    return True, None


def _remove_worktree_if_idle(project_id: str, task_id: str) -> tuple[bool, str | None]:
    """Remove the worktree only while no pipeline pass runs, so a running step never loses its folder.

    If a pass runs (or this call is made from inside one), the folder is kept with a reason. Purge removes it later.
    """
    if not pipeline._run_lock.acquire(blocking=False):
        return False, "a pipeline pass is running; the worktree is kept and purge removes it once the task has ended"
    try:
        return _remove_worktree(project_id, task_id)
    finally:
        pipeline._run_lock.release()


def close_task(project: ProjectConfig, task_id: str, reason: str, by: str = "") -> dict:
    pid = project.id
    reason = _text(reason, REASON_MAX_CHARS, "reason")
    if not reason:
        raise HousekeepingError(422, "a reason is required")
    by = _text(by, BY_MAX_CHARS, "by")
    task = _require_task(pid, task_id)
    if task.get("closed_status"):
        raise HousekeepingError(409, "task is already cancelled")
    now = _now()
    if not store.close_task(pid, task_id, reason, by, now):  # the conditional UPDATE lost a race with another close
        raise HousekeepingError(409, "task is already cancelled")
    log.add(pid, task_id, "task_closed", task_id=task_id, by=by, reason=reason[:200])

    rejected: list[int] = []
    for pr in store.list_prs(pid):
        if pr["task_id"] == task_id and pr["status"] in LIVE_PR_STATUSES:
            store.update_pr(pid, pr["number"], status="rejected", updated_at=now)
            rejected.append(pr["number"])
    removed, error = _remove_worktree_if_idle(pid, task_id)
    # The reply is built from this close's own data, not re-read: a purge that lands now must not turn it into a 404.
    closed = {**task, "closed_status": "cancelled", "closed_reason": reason, "closed_by": by, "closed_at": now}
    return {
        "task": pipeline.task_view(pid, closed),
        "pull_requests_rejected": rejected,
        "worktree_removed": removed,
        "worktree_error": error,
    }


def _is_ended(project_id: str, task: dict) -> bool:
    """Cancelled, finished, or with a step that failed or was stopped. A task that is still moving is not ended."""
    view = pipeline.task_view(project_id, task)
    if view["closed"] is not None or view["finished"]:
        return True
    return any(stage["status"] in TERMINAL_STEP_STATUSES for stage in view["stages"])


def _delete_local_branch(project_id: str, task_id: str) -> bool:
    """`git branch -D factory/<task-id>` in this project's repo. Local only. Never touches a remote or data/remotes."""
    if not TASK_ID_PATTERN.fullmatch(task_id):
        return False
    repo = workspace.repo_path(project_id)
    if not (repo / ".git").exists():
        return False
    try:
        workspace._git(["worktree", "prune"], cwd=repo)  # a removed worktree's record must not keep the branch checked out
        workspace._git(["branch", "-D", f"factory/{task_id}"], cwd=repo)
    except WorkspaceError:
        return False
    return True


def purge_task(project: ProjectConfig, task_id: str, confirm: str | None) -> dict:
    pid = project.id
    # The lock is taken first, so no pass can advance the task between the check and the delete.
    # task_view inside the check calls running(), which reads False-or-True without blocking; it never deadlocks.
    if not pipeline._run_lock.acquire(blocking=False):
        raise HousekeepingError(409, "a pipeline pass is running; purge the task when it finishes")
    try:
        task = _require_task(pid, task_id)
        if (confirm or "") != task_id:  # checked on the server: the client must type the exact id
            raise HousekeepingError(422, "confirm must be the task id, exactly")
        if not _is_ended(pid, task):
            raise HousekeepingError(409, "force close it first: only a cancelled, finished, failed or stopped task can be purged")
        return _purge_locked(pid, task_id)
    finally:
        pipeline._run_lock.release()


def _purge_locked(pid: str, task_id: str) -> dict:
    # 1. The project's rows, in one transaction. llm_usage is not touched.
    rows = store.purge_task_rows(pid, task_id, _now())
    # 2. The two checkpoint threads this task owns, by exact id. Other projects' threads are never named here.
    saver = checkpoints.saver()
    threads_deleted = 0
    for thread_id in (f"{pid}:plan:{task_id}", f"{pid}:code:{task_id}"):
        config = {"configurable": {"thread_id": thread_id}}
        if saver.get_tuple(config) is not None:
            threads_deleted += 1
        saver.delete_thread(thread_id)
    # 3. Git: the worktree folder, then the local branch. Failures are reported, not hidden.
    removed, error = _remove_worktree(pid, task_id)
    branch = _delete_local_branch(pid, task_id)
    result = {
        "task_id": task_id,
        "purged": True,
        "rows_deleted": {k: rows[k] for k in ("tasks", "task_stages", "pull_requests", "review_runs")},
        "rows_changed": {k: rows[k] for k in ("observations_unlinked", "inbox_items_dismissed")},
        "checkpoint_threads_deleted": threads_deleted,
        "worktree_removed": removed,
        "branch_deleted": branch,
        "git_error": error,
        "kept": ["llm_usage"],
    }
    log.add(pid, task_id, "task_purged", task_id=task_id, counts=result["rows_deleted"] | result["rows_changed"],
            checkpoint_threads_deleted=threads_deleted, worktree_removed=removed, branch_deleted=branch)
    return result
