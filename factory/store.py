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
    # Databases made before `action` existed: add the column. Rows without it are never trusted as done.
    if "action" not in {r[1] for r in con.execute("pragma table_info(task_stages)")}:
        con.execute("alter table task_stages add column action text")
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


def find_by_fingerprint(project_id: str, fingerprint: str) -> dict | None:
    with closing(_connect(project_id)) as con:
        row = con.execute(
            "select * from tasks where project_id = ? and fingerprint = ? "
            "order by created_at limit 1",
            (project_id, fingerprint),
        ).fetchone()
    return _to_dict(row) if row else None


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
