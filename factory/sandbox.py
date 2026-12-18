"""Sandbox: where submitted code runs before it can be merged or deployed.

Two modes, chosen by FACTORY_SANDBOX:

  docker   (default) the copy of the worktree is mounted read-only into a container from
           docker/sandbox/Dockerfile, which runs as user nobody with:
             --network none        no network at all
             --read-only           the root filesystem cannot be written
             --tmpfs /tmp          a small scratch space, gone when the container stops
             --cap-drop ALL, --security-opt no-new-privileges
             --memory 512m --cpus 1 --pids-limit 128
           and no host environment variables are passed in. If Docker is not running,
           the run is REFUSED. It never falls back to a weaker mode on its own.
  process  the stage 4 hardening: a copy, `python -I`, a clean environment and a time
           limit. NOT a security boundary. Use only when Docker is unavailable and you
           have decided that.

Both modes copy the worktree first, without .git, and delete the copy afterwards.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from factory import store

TIMEOUT = 60  # seconds per test run
OUTPUT_TAIL = 1500  # characters of test output kept for a person to read
SKIP_NAMES = {".git", ".pytest_cache", "__pycache__"}
KEEP_ENV = ["PATH", "SYSTEMROOT", "WINDIR", "COMSPEC"]
PYTEST_ARGS = ["-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"]
DEFAULT_IMAGE = "syntra-oss-sandbox:1"


class SandboxError(Exception):
    """The sandbox cannot run. The task waits; nothing is run another way."""


def mode() -> str:
    name = os.environ.get("FACTORY_SANDBOX", "docker").strip().lower() or "docker"
    if name not in ("docker", "process"):
        raise SandboxError(f"FACTORY_SANDBOX must be 'docker' or 'process', not '{name}'")
    return name


def _copy_tree(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in SKIP_NAMES or item.is_symlink():
            continue
        if item.is_dir():
            _copy_tree(item, dst / item.name)
        elif item.is_file():
            shutil.copy2(item, dst / item.name)


def docker_available() -> bool:
    try:
        result = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def _clean_env(home: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TEMP": str(home),
        "TMP": str(home),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    })
    return env


def _tail(text: str) -> str:
    return text.strip()[-OUTPUT_TAIL:]


def _run_process(work: Path, home: Path) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            [sys.executable, "-I", *PYTEST_ARGS],
            cwd=work, env=_clean_env(home), capture_output=True, text=True,
            timeout=TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"sandbox: tests timed out after {TIMEOUT} seconds"
    return result.returncode == 0, _tail(result.stdout + result.stderr)


def _run_docker(work: Path) -> tuple[bool, str]:
    if not docker_available():
        raise SandboxError("Docker is not running; the sandbox refuses to run code without it")
    image = os.environ.get("FACTORY_SANDBOX_IMAGE", DEFAULT_IMAGE)
    name = f"factory-sbx-{uuid.uuid4().hex[:12]}"
    command = [
        "docker", "run", "--rm", "--name", name,
        "--network", "none", "--read-only",
        "--tmpfs", "/tmp:size=64m,mode=1777",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--memory", "512m", "--cpus", "1", "--pids-limit", "128",
        "-v", f"{work}:/work:ro", "-w", "/work",
        image, "python", *PYTEST_ARGS,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "kill", name], capture_output=True, check=False)
        return False, f"sandbox: tests timed out after {TIMEOUT} seconds (container stopped)"
    output = result.stdout + result.stderr
    if result.returncode == 125 or "Unable to find image" in output:
        raise SandboxError(f"sandbox image '{image}' is missing or docker failed: {_tail(output)[-300:]}")
    return result.returncode == 0, _tail(output)


def run_tests(worktree: Path) -> tuple[bool, str]:
    """Run the tests on a sandboxed copy of the worktree. Returns (passed, output tail)."""
    selected = mode()
    root = store.data_dir() / "sandbox" / uuid.uuid4().hex
    work = root / "work"
    home = root / "home"
    try:
        _copy_tree(worktree, work)
        home.mkdir(parents=True, exist_ok=True)
        if selected == "docker":
            return _run_docker(work)
        return _run_process(work, home)
    finally:
        shutil.rmtree(root, ignore_errors=True)
