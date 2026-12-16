"""Process sandbox: where submitted code is run. Used before any model-written code runs.

What it does:
- copies the task worktree into a fresh folder under data/sandbox/, without .git
- runs pytest with `python -I` (no user site, no PYTHON* variables)
- gives the run a clean environment: no inherited variables except the system path,
  and HOME/TEMP pointing into the sandbox folder, so secrets in the parent environment
  are not visible to the code under test
- kills the run after TIMEOUT seconds and deletes the copy afterwards

What it does NOT do: it is not a security boundary. The code still runs as this user,
with this user's file and network access. A process cannot stop a determined program
from reading files you can read. Docker (`SANDBOX=docker`) is the real boundary, and it
is planned, but the Docker daemon is not running on this machine yet, so it is not wired.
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


def _copy_tree(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in SKIP_NAMES or item.is_symlink():
            continue
        if item.is_dir():
            _copy_tree(item, dst / item.name)
        elif item.is_file():
            shutil.copy2(item, dst / item.name)


def _clean_env(home: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "TEMP": str(home),
            "TMP": str(home),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
        }
    )
    return env


def run_tests(worktree: Path) -> tuple[bool, str]:
    """Run the tests on a sandboxed copy of the worktree. Returns (passed, output tail)."""
    root = store.data_dir() / "sandbox" / uuid.uuid4().hex
    work = root / "work"
    home = root / "home"
    try:
        _copy_tree(worktree, work)
        home.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            [sys.executable, "-I", "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"],
            cwd=work,
            env=_clean_env(home),
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"sandbox: tests timed out after {TIMEOUT} seconds"
    finally:
        shutil.rmtree(root, ignore_errors=True)
    output = (result.stdout + result.stderr).strip()
    return result.returncode == 0, output[-OUTPUT_TAIL:]
