"""Stage 4 workspace: a git repo per project, and one git worktree per task.

Each project gets its own repo under data/repos/<project>. Each task works in its own
worktree on its own branch, factory/<task-id>. Two tasks never touch the same files,
and no project's files are visible to another project.

Stage 4 has no sandbox yet. The Docker daemon is not running on this machine, so tests
run in a plain subprocess. Only the changes this repo's own API accepts are written
into a worktree, and they are checked by the path rules below. Do not point this at
code you have not read until a sandbox stage lands.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

from factory import store

GIT_IDENTITY = ["-c", "user.name=AI Factory", "-c", "user.email=factory@localhost"]
TEST_TIMEOUT_SECONDS = 60
MAX_FILE_CHARS = 50_000

DEMO_FILES = {
    "greeting.py": 'def greet(name):\n    return f"Hello, {name}!"\n',
    "test_greeting.py": (
        "from greeting import greet\n\n\n"
        "def test_greet():\n"
        '    assert greet("Ada") == "Hello, Ada!"\n'
    ),
}


class WorkspaceError(Exception):
    pass


def _git(args: list[str], cwd: Path) -> str:
    result = subprocess.run(
        ["git", *GIT_IDENTITY, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise WorkspaceError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def repo_path(project_id: str) -> Path:
    return store.data_dir() / "repos" / project_id


def ensure_repo(project_id: str) -> Path:
    """Create the project's repo with a small demo codebase, once."""
    path = repo_path(project_id)
    if (path / ".git").exists():
        return path
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "main"], cwd=path)
    for name, content in DEMO_FILES.items():
        (path / name).write_text(content, encoding="utf-8")
    _git(["add", "-A"], cwd=path)
    _git(["commit", "-q", "-m", "Initial demo codebase"], cwd=path)
    return path


def worktree_path(project_id: str, task_id: str) -> Path:
    return store.data_dir() / "worktrees" / project_id / task_id


def create_worktree(project_id: str, task_id: str) -> Path:
    """One branch and one worktree per task. Reuses them if they already exist."""
    repo = ensure_repo(project_id)
    path = worktree_path(project_id, task_id)
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(["worktree", "add", "-q", "-b", f"factory/{task_id}", str(path), "main"], cwd=repo)
    return path


def check_relative(relative: str) -> None:
    """Only plain relative paths. No absolute paths, drives, '..', or .git.

    Checked with both Windows and POSIX rules. On Windows, "/etc/passwd" is not
    "absolute" to Path alone, so the root and drive of each flavour are checked too.
    """
    if not relative or "\x00" in relative:
        raise WorkspaceError(f"path not allowed: {relative!r}")
    for flavour in (PureWindowsPath(relative), PurePosixPath(relative)):
        if flavour.is_absolute() or flavour.drive or flavour.root:
            raise WorkspaceError(f"path not allowed: {relative!r}")
        if ".." in flavour.parts or ".git" in flavour.parts:
            raise WorkspaceError(f"path not allowed: {relative!r}")


def safe_target(worktree: Path, relative: str) -> Path:
    check_relative(relative)
    target = (worktree / relative).resolve()
    if worktree.resolve() not in target.parents:
        raise WorkspaceError(f"path escapes the worktree: {relative}")
    return target


def write_change(worktree: Path, change: dict) -> str:
    if len(change["content"]) > MAX_FILE_CHARS:
        raise WorkspaceError(f"file too large: {change['path']}")
    target = safe_target(worktree, change["path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(change["content"], encoding="utf-8")
    return change["path"]


def run_tests(worktree: Path) -> tuple[bool, str]:
    """Run pytest in the worktree. Returns (passed, last part of the output)."""
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"],
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=TEST_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"tests timed out after {TEST_TIMEOUT_SECONDS} seconds"
    output = (result.stdout + result.stderr).strip()
    return result.returncode == 0, output[-1500:]


def commit_all(worktree: Path, message: str) -> str:
    """Commit everything in the worktree. If nothing changed, return HEAD without a commit."""
    _git(["add", "-A"], cwd=worktree)
    if not _git(["status", "--porcelain"], cwd=worktree):
        return _git(["rev-parse", "HEAD"], cwd=worktree)
    _git(["commit", "-q", "-m", message], cwd=worktree)
    return _git(["rev-parse", "HEAD"], cwd=worktree)


def remove_worktree(project_id: str, task_id: str) -> None:
    """Used by tests to clean up. The branch stays, so the work is never lost."""
    path = worktree_path(project_id, task_id)
    if path.exists():
        _git(["worktree", "remove", "--force", str(path)], cwd=repo_path(project_id))
    shutil.rmtree(path, ignore_errors=True)
