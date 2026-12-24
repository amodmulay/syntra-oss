"""GitHub Issues pull connector: read open issues from a repo into a per-project approval inbox.

This is the polling counterpart of the GitHub webhook in factory/adapters.py. It needs no webhook
and no inbound network access. It is read-only: it never comments on, labels or closes an issue.

Flow:
  1. sync() reads open issues and stores each new labelled issue as a *pending* row in the project's
     issue_inbox. It never creates a task.
  2. A person approves (optionally with a note) or rejects each pending row, through the API. A person can
     also dismiss a row (a tombstone that sync never re-adds) and forget a dismissed one (see dismiss() below).
  3. approve() hands the issue to intake_task, like any other source. Screening, risk scoring and
     duplicate checks all still apply, and the approval changes no risk tier and skips no gate.
  Only approved issues ever reach the pipeline.

Rules:
  * Only issues that carry ALL of the project's `labels` are read (GitHub's AND semantics; names are
    compared without regard to case). Anyone can open an issue on a public repo, so the labels are the
    first gate; the approval box is the second.
  * An issue is stored once. Its external id (repo#number) is unique, so an issue that was already
    decided, or was edited later, is never added again.
  * The token comes from the environment only (GITHUB_TOKEN_<PROJECT> or GITHUB_TOKEN). It is sent in
    the Authorization header and never logged, stored, returned or put in an error message.
  * Issue text is data. Intake flags injection-looking text and never obeys it.

Errors raise ConnectorError (HTTP and network) or InboxError (approval decisions) with a fixed,
safe message. Nothing from the HTTP layer or the response body is echoed back.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from factory import store
from factory.config import AutopilotConfig, CiConfig, ProjectConfig
from factory.events import log
from factory.github_api import token_for, write_token_for  # re-exported: token_for is the read token helper
from factory.intake import MAX_BODY_CHARS, intake_task

CONNECTOR = "github"
API_HOST = "https://api.github.com"
TIMEOUT_SECONDS = 15
MIN_INTERVAL_SECONDS = 60
PER_PAGE = 50
MAX_TITLE_CHARS = 200
MAX_COMMENT_CHARS = 2000
MAX_RESPONSE_BYTES = 5_000_000

_REASONS = {
    401: "the token was rejected",
    403: "access was refused",
    404: "the repository was not found or this token cannot see it",
    429: "rate limit reached",
}


class ConnectorError(Exception):
    """A failure with a message that is safe to show: no token, no response body."""


class InboxError(Exception):
    """An approval decision that cannot be applied. `status` is the HTTP status the API should answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


_locks_guard = threading.Lock()  # guards the dict of project locks only, never held across a network call
_project_locks: dict[str, threading.Lock] = {}
_clock = time.monotonic  # tests may replace this
STUCK_AFTER_SECONDS = 5 * 60  # an approval with no task this old may be retried
# project_id -> {"last_attempt": monotonic seconds or None, "last_sync": iso time or None, "last_error": str or None}
_state: dict[str, dict] = {}


def _project_lock(project_id: str) -> threading.Lock:
    """One lock per project, so a slow GitHub read for one project never holds up another project."""
    with _locks_guard:
        return _project_locks.setdefault(project_id, threading.Lock())


def issues_url(repo: str, labels: list[str]) -> str:
    query = urllib.parse.urlencode({
        "state": "open",
        "labels": ",".join(labels),
        "per_page": PER_PAGE,
        "sort": "updated",
    })
    return f"{API_HOST}/repos/{urllib.parse.quote(repo, safe='/')}/issues?{query}"


def _fetch(url: str, headers: dict[str, str], token: str | None) -> tuple[int, dict[str, str], bytes]:
    """The one place that talks to the network. Tests replace this function.

    The token is added as an unredirected header, so urllib does not copy it to a redirected request.
    """
    request = urllib.request.Request(url, headers=headers, method="GET")
    if token:
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, _lower(response.headers), response.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        return exc.code, _lower(exc.headers), b""
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ConnectorError("could not reach api.github.com (network error or timeout)") from None
    except (http.client.HTTPException, ValueError):  # e.g. IncompleteRead, a malformed response line
        raise ConnectorError("GitHub sent a response that could not be read") from None


def _lower(headers) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (headers.items() if headers else [])}


