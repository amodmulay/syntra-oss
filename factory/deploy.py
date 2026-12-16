"""Stage 6: build a release from main, deploy it to a local environment, roll back on a failed smoke check.

  build_release   export main at its head commit into data/releases/<project>/<sha12>/,
                  then compile every .py file. A file that does not compile stops the build.
  deploy          point the environment's state at the new release, then smoke-test it
                  (the release's own tests, run in the sandbox). If the smoke check fails,
                  the pointer goes back to the previous release. The bad release is kept
                  on disk for a person to look at.
  rollback        point the environment back at the previous release.

Environments are local folders under data/envs/<project>/<env>/ with a state.json file.
Only "staging" is defined. Nothing is deployed off this machine, and production is not
defined yet, so it is refused.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path

from factory import sandbox, store, workspace

ENVIRONMENTS = ("staging",)
MAIN = "main"


class DeployError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _check_env(env: str) -> None:
    if env not in ENVIRONMENTS:
        raise DeployError(f"environment '{env}' is not defined; defined: {', '.join(ENVIRONMENTS)}", 400)


def _releases(project_id: str) -> Path:
    return store.data_dir() / "releases" / project_id


def _env_dir(project_id: str, env: str) -> Path:
    return store.data_dir() / "envs" / project_id / env


def release_dir(project_id: str, release_id: str) -> Path:
    return _releases(project_id) / release_id


def build_release(project_id: str, sha: str) -> str:
    release_id = sha[:12]
    target = release_dir(project_id, release_id)
    if target.exists():
        return release_id

    data = subprocess.run(
        ["git", "archive", "--format=tar", sha],
        cwd=workspace.repo_path(project_id),
        capture_output=True,
        check=True,
    ).stdout
    staging = target.with_name(release_id + ".building")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(staging, filter="data")

    errors: list[str] = []
    files: dict[str, str] = {}
    for py in sorted(staging.rglob("*.py")):
        rel = py.relative_to(staging).as_posix()
        try:
            compile(py.read_text(encoding="utf-8"), rel, "exec")
        except (SyntaxError, UnicodeDecodeError) as exc:
            errors.append(f"{rel}: {exc}")
    if errors:
        shutil.rmtree(staging, ignore_errors=True)
        raise DeployError("build failed: " + "; ".join(errors), 422)

    for path in sorted(staging.rglob("*")):
        if path.is_file():
            files[path.relative_to(staging).as_posix()] = _sha256(path)
    (staging / "manifest.json").write_text(
        json.dumps({"sha": sha, "built_at": _now(), "files": files}, indent=2), encoding="utf-8"
    )
    staging.rename(target)
    return release_id


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_state(project_id: str, env: str) -> dict:
    path = _env_dir(project_id, env) / "state.json"
    if not path.exists():
        return {"current": None, "previous": None}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_state(project_id: str, env: str, current: str | None, previous: str | None) -> None:
    folder = _env_dir(project_id, env)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / "state.json.tmp"
    tmp.write_text(json.dumps({"current": current, "previous": previous}, indent=2), encoding="utf-8")
    os.replace(tmp, folder / "state.json")


def _record(project_id: str, env: str, sha: str, release_id: str, status: str, smoke: str) -> dict:
    dep = {
        "env": env,
        "sha": sha,
        "release_id": release_id,
        "status": status,
        "smoke": smoke,
        "created_at": _now(),
    }
    dep["id"] = store.insert_deployment(project_id, dep)
    return dep


def deploy(project_id: str, env: str = "staging") -> dict:
    _check_env(env)
    repo = workspace.ensure_repo(project_id)
    sha = workspace._git(["rev-parse", MAIN], cwd=repo)
    release_id = build_release(project_id, sha)
    state = read_state(project_id, env)

    if state["current"] == release_id:
        return {"status": "unchanged", "env": env, "release_id": release_id, "state": state}

    # Point at the new release first, then smoke-test what is now live.
    _write_state(project_id, env, current=release_id, previous=state["current"])
    passed, output = sandbox.run_tests(release_dir(project_id, release_id))
    if passed:
        status = "deployed"
        smoke = "passed"
    else:
        # Roll back: the pointer returns to whatever was live before.
        _write_state(project_id, env, current=state["current"], previous=state["previous"])
        status = "rolled_back" if state["current"] else "failed"
        smoke = output

    dep = _record(project_id, env, sha, release_id, status, smoke)
    return {**dep, "state": read_state(project_id, env)}


def rollback(project_id: str, env: str = "staging") -> dict:
    _check_env(env)
    state = read_state(project_id, env)
    if not state["previous"]:
        raise DeployError("there is no previous release to roll back to")
    _write_state(project_id, env, current=state["previous"], previous=state["current"])
    dep = _record(project_id, env, "", state["previous"], "manual_rollback", "rolled back by a person")
    return {**dep, "state": read_state(project_id, env)}


def list_deployments(project_id: str) -> list[dict]:
    return store.list_deployments(project_id)


def environment(project_id: str, env: str = "staging") -> dict:
    _check_env(env)
    return {"env": env, "state": read_state(project_id, env)}
