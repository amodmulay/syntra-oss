"""Stage 5: review, pull requests and merge, against a LOCAL bare remote.

Flow for one committed task:

  open_pr    push the task branch to the local remote, record a PR (status "open"), review it
  review     re-check the branch: size limits, path rules, and the tests in the sandbox
               -> changes_requested   a check failed; a person must start a new change
               -> awaiting_approval   checks passed, and the task's risk needs a human
               -> approved            checks passed, and no human is needed
  decide     a person approves or rejects a PR in awaiting_approval
  merge      only an approved PR, and only the commit that was reviewed, merges into main

The remote is a bare repository under data/remotes/. It is never a real host. A remote
URL that does not point inside the data folder is refused, so nothing can be pushed
to a real remote from here.

This is a state machine, not a LangGraph graph. Its state lives in SQLite
(pull_requests), so it survives a restart the same way paused graphs do.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from factory import sandbox, store, workspace
from factory.workspace import WorkspaceError

MAX_FILES = 10
MAX_LINES = 500
REMOTE_NAME = "origin"
MAIN = "main"


class ReviewError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def remote_path(project_id: str) -> Path:
    return store.data_dir() / "remotes" / f"{project_id}.git"


def _is_inside_data_dir(path: Path) -> bool:
    return path.resolve().is_relative_to(store.data_dir().resolve())


def ensure_remote(project_id: str) -> Path:
    """Create the local bare remote once, and point origin at it. Refuse anything else."""
    repo = workspace.ensure_repo(project_id)
    bare = remote_path(project_id)
    if not (bare / "HEAD").exists():
        bare.parent.mkdir(parents=True, exist_ok=True)
        workspace._git(["init", "--bare", "-q", "-b", MAIN, str(bare)], cwd=bare.parent)

    try:
        current = workspace._git(["remote", "get-url", REMOTE_NAME], cwd=repo)
    except WorkspaceError:
        current = None
    if current is None:
        workspace._git(["remote", "add", REMOTE_NAME, str(bare.resolve())], cwd=repo)
    elif Path(current).resolve() != bare.resolve():
        raise ReviewError(f"origin points at '{current}', not the local remote; refusing", 500)

    if not _is_inside_data_dir(Path(workspace._git(["remote", "get-url", REMOTE_NAME], cwd=repo))):
        raise ReviewError("remote is outside the data folder; refusing", 500)
    return bare


def _push(project_id: str, ref: str) -> None:
    workspace._git(["push", "-q", REMOTE_NAME, ref], cwd=workspace.repo_path(project_id))


def _path_ok(path: str) -> bool:
    try:
        workspace.check_relative(path)
        return True
    except WorkspaceError:
        return False


def diff_stats(project_id: str, branch: str) -> list[tuple[int, int, str]]:
    out = workspace._git(["diff", "--numstat", f"{MAIN}...{branch}"], cwd=workspace.repo_path(project_id))
    rows: list[tuple[int, int, str]] = []
    for line in out.splitlines():
        added, deleted, path = line.split("\t", 2)
        rows.append((0 if added == "-" else int(added), 0 if deleted == "-" else int(deleted), path))
    return rows


def _pr_view(project_id: str, number: int) -> dict:
    pr = store.get_pr(project_id, number)
    if pr is None:
        raise ReviewError(f"unknown pull request {number}", 404)
    return pr


def open_pr(project_id: str, task_id: str) -> dict:
    task = store.get_task(project_id, task_id)
    if task is None:
        raise ReviewError(f"unknown task '{task_id}'", 404)
    branch = f"factory/{task_id}"
    repo = workspace.repo_path(project_id)
    ensure_remote(project_id)
    try:
        workspace._git(["rev-parse", "--verify", branch], cwd=repo)
    except WorkspaceError as exc:
        raise ReviewError("the task has no branch yet; run its code first", 409) from exc

    _push(project_id, MAIN)
    _push(project_id, branch)
    now = _now()
    number = store.insert_pr(
        project_id,
        {
            "task_id": task_id,
            "branch": branch,
            "title": task["title"],
            "status": "open",
            "head_sha": None,
            "review": {},
            "merged_sha": None,
            "created_at": now,
            "updated_at": now,
        },
    )
    return review(project_id, number)


def review(project_id: str, number: int) -> dict:
    pr = _pr_view(project_id, number)
    if pr["status"] in ("merged", "rejected"):
        raise ReviewError(f"pull request is {pr['status']}; nothing to review", 409)
    task = store.get_task(project_id, pr["task_id"])
    repo = workspace.repo_path(project_id)
    head = workspace._git(["rev-parse", pr["branch"]], cwd=repo)

    checks: list[dict] = []
    stats = diff_stats(project_id, pr["branch"])
    files = len(stats)
    lines = sum(added + deleted for added, deleted, _ in stats)
    checks.append({
        "name": "size",
        "ok": 0 < files <= MAX_FILES and lines <= MAX_LINES,
        "detail": f"{files} files, {lines} lines changed (limit {MAX_FILES} files, {MAX_LINES} lines)"
        if files else "no changes against main",
    })
    bad = [path for _, _, path in stats if not _path_ok(path)]
    checks.append({
        "name": "paths",
        "ok": not bad,
        "detail": "all paths allowed" if not bad else f"refused: {', '.join(bad)}",
    })
    worktree = workspace.worktree_path(project_id, pr["task_id"])
    passed, output = sandbox.run_tests(worktree)
    checks.append({
        "name": "tests",
        "ok": passed,
        "detail": "passed in the sandbox" if passed else output,
    })

    ok = all(c["ok"] for c in checks)
    if not ok:
        status = "changes_requested"
    elif task and task["needs_human"]:
        status = "awaiting_approval"
    else:
        status = "approved"
    # Conditional: a task cancelled during the checks above keeps its rejected pull request (see _cancelled).
    written = store.update_pr_if_open(
        project_id,
        number,
        status=status,
        head_sha=head,
        review={"checks": checks, "passed": ok, "reviewed_at": _now()},
        updated_at=_now(),
    )
    if not written:
        raise _cancelled()
    return _pr_view(project_id, number)


def _cancelled() -> ReviewError:
    return ReviewError("the task was cancelled; its pull request stays rejected", 409)


def decide(project_id: str, number: int, decision: str) -> dict:
    pr = _pr_view(project_id, number)
    if pr["status"] != "awaiting_approval":
        raise ReviewError(f"pull request is '{pr['status']}'; only awaiting_approval takes a decision")
    status = "approved" if decision == "approve" else "rejected"
    if not store.update_pr_if_open(project_id, number, status=status, updated_at=_now()):
        raise _cancelled()
    return _pr_view(project_id, number)


def merge(project_id: str, number: int) -> dict:
    pr = _pr_view(project_id, number)
    if pr["status"] != "approved":
        raise ReviewError(f"pull request is '{pr['status']}'; it must be approved to merge")
    repo = workspace.repo_path(project_id)
    if workspace._git(["rev-parse", pr["branch"]], cwd=repo) != pr["head_sha"]:
        raise ReviewError("the branch changed after review; review it again")
    if workspace._git(["status", "--porcelain"], cwd=repo):
        raise ReviewError("main has uncommitted changes; refusing to merge")
    # Checked again right before the merge: a task cancelled after the route's check must not merge.
    if store.is_closed(project_id, pr["task_id"]):
        raise _cancelled()

    try:
        workspace._git(["merge", "--no-ff", "-m", f"Merge {pr['branch']}: {pr['title']}", pr["branch"]], cwd=repo)
    except WorkspaceError as exc:
        try:
            workspace._git(["merge", "--abort"], cwd=repo)
        except WorkspaceError:
            pass
        store.update_pr(project_id, number, status="conflict", updated_at=_now())
        raise ReviewError("merge conflict; left for a person to resolve") from exc

    merged_sha = workspace._git(["rev-parse", "HEAD"], cwd=repo)
    _push(project_id, MAIN)
    store.update_pr(project_id, number, status="merged", merged_sha=merged_sha, updated_at=_now())
    return _pr_view(project_id, number)


def list_prs(project_id: str) -> list[dict]:
    return store.list_prs(project_id)


def get_pr(project_id: str, number: int) -> dict:
    return _pr_view(project_id, number)

