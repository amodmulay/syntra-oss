"""Stage 7: observe the live release, and turn what is seen into tasks.

  probe      checks the live release against its manifest: every file must exist and hash
             to the value recorded at build time, and no unexpected file may be present.
             A failure is recorded as an error observation, and it becomes an intake task
             (source "observe"), so the factory works on it like any other task.
  feedback   a person's report (source "feedback") is recorded as an observation and sent
             through intake. Feedback is data: intake's screening and risk rules apply to
             it exactly as they do to any other task.

Observations live in SQLite (observations). Nothing here changes the live release.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from factory import deploy, store
from factory.config import load_projects
from factory.intake import intake_task

MAX_DETAIL_CHARS = 2000
MANIFEST = "manifest.json"


class ObserveError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record(project_id: str, env: str, release_id: str | None, source: str, severity: str, detail: str, task_id: str | None) -> dict:
    obs = {
        "env": env,
        "release_id": release_id,
        "source": source,
        "severity": severity,
        "detail": detail[:MAX_DETAIL_CHARS],
        "task_id": task_id,
        "created_at": _now(),
    }
    obs["id"] = store.insert_observation(project_id, obs)
    return obs


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def integrity_problems(release: Path) -> list[str]:
    manifest_path = release / MANIFEST
    if not manifest_path.exists():
        return [f"{MANIFEST} is missing"]
    expected = json.loads(manifest_path.read_text(encoding="utf-8"))["files"]
    problems: list[str] = []
    for rel, digest in expected.items():
        path = release / rel
        if not path.is_file():
            problems.append(f"missing: {rel}")
        elif _sha256(path) != digest:
            problems.append(f"changed: {rel}")
    present = {p.relative_to(release).as_posix() for p in release.rglob("*") if p.is_file()}
    for rel in sorted(present - set(expected) - {MANIFEST}):
        problems.append(f"unexpected: {rel}")
    return problems


def probe(project_id: str, env: str = "staging") -> dict:
    deploy._check_env(env)
    current = deploy.read_state(project_id, env)["current"]
    if not current:
        return {"status": "nothing_live", "env": env, "observation": None, "task": None}

    problems = integrity_problems(deploy.release_dir(project_id, current))
    if not problems:
        obs = _record(project_id, env, current, "probe", "info", "integrity ok", None)
        return {"status": "ok", "env": env, "observation": obs, "task": None}

    detail = f"Release {current} failed its integrity check:\n" + "\n".join(problems)
    task = _intake(project_id, "observe", f"Release {current} failed its integrity check", detail)
    obs = _record(project_id, env, current, "probe", "error", detail, task["id"])
    return {"status": "failed", "env": env, "observation": obs, "task": task}


def feedback(project_id: str, env: str, text: str) -> dict:
    deploy._check_env(env)
    text = text.strip()
    if not text:
        raise ObserveError("feedback must not be empty", 422)
    current = deploy.read_state(project_id, env)["current"]
    title = text.splitlines()[0][:200]
    task = _intake(project_id, "feedback", title, text)
    obs = _record(project_id, env, current, "feedback", "warn", text, task["id"])
    return {"observation": obs, "task": task}


def _intake(project_id: str, source: str, title: str, body: str) -> dict:
    project = load_projects()[project_id]
    result = intake_task(project, source, title, body)
    return result


def list_observations(project_id: str) -> list[dict]:
    return store.list_observations(project_id)
