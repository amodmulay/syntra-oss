"""GitHub Issues autopilot: a labelled issue runs through the factory without a person approving each one.

Three parts, all off until a project turns `github.autopilot.enabled` on:

  promote   reads open issues that carry the ready label, checks WHO applied that label (the issue events API),
            and approves only those whose labeler is on the allowlist. It uses github_issues.approve(), so intake,
            screening, risk scoring and duplicate checks still run. It never approves a plan, a pull request or a
            deploy; those gates stay with a person.
  guard     a code check on the real change: a protected path, or too many files, sends the task to a person.
  report    writes the task's state back to the issue as a label and a fixed comment. Needs the write token.
            A failed write is logged and never stops the pipeline.

Agent text and issue text never reach a comment; the comments are fixed sentences.
"""

from __future__ import annotations

import fnmatch
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from factory import github_issues, store, workspace
from factory.config import ProjectConfig
from factory.events import log
from factory.github_api import token_for, write_token_for

APPROVAL_PREFIX = "autopilot:"
STATUS_LABELS = {"running": "factory:running", "needs-human": "factory:needs-human", "local-done": "factory:local-done"}
COMMENTS = {
    "running": "The factory has picked up this issue and is working on it.",
    "needs-human": "The factory needs a person to look at this task. The details are in the factory room.",
    "local-done": ("The factory finished this task in its own workspace. Opening a GitHub pull request is not "
                   "enabled yet, so nothing was pushed to this repository and this issue stays open."),
}
NEEDS_HUMAN_STATUSES = {"waiting_human", "blocked", "failed", "stopped"}
EVENT_PAGES = 10
_last_promote: dict[str, float] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _api(path: str) -> str:
    return f"{github_issues.API_HOST}{path}"


def _headers() -> dict[str, str]:
    return {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "syntra-oss-autopilot"}


# --- who applied the label --------------------------------------------------------------------------------------

def labeler_of(repo: str, number: int, label: str, token: str | None) -> str | None:
    """The login that applied `label` last, if it is still on the issue. None when unknown (fail closed)."""
    wanted = label.lower()
    current: str | None = None
    for page in range(1, EVENT_PAGES + 1):
        url = _api(f"/repos/{urllib.parse.quote(repo, safe='/')}/issues/{number}/events?per_page=100&page={page}")
        status, _, body = github_issues._fetch(url, _headers(), token)
        if status != 200:
            return None
        try:
            events = json.loads(body or b"[]")
        except ValueError:
            return None
        if not isinstance(events, list):
            return None
        for event in events:
            if not isinstance(event, dict) or str((event.get("label") or {}).get("name", "")).lower() != wanted:
                continue
            if event.get("event") == "labeled":
                current = str((event.get("actor") or {}).get("login") or "") or None
            elif event.get("event") == "unlabeled":
                current = None
        if len(events) < 100:
            return current
    return None  # more than EVENT_PAGES pages: too long to trust


# --- promotion --------------------------------------------------------------------------------------------------

def _open_autopilot_tasks(project_id: str) -> int:
    stages = store.list_stages(project_id)
    count = 0
    for item in store.inbox_list(project_id, "approved"):
        if not item["comment"].startswith(APPROVAL_PREFIX) or not item["task_id"]:
            continue
        task = store.get_task(project_id, item["task_id"])
        if task is None or task.get("closed_status") or task.get("duplicate_of"):
            continue
        rows = [s for s in stages if s["task_id"] == task["id"]]
        if not rows or any(s["status"] in ("running", "waiting_human", "blocked") for s in rows):
            count += 1
    return count


def promote(project: ProjectConfig) -> dict:
    """Approve the ready-labelled issues whose labeler is on the allowlist. Returns a summary; raises nothing about one issue."""
    config = project.github
    summary = {"enabled": bool(config and config.autopilot.enabled), "fetched": 0, "approved": 0, "skipped": {}}
    if not summary["enabled"]:
        return summary
    auto = config.autopilot
    skipped = summary["skipped"]

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    token = token_for(project.id)
    if not token:
        skip("no_read_token")
        return summary
    status, headers, body = github_issues._fetch(github_issues.issues_url(config.repo, [auto.ready_label]), _headers(), token)
    if status != 200:
        raise github_issues.ConnectorError(github_issues._safe_http_error(status, headers))
    try:
        issues = json.loads(body or b"[]")
    except ValueError:
        raise github_issues.ConnectorError("GitHub sent a response that is not JSON") from None
    if not isinstance(issues, list):
        raise github_issues.ConnectorError("GitHub sent an unexpected response")
    allowed = {name.lower() for name in auto.allowed_labelers}
    open_now = _open_autopilot_tasks(project.id)
    for issue in issues:
        if not isinstance(issue, dict) or "pull_request" in issue:
            continue
        number, title = issue.get("number"), str(issue.get("title") or "").strip()
        if not isinstance(number, int) or not title or not github_issues._has_label(issue, [auto.ready_label]):
            continue
        summary["fetched"] += 1
        external_id = f"{config.repo}#{number}"
        fields = {"title": title[:github_issues.MAX_TITLE_CHARS], "body": str(issue.get("body") or "")[:github_issues.MAX_BODY_CHARS],
                  "labels": github_issues._label_names(issue)}
        item = store.inbox_find(project.id, github_issues.CONNECTOR, external_id)
        if item is None:
            store.inbox_insert(project.id, {"connector": github_issues.CONNECTOR, "external_id": external_id, "number": number,
                                            "url": str(issue.get("html_url") or ""), "fetched_at": _now(), **fields})
            item = store.inbox_find(project.id, github_issues.CONNECTOR, external_id)
        if item is None or item["status"] != "pending":
            skip("already_decided")  # approved, rejected or dismissed: a second trigger does nothing
            continue
        store.inbox_refresh(project.id, item["id"], **fields)  # it may have been pulled before it was edited or labelled
        if not allowed:
            skip("empty_allowlist")
            continue
        login = labeler_of(config.repo, number, auto.ready_label, token)
        if login is None or login.lower() not in allowed:
            skip("labeler_not_allowed")
            log.add(project.id, "autopilot", "autopilot_decision", decision="skipped", item_id=item["id"], reason="labeler_not_allowed")
            continue
        if open_now >= auto.max_open_tasks:
            skip("too_many_open_tasks")
            continue
        try:
            github_issues.approve(project, item["id"], f"{APPROVAL_PREFIX} the ready label was applied by {login}")
        except github_issues.InboxError:
            skip("already_decided")
            continue
        open_now += 1
        summary["approved"] += 1
        log.add(project.id, "autopilot", "autopilot_decision", decision="approved", item_id=item["id"], labeler=login)
    return summary