def _safe_http_error(status: int, headers: dict[str, str]) -> str:
    if status == 403 and headers.get("x-ratelimit-remaining") == "0":
        return "GitHub answered HTTP 403: rate limit reached"
    return f"GitHub answered HTTP {status}: {_REASONS.get(status, 'unexpected response')}"


def _has_label(issue: dict, labels: list[str]) -> bool:
    """True only if the issue carries ALL of `labels` (GitHub's AND semantics), compared without regard to case."""
    wanted = {label.casefold() for label in labels}
    present = {name.casefold() for name in _label_names(issue)}
    return wanted <= present


def _label_names(issue: dict) -> list[str]:
    names = []
    for label in issue.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sync_once(project: ProjectConfig) -> dict:
    config = project.github
    token = token_for(project.id)
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "syntra-oss-connector",
    }
    status, response_headers, body = _fetch(issues_url(config.repo, config.labels), headers, token)
    if status != 200:
        raise ConnectorError(_safe_http_error(status, response_headers))
    try:
        items = json.loads(body or b"[]")
    except ValueError:
        raise ConnectorError("GitHub sent a response that is not JSON") from None
    if not isinstance(items, list):
        raise ConnectorError("GitHub sent an unexpected response")

    summary = {
        "project_id": project.id, "repo": config.repo, "labels": list(config.labels),
        "fetched": len(items), "new_in_inbox": 0, "already_known": 0,
        "pull_requests_skipped": 0, "unlabelled_skipped": 0,
    }
    for item in items:
        if not isinstance(item, dict):
            continue
        if "pull_request" in item:
            summary["pull_requests_skipped"] += 1
            continue
        if not _has_label(item, config.labels):
            summary["unlabelled_skipped"] += 1
            continue
        number = item.get("number")
        title = str(item.get("title") or "").strip()
        if not isinstance(number, int) or not title:
            continue
        external_id = f"{config.repo}#{number}"  # issue numbers are unique per repo only
        if store.inbox_find(project.id, CONNECTOR, external_id):
            summary["already_known"] += 1  # any status: pending, approved, rejected or dismissed
            continue
        added = store.inbox_insert(project.id, {
            "connector": CONNECTOR, "external_id": external_id, "number": number,
            "title": title[:MAX_TITLE_CHARS], "body": str(item.get("body") or "")[:MAX_BODY_CHARS],
            "url": str(item.get("html_url") or ""), "labels": _label_names(item),
            "fetched_at": _now(),
        })
        if added:
            summary["new_in_inbox"] += 1
        else:
            summary["already_known"] += 1
    return summary


def sync(project: ProjectConfig) -> dict:
    """Read the open, labelled issues once and add the new ones to the inbox. Creates no tasks.

    Manual syncs ignore the interval.
    """
    if project.github is None:
        raise ConnectorError("GitHub is not configured for this project (set github_repo)")
    with _project_lock(project.id):
        state = _state.setdefault(project.id, {"last_attempt": None, "last_sync": None, "last_error": None})
        state["last_attempt"] = _clock()  # a failure also counts, so a bad token is not retried every pass
        try:
            summary = _sync_once(project)
        except ConnectorError as exc:
            state["last_error"] = str(exc)[:300]
            raise
        except Exception:
            state["last_error"] = "unexpected error during the GitHub read"
            raise
        state["last_error"] = None
        state["last_sync"] = _now()
        return summary


def due(project_id: str) -> bool:
    """True if no sync was attempted in the last MIN_INTERVAL_SECONDS. Used by the automatic pass only."""
    last = _state.get(project_id, {}).get("last_attempt")
    return last is None or _clock() - last >= MIN_INTERVAL_SECONDS


# --- decisions: the only way an inbox item becomes a task ------------------------------------

def _clean_comment(comment: str | None) -> str:
    note = (comment or "").strip()
    if len(note) > MAX_COMMENT_CHARS:
        raise InboxError(422, f"the comment is longer than {MAX_COMMENT_CHARS} characters")
    return note


# Issue text is data, so it cannot pass as a reviewer note: a line that starts "Reviewer note:" is relabelled,
# and the word "reviewer-note" (the delimiter) is rewritten so the issue text cannot imitate one either.
_FORGED_NOTE = re.compile(r"(?im)^[ \t]*reviewer note[ \t]*:")
_FORGED_DELIMITER = re.compile(r"(?i)reviewer-note")


