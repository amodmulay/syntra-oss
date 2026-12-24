"""Storage for tasks: one SQLite file per project.

Stage 1 uses SQLite because it needs no server. The plan's target is Postgres with
one schema per project. The rule that matters is already here: a project's data
lives only in its own file, so one project can never read another project's tasks.

Set FACTORY_DATA_DIR to put the files somewhere else (the tests do this).
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from factory.config import REPO_ROOT

SCHEMA = """
create table if not exists tasks (
    id text primary key,
    project_id text not null,
    source text not null,
    title text not null,
    body text not null,
    risk_tier text not null,
    needs_human integer not null,
    flags text not null,
    fingerprint text not null,
    duplicate_of text,
    created_at text not null
)
"""


PR_SCHEMA = """
create table if not exists pull_requests (
    number integer primary key autoincrement,
    task_id text not null,
    branch text not null,
    title text not null,
    status text not null,
    head_sha text,
    review text not null,
    merged_sha text,
    created_at text not null,
    updated_at text not null
)
"""


DEPLOY_SCHEMA = """
create table if not exists deployments (
    id integer primary key autoincrement,
    env text not null,
    sha text not null,
    release_id text not null,
    status text not null,
    smoke text not null,
    created_at text not null
)
"""


OBS_SCHEMA = """
create table if not exists observations (
    id integer primary key autoincrement,
    env text not null,
    release_id text,
    source text not null,
    severity text not null,
    detail text not null,
    task_id text,
    created_at text not null
)
"""


USAGE_SCHEMA = """
create table if not exists llm_usage (
    id integer primary key autoincrement,
    ts text not null,
    task_id text,
    stage text,
    agent text,
    tier text not null,
    mode text not null,
    provider text not null,
    model text not null,
    tokens_in integer not null,
    tokens_out integer not null,
    cost_usd real,
    duration_ms integer not null,
    trace_id text,
    span_id text
)
"""


STAGE_SCHEMA = """
create table if not exists task_stages (
    task_id text not null,
    stage text not null,
    status text not null,
    reason text not null,
    updated_at text not null,
    action text,
    primary key (task_id, stage)
)
"""


INBOX_SCHEMA = """
create table if not exists issue_inbox (
    id integer primary key autoincrement,
    connector text not null,
    external_id text not null,
    number integer not null,
    title text not null,
    body text not null,
    url text not null,
    labels text not null,
    status text not null,
    comment text not null default '',
    task_id text,
    fetched_at text not null,
    decided_at text,
    unique (connector, external_id)
)
"""


def data_dir() -> Path:
    return Path(os.environ.get("FACTORY_DATA_DIR") or REPO_ROOT / "data")


def _connect(project_id: str) -> sqlite3.Connection:
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(folder / f"{project_id}.sqlite3")
    con.row_factory = sqlite3.Row
    con.execute(SCHEMA)
    con.execute(PR_SCHEMA)
    con.execute(DEPLOY_SCHEMA)
    con.execute(OBS_SCHEMA)
    con.execute(USAGE_SCHEMA)
    con.execute(STAGE_SCHEMA)
    con.execute(INBOX_SCHEMA)
    # Databases made before `action` existed: add the column. Rows without it are never trusted as done.
    if "action" not in {r[1] for r in con.execute("pragma table_info(task_stages)")}:
        con.execute("alter table task_stages add column action text")
    # Databases made before force close existed: a closed task keeps its status, reason, who closed it and when.
    task_columns = {r[1] for r in con.execute("pragma table_info(tasks)")}
    for column in ("closed_status", "closed_reason", "closed_by", "closed_at"):
        if column not in task_columns:
            con.execute(f"alter table tasks add column {column} text")
    return con


def _to_dict(row: sqlite3.Row) -> dict:
    task = dict(row)
    task["needs_human"] = bool(task["needs_human"])
    task["flags"] = json.loads(task["flags"])
    return task


def insert_task(project_id: str, task: dict) -> None:
    with closing(_connect(project_id)) as con, con:
        con.execute(
            "insert into tasks (id, project_id, source, title, body, risk_tier, "
            "needs_human, flags, fingerprint, duplicate_of, created_at) "
            "values (:id, :project_id, :source, :title, :body, :risk_tier, "
            ":needs_human, :flags, :fingerprint, :duplicate_of, :created_at)",
            {**task, "needs_human": int(task["needs_human"]), "flags": json.dumps(task["flags"])},
        )


def list_tasks(project_id: str) -> list[dict]:
    with closing(_connect(project_id)) as con:
        rows = con.execute(
            "select * from tasks where project_id = ? order by created_at, id", (project_id,)
        ).fetchall()
    return [_to_dict(r) for r in rows]


def get_task(project_id: str, task_id: str) -> dict | None:
    with closing(_connect(project_id)) as con:
        row = con.execute(
            "select * from tasks where project_id = ? and id = ?", (project_id, task_id)
        ).fetchone()
    return _to_dict(row) if row else None


def find_by_fingerprint(project_id: str, fingerprint: str, include_closed: bool = False) -> dict | None:
    """The earliest task with this fingerprint. By default a cancelled task never matches, so a resubmitted request
    is a new task. `include_closed=True` also matches cancelled tasks: a redelivered webhook is the same event again."""
    closed_filter = "" if include_closed else " and closed_status is null"
    with closing(_connect(project_id)) as con:
        row = con.execute(
            f"select * from tasks where project_id = ? and fingerprint = ?{closed_filter} "
            "order by created_at limit 1",
            (project_id, fingerprint),
        ).fetchone()
    return _to_dict(row) if row else None


def close_task(project_id: str, task_id: str, reason: str, by: str, at: str | None = None) -> bool:
    """Mark a task cancelled. One atomic UPDATE, so only the first close wins. Returns True if this call closed it."""
    at = at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    with closing(_connect(project_id)) as con, con:
        cur = con.execute(
            "update tasks set closed_status = 'cancelled', closed_reason = ?, closed_by = ?, closed_at = ? "
            "where project_id = ? and id = ? and closed_status is null",
            (reason, by, at, project_id, task_id),
        )
        return cur.rowcount == 1


def is_closed(project_id: str, task_id: str) -> bool:
    """True if the task is cancelled, and also if it has no row at all (a purged task's leftovers are not open)."""
    with closing(_connect(project_id)) as con:
        row = con.execute(
            "select closed_status from tasks where project_id = ? and id = ?", (project_id, task_id)
        ).fetchone()
    return row is None or row[0] is not None


def purge_task_rows(project_id: str, task_id: str, now: str) -> dict[str, int]:
    """Delete one task and its rows in ONE transaction in this project's file. Returns the counts.

    Kept on purpose: llm_usage (cost integrity). Observations keep their text and lose the link. Inbox rows
    that pointed at the task become dismissed tombstones (scrubbed), so the issue is not pulled again.
    Checkpoints and git are cleaned up by factory/housekeeping.py, not here.
    """
    counts: dict[str, int] = {}
    with closing(_connect(project_id)) as con:
        con.execute("begin immediate")
        try:
            counts["tasks"] = con.execute("delete from tasks where project_id = ? and id = ?", (project_id, task_id)).rowcount
            counts["task_stages"] = con.execute("delete from task_stages where task_id = ?", (task_id,)).rowcount
            counts["pull_requests"] = con.execute("delete from pull_requests where task_id = ?", (task_id,)).rowcount
            counts["review_runs"] = 0
            if con.execute("select 1 from sqlite_master where type = 'table' and name = 'review_runs'").fetchone():
                if "task_id" in {r[1] for r in con.execute("pragma table_info(review_runs)")}:
                    counts["review_runs"] = con.execute("delete from review_runs where task_id = ?", (task_id,)).rowcount
            counts["observations_unlinked"] = con.execute(
                "update observations set task_id = null where task_id = ?", (task_id,)).rowcount
            counts["inbox_items_dismissed"] = con.execute(
                "update issue_inbox set status = 'dismissed', title = '', body = '', labels = '[]', decided_at = ? "
                "where task_id = ?", (now, task_id)).rowcount
            con.commit()
        except Exception:
            con.rollback()
            raise
    return counts


def _pr_to_dict(row: sqlite3.Row) -> dict:
    pr = dict(row)
    pr["review"] = json.loads(pr["review"])
    return pr


def insert_pr(project_id: str, pr: dict) -> int:
    with closing(_connect(project_id)) as con, con:
        cur = con.execute(
            "insert into pull_requests (task_id, branch, title, status, head_sha, review, "
            "merged_sha, created_at, updated_at) values "
            "(:task_id, :branch, :title, :status, :head_sha, :review, :merged_sha, "
            ":created_at, :updated_at)",
            {**pr, "review": json.dumps(pr.get("review", {}))},
        )
        return int(cur.lastrowid)


def get_pr(project_id: str, number: int) -> dict | None:
    with closing(_connect(project_id)) as con:
        row = con.execute("select * from pull_requests where number = ?", (number,)).fetchone()
    return _pr_to_dict(row) if row else None


def list_prs(project_id: str) -> list[dict]:
    with closing(_connect(project_id)) as con:
        rows = con.execute("select * from pull_requests order by number").fetchall()
    return [_pr_to_dict(r) for r in rows]


def update_pr(project_id: str, number: int, **fields) -> None:
    if "review" in fields:
        fields["review"] = json.dumps(fields["review"])
    assignments = ", ".join(f"{name} = :{name}" for name in fields)
    with closing(_connect(project_id)) as con, con:
        con.execute(
            f"update pull_requests set {assignments} where number = :_number",
            {**fields, "_number": number},
        )


def update_pr_if_open(project_id: str, number: int, **fields) -> bool:
    """Update a pull request only while it is not rejected or merged AND its task exists and is not cancelled.

    One statement, so a cancel cannot land between the check and the write: the cancel either happened first (no
    write) or happens after (the cancel rejects the pull request). Returns False when nothing was written.
    """
    if "review" in fields:
        fields["review"] = json.dumps(fields["review"])
    assignments = ", ".join(f"{name} = :{name}" for name in fields)
    with closing(_connect(project_id)) as con, con:
        cur = con.execute(
            f"update pull_requests set {assignments} where number = :_number "
            "and status not in ('rejected', 'merged') "
            "and exists (select 1 from tasks t where t.id = pull_requests.task_id and t.closed_status is null)",
            {**fields, "_number": number},
        )
        return cur.rowcount == 1


def insert_deployment(project_id: str, dep: dict) -> int:
    with closing(_connect(project_id)) as con, con:
        cur = con.execute(
            "insert into deployments (env, sha, release_id, status, smoke, created_at) "
            "values (:env, :sha, :release_id, :status, :smoke, :created_at)",
            dep,
        )
        return int(cur.lastrowid)


def list_deployments(project_id: str) -> list[dict]:
    with closing(_connect(project_id)) as con:
        rows = con.execute("select * from deployments order by id").fetchall()
    return [dict(r) for r in rows]


def insert_observation(project_id: str, obs: dict) -> int:
    with closing(_connect(project_id)) as con, con:
        cur = con.execute(
            "insert into observations (env, release_id, source, severity, detail, task_id, created_at) "
            "values (:env, :release_id, :source, :severity, :detail, :task_id, :created_at)",
            obs,
        )
        return int(cur.lastrowid)


def list_observations(project_id: str) -> list[dict]:
    with closing(_connect(project_id)) as con:
        rows = con.execute("select * from observations order by id").fetchall()
    return [dict(r) for r in rows]


def insert_usage(project_id: str, row: dict) -> int:
    with closing(_connect(project_id)) as con, con:
        cur = con.execute(
            "insert into llm_usage (ts, task_id, stage, agent, tier, mode, provider, model, "
            "tokens_in, tokens_out, cost_usd, duration_ms, trace_id, span_id) values "
            "(:ts, :task_id, :stage, :agent, :tier, :mode, :provider, :model, :tokens_in, "
            ":tokens_out, :cost_usd, :duration_ms, :trace_id, :span_id)",
            row,
        )
        return int(cur.lastrowid)


def list_usage(project_id: str) -> list[dict]:
    with closing(_connect(project_id)) as con:
        rows = con.execute("select * from llm_usage order by id").fetchall()
    return [dict(r) for r in rows]


def set_stage(project_id: str, task_id: str, stage: str, status: str, reason: str, now: str,
              action: str | None = None) -> None:
    """Record a stage row. `action` is the playbook action the step ran; the engine trusts a done row only when it matches."""
    with closing(_connect(project_id)) as con, con:
        con.execute(
            "insert into task_stages (task_id, stage, status, reason, updated_at, action) "
            "values (?, ?, ?, ?, ?, ?) on conflict (task_id, stage) do update set "
            "status = excluded.status, reason = excluded.reason, updated_at = excluded.updated_at, "
            "action = excluded.action",
            (task_id, stage, status, reason, now, action),
        )


def list_stages(project_id: str) -> list[dict]:
    with closing(_connect(project_id)) as con:
        rows = con.execute("select * from task_stages order by updated_at, rowid").fetchall()
    return [dict(r) for r in rows]


# --- connector inbox: external items waiting for a person's decision (pending / approved / rejected / dismissed) ---

def _inbox_to_dict(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["labels"] = json.loads(item["labels"])
    return item


def inbox_find(project_id: str, connector: str, external_id: str) -> dict | None:
    with closing(_connect(project_id)) as con:
        row = con.execute(
            "select * from issue_inbox where connector = ? and external_id = ?", (connector, external_id)
        ).fetchone()
    return _inbox_to_dict(row) if row else None


def inbox_insert(project_id: str, item: dict) -> bool:
    """Add a pending item. Returns False if the external id is already known, whatever its status."""
    with closing(_connect(project_id)) as con, con:
        cur = con.execute(
            "insert or ignore into issue_inbox (connector, external_id, number, title, body, url, labels, "
            "status, comment, task_id, fetched_at, decided_at) values (:connector, :external_id, :number, "
            ":title, :body, :url, :labels, 'pending', '', null, :fetched_at, null)",
            {**item, "labels": json.dumps(item["labels"])},
        )
        return cur.rowcount == 1


def inbox_for_task(project_id: str, task_id: str) -> dict | None:
    with closing(_connect(project_id)) as con:
        row = con.execute("select * from issue_inbox where task_id = ? order by id limit 1", (task_id,)).fetchone()
    return _inbox_to_dict(row) if row else None


def inbox_refresh(project_id: str, item_id: int, title: str, body: str, labels: list[str]) -> bool:
    """Update a still-pending item from the issue as it is now. A decided item is never changed."""
    with closing(_connect(project_id)) as con, con:
        cur = con.execute("update issue_inbox set title = ?, body = ?, labels = ? where id = ? and status = 'pending'",
                          (title, body, json.dumps(labels), item_id))
        return cur.rowcount == 1


def inbox_list(project_id: str, status: str | None = None) -> list[dict]:
    with closing(_connect(project_id)) as con:
        if status:
            rows = con.execute("select * from issue_inbox where status = ? order by id", (status,)).fetchall()
        else:
            rows = con.execute("select * from issue_inbox order by id").fetchall()
    return [_inbox_to_dict(r) for r in rows]


def inbox_get(project_id: str, item_id: int) -> dict | None:
    with closing(_connect(project_id)) as con:
        row = con.execute("select * from issue_inbox where id = ?", (item_id,)).fetchone()
    return _inbox_to_dict(row) if row else None


def inbox_claim(project_id: str, item_id: int, status: str, comment: str, now: str,
                stale_before: str | None = None) -> bool:
    """Move a pending item to approved or rejected. The WHERE clause makes this a one-time step: True only for the caller that won.

    With `stale_before`, an item that was approved but never got a task (a stuck approval, decided before
    that time) can be claimed again, so the approval can be retried. Only approve() passes it.
    """
    with closing(_connect(project_id)) as con, con:
        if stale_before is None:
            where, params = "status = 'pending'", ()
        else:
            where = "(status = 'pending' or (status = 'approved' and task_id is null and decided_at < ?))"
            params = (stale_before,)
        cur = con.execute(
            f"update issue_inbox set status = ?, comment = ?, decided_at = ? where id = ? and {where}",
            (status, comment, now, item_id, *params),
        )
        return cur.rowcount == 1


def inbox_set_task(project_id: str, item_id: int, task_id: str) -> None:
    with closing(_connect(project_id)) as con, con:
        con.execute("update issue_inbox set task_id = ? where id = ?", (task_id, item_id))


def inbox_revert(project_id: str, item_id: int) -> None:
    """Undo an approval whose task could not be created, so the item can be decided again."""
    with closing(_connect(project_id)) as con, con:
        con.execute(
            "update issue_inbox set status = 'pending', comment = '', decided_at = null "
            "where id = ? and status = 'approved' and task_id is null",
            (item_id,),
        )


def inbox_dismiss(project_id: str, item_id: int, now: str, stale_before: str) -> bool:
    """Tombstone an item: pending, rejected, or a stuck approval (no task, decided before `stale_before`).

    An approval whose task is cancelled (or no longer exists) can be dismissed too. The row stays, so sync never adds the
    issue again. Its title, body and labels are scrubbed. One conditional UPDATE, so it cannot race with an approve retry
    (which claims the same stuck row under the same rule).
    """
    with closing(_connect(project_id)) as con, con:
        cur = con.execute(
            "update issue_inbox set status = 'dismissed', title = '', body = '', labels = '[]', decided_at = ? "
            "where id = ? and (status in ('pending', 'rejected') "
            "or (status = 'approved' and task_id is null and decided_at < ?) "
            "or (status = 'approved' and task_id is not null and not exists "
            "(select 1 from tasks t where t.id = issue_inbox.task_id and t.closed_status is null)))",
            (now, item_id, stale_before),
        )
        return cur.rowcount == 1


def inbox_bulk_dismiss(project_id: str, kind: str, now: str, stale_before: str, confirm: str) -> tuple[int, bool]:
    """Dismiss every rejected item (kind 'rejected') or every stuck approval (kind 'stuck') of this project.

    Counts and updates in one IMMEDIATE transaction. Returns (rows that match, whether they were dismissed).
    Nothing is changed unless `confirm` equals the number of matching rows.
    """
    if kind == "rejected":
        where, params = "status = 'rejected'", ()
    else:
        where, params = "status = 'approved' and task_id is null and decided_at < ?", (stale_before,)
    with closing(_connect(project_id)) as con:
        con.execute("begin immediate")
        try:
            count = con.execute(f"select count(*) from issue_inbox where {where}", params).fetchone()[0]
            applied = str(count) == confirm
            if applied:
                con.execute(
                    f"update issue_inbox set status = 'dismissed', title = '', body = '', labels = '[]', "
                    f"decided_at = ? where {where}",
                    (now, *params),
                )
            con.commit()
        except Exception:
            con.rollback()
            raise
    return int(count), applied


def inbox_forget(project_id: str, item_id: int) -> bool:
    """Delete a dismissed row, so the issue can be pulled again on the next sync. Only dismissed rows can be forgotten."""
    with closing(_connect(project_id)) as con, con:
        cur = con.execute("delete from issue_inbox where id = ? and status = 'dismissed'", (item_id,))
        return cur.rowcount == 1


def inbox_counts(project_id: str) -> dict[str, int]:
    """Counts by status. `approved` counts only approved items that have a task. `stuck` counts approved
    items with no task yet (a crash or a failed save between the claim and the task). They are retried by approve(),
    or dismissed once stale."""
    with closing(_connect(project_id)) as con:
        rows = con.execute(
            "select status, task_id is null, count(*) from issue_inbox group by status, task_id is null"
        ).fetchall()
    counts = {"pending": 0, "approved": 0, "rejected": 0, "stuck": 0, "dismissed": 0}
    for status, unlinked, n in rows:
        if status == "approved" and unlinked:
            counts["stuck"] += int(n)
        elif status in ("pending", "approved", "rejected", "dismissed"):
            counts[status] += int(n)
    return counts