def due(project_id: str, seconds: float = 60.0) -> bool:
    import time
    now = time.monotonic()
    if now - _last_promote.get(project_id, -1e9) < seconds:
        return False
    _last_promote[project_id] = now
    return True


# --- guardrails in code -----------------------------------------------------------------------------------------

def is_autopilot_task(project_id: str, task_id: str) -> dict | None:
    item = store.inbox_for_task(project_id, task_id)
    return item if item and item["comment"].startswith(APPROVAL_PREFIX) else None


def protected_hit(paths: list[str], patterns: list[str]) -> str | None:
    """The first path that matches a pattern. A pattern applies at any depth, and '*' matches across folders."""
    for path in paths:
        lowered = path.replace("\\", "/").lower()
        for pattern in patterns:
            p = pattern.lower()
            if fnmatch.fnmatchcase(lowered, p) or fnmatch.fnmatchcase(lowered, "*/" + p):
                return path
    return None


def guard(project: ProjectConfig, task_id: str) -> str | None:
    """A reason this autopilot task must go to a person, or None. Checks the committed change itself. Fails closed."""
    if not project.github or not is_autopilot_task(project.id, task_id):
        return None
    auto = project.github.autopilot
    try:
        out = workspace._git(["show", "--name-only", "--pretty=format:", "HEAD"], cwd=workspace.worktree_path(project.id, task_id))
    except Exception:
        return "the change could not be inspected for protected paths"
    paths = [line.strip() for line in out.splitlines() if line.strip()]
    hit = protected_hit(paths, auto.protected_paths)
    if hit:
        return f"the change touches a protected path ({hit})"
    if len(paths) > auto.max_files:
        return f"the change touches {len(paths)} files, over the limit of {auto.max_files}"
    return None


# --- status back to the issue -----------------------------------------------------------------------------------

def _send(method: str, url: str, token: str, payload: dict | None) -> int:
    """The one place that writes to GitHub. Tests replace this function."""
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={**_headers(), "Content-Type": "application/json"})
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=github_issues.TIMEOUT_SECONDS) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def _state_path(project_id: str):
    return store.data_dir() / "autopilot" / f"{project_id}.json"


def _load_state(project_id: str) -> dict:
    try:
        return json.loads(_state_path(project_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(project_id: str, state: dict) -> None:
    path = _state_path(project_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")


def state_for(stage_status: str) -> str | None:
    if stage_status == "running":
        return "running"
    if stage_status in NEEDS_HUMAN_STATUSES:
        return "needs-human"
    return None


def report_for(project_id: str, task_id: str, state: str | None) -> None:
    """report(), for a caller that has only the project id. Never raises."""
    if state is None:
        return
    try:
        from factory.config import load_projects
        project = load_projects().get(project_id)
        if project is not None:
            report(project, task_id, state)
    except Exception:
        pass


def report(project: ProjectConfig, task_id: str, state: str | None) -> None:
    """Move the issue's status label and post one fixed comment when the state changes. Never raises."""
    try:
        if state is None or not project.github or not project.github.autopilot.enabled or not project.github.autopilot.write_back:
            return
        item = is_autopilot_task(project.id, task_id)
        token = write_token_for(project.id)
        if item is None or token is None:
            return
        done = _load_state(project.id)
        if done.get(task_id) == state:
            return  # post only on change
        base = _api(f"/repos/{urllib.parse.quote(project.github.repo, safe='/')}/issues/{item['number']}")
        for other, name in STATUS_LABELS.items():
            if other != state:
                _send("DELETE", f"{base}/labels/{urllib.parse.quote(name, safe='')}", token, None)  # 404 (not set) is fine
        ok = _send("POST", f"{base}/labels", token, {"labels": [STATUS_LABELS[state]]}) < 300
        ok = ok and _send("POST", f"{base}/comments", token, {"body": COMMENTS[state]}) < 300
        if ok:
            done[task_id] = state
            _save_state(project.id, done)
        else:
            log.add(project.id, task_id, "autopilot_error", error="GitHub refused the status update")
    except Exception:
        log.add(project.id, task_id, "autopilot_error", error="the status update to GitHub failed")