def _neutralise(issue_body: str) -> str:
    text = _FORGED_NOTE.sub("Issue text: reviewer note:", issue_body)
    return _FORGED_DELIMITER.sub("reviewer_note", text)


def _note_token(item_id: int, issue_body: str, note: str) -> str:
    """The token that pairs the start and end lines of a note, and keeps a retry byte-identical.

    It is derived, not random, because intake's duplicate check compares whole bodies: a retry with the same
    note must produce the same body. Forgery is blocked by _neutralise, which rewrites "reviewer-note" in the
    issue text, so an issue can never contain a delimiter line of its own."""
    return hashlib.sha256(f"{item_id}\n{issue_body}\n{note}".encode("utf-8")).hexdigest()[:16]


def _task_body(item_id: int, issue_body: str, note: str) -> str:
    """The neutralised issue body, plus the reviewer note inside a per-approval delimiter when one was given.

    The note goes after the issue body and is never cut off; the issue body is cut to make room for it.
    """
    body = _neutralise(issue_body)
    if not note:
        return body[:MAX_BODY_CHARS].rstrip()
    token = _note_token(item_id, issue_body, note)
    section = f"--- reviewer-note {token} ---\n{note}\n--- end reviewer-note {token} ---"
    room = MAX_BODY_CHARS - len(section) - 2
    base = body[:max(room, 0)].rstrip()
    return f"{base}\n\n{section}" if base else section


def _decidable(project_id: str, item_id: int) -> dict:
    item = store.inbox_get(project_id, item_id)
    if item is None:
        raise InboxError(404, f"unknown inbox item {item_id}")
    return item


def approve(project: ProjectConfig, item_id: int, comment: str = "") -> dict:
    """Approve a pending item: it becomes one task, through intake. Only one approval can win (see inbox_claim).

    A stuck approval (approved, but no task was saved, e.g. after a crash) can be approved again once it is
    STUCK_AFTER_SECONDS old. The retry goes through intake's duplicate check, so it returns the task that
    was already made. The retry must carry the note it was approved with, or none (it keeps that note).
    """
    note = _clean_comment(comment)
    item = _decidable(project.id, item_id)
    if item["status"] == "approved" and item["task_id"] is None:
        # A retry must carry the same note (or none): a different note makes a different task body, which
        # intake would take for a new task, and the first task would be left behind.
        if note and note != item["comment"]:
            raise InboxError(409, "this approval has no task yet; retry it with the note it was approved with, or none")
        note = item["comment"]
    if not store.inbox_claim(project.id, item_id, "approved", note, _now(), stale_before=_stale_before()):
        now_state = _decidable(project.id, item_id)
        if now_state["status"] == "approved" and now_state["task_id"] is None:
            raise InboxError(409, "this approval has no task yet; it can be retried "
                                  f"{STUCK_AFTER_SECONDS // 60} minutes after it was made")
        raise InboxError(409, f"this item is already {now_state['status']}")
    try:
        task = intake_task(project, CONNECTOR, item["title"], _task_body(item_id, item["body"], note))
    except Exception:
        store.inbox_revert(project.id, item_id)  # no task was made, so the item goes back to pending
        raise
    store.inbox_set_task(project.id, item_id, task["id"])
    log.add(project.id, "connector", "connector_decision", connector=CONNECTOR, decision="approved",
            item_id=item_id, task_id=task["id"], duplicate=task["duplicate"])
    # duplicate: intake matched an existing task, so no new task was made and task_id points at that one
    return {**_decidable(project.id, item_id), "duplicate": bool(task["duplicate"])}


def reject(project: ProjectConfig, item_id: int, comment: str = "") -> dict:
    """Reject a pending item. No task is created. The item is not fetched again."""
    note = _clean_comment(comment)
    item = _decidable(project.id, item_id)
    if not store.inbox_claim(project.id, item_id, "rejected", note, _now()):
        raise InboxError(409, f"this item is already {_decidable(project.id, item_id)['status']}")
    log.add(project.id, "connector", "connector_decision", connector=CONNECTOR, decision="rejected", item_id=item["id"])
    return _decidable(project.id, item_id)


# --- dismiss and forget: clearing the inbox. A dismissed row stays as a tombstone, so sync never re-adds the issue ---

