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


def data_dir() -> Path:
    return Path(os.environ.get("FACTORY_DATA_DIR") or REPO_ROOT / "data")


def _connect(project_id: str) -> sqlite3.Connection:
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(folder / f"{project_id}.sqlite3")
    con.row_factory = sqlite3.Row
    con.execute(SCHEMA)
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