def _stale_before() -> str:
    """The time before which an approval with no task counts as stuck (the same rule approve() uses to retry)."""
    return (datetime.now(timezone.utc) - timedelta(seconds=STUCK_AFTER_SECONDS)).isoformat(timespec="seconds")


def dismiss(project: ProjectConfig, item_id: int) -> dict:
    """Dismiss a pending or rejected item, or a stuck approval. The row stays as a scrubbed tombstone.

    An approval whose task is still open is refused: close that task first (housekeeping.close_task). Once the task
    is cancelled, the approval can be dismissed.
    """
    item = _decidable(project.id, item_id)
    if item["status"] == "approved" and item["task_id"] is not None and not store.is_closed(project.id, item["task_id"]):
        raise InboxError(409, "this issue became a task; close that task instead")
    if not store.inbox_dismiss(project.id, item_id, _now(), _stale_before()):
        now_state = _decidable(project.id, item_id)
        if now_state["status"] == "approved" and now_state["task_id"] is None:
            raise InboxError(409, "this approval has no task yet and is not stale; it can be dismissed "
                                  f"{STUCK_AFTER_SECONDS // 60} minutes after it was made")
        raise InboxError(409, f"this item is already {now_state['status']}")
    log.add(project.id, "connector", "connector_decision", connector=CONNECTOR, decision="dismissed", item_id=item_id)
    return _decidable(project.id, item_id)


BULK_KINDS = ("rejected", "stuck")


def dismiss_many(project: ProjectConfig, kind: str, confirm: str) -> dict:
    """Dismiss every rejected item, or every stuck approval. `confirm` must be the exact number of rows it affects."""
    if kind not in BULK_KINDS:
        raise InboxError(422, "status must be 'rejected' or 'stuck'")
    count, applied = store.inbox_bulk_dismiss(project.id, kind, _now(), _stale_before(), str(confirm).strip())
    if not applied:
        raise InboxError(422, f"{count} {kind} item(s) match; send confirm=\"{count}\" to dismiss them")
    log.add(project.id, "connector", "connector_decision", connector=CONNECTOR, decision="dismissed_bulk",
            bulk_status=kind, count=count)
    return {"dismissed": count, "kind": kind}


def forget(project: ProjectConfig, item_id: int, confirm: str) -> dict:
    """Delete a dismissed row, so the issue can be pulled again. `confirm` must be the issue's external id (repo#number)."""
    item = _decidable(project.id, item_id)
    if str(confirm).strip() != item["external_id"]:
        raise InboxError(422, f"confirm must be the issue's id, {item['external_id']}")
    if item["status"] != "dismissed":
        raise InboxError(409, f"only a dismissed item can be forgotten; this one is {item['status']}")
    if not store.inbox_forget(project.id, item_id):
        raise InboxError(409, "this item changed; refresh and try again")
    log.add(project.id, "connector", "connector_decision", connector=CONNECTOR, decision="forgotten", item_id=item_id)
    return {"forgotten": item_id, "external_id": item["external_id"]}


def settings_view(project: ProjectConfig) -> dict:
    """The project's GitHub settings, safe to return: only whether each token is set, never its value."""
    config = project.github
    return {
        "configured": config is not None,
        "repo": config.repo if config else None,
        "mode": config.mode if config else None,
        "labels": list(config.labels) if config else [],
        "push": config.push if config else False,
        "open_prs": config.open_prs if config else False,
        "ci": config.ci.model_dump() if config else CiConfig().model_dump(),
        "autopilot": config.autopilot.model_dump() if config else AutopilotConfig().model_dump(),
        "read_token_present": token_for(project.id) is not None,
        "write_token_present": write_token_for(project.id) is not None,
    }


def status(project: ProjectConfig) -> dict:
    config = project.github
    state = _state.get(project.id, {})
    counts = store.inbox_counts(project.id) if config else {"pending": 0, "approved": 0, "rejected": 0, "stuck": 0, "dismissed": 0}
    return {
        **settings_view(project),
        "token_present": token_for(project.id) is not None,
        "last_sync": state.get("last_sync"),
        "last_error": state.get("last_error"),
        "inbox": counts,
        # approved items that have a task. An approved item with no task yet is `stuck`, not counted here.
        "ingested_total": counts["approved"],
    }
