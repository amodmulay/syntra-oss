"""Sandbox tests: submitted code runs on a copy, with a clean environment and a time limit."""

import os
from pathlib import Path

import pytest

from factory import sandbox, store


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))


def _worktree(tmp_path: Path, test_source: str) -> Path:
    work = tmp_path / "wt"
    work.mkdir()
    (work / "test_probe.py").write_text(test_source, encoding="utf-8")
    return work


def test_a_passing_test_passes_in_the_sandbox(tmp_path):
    work = _worktree(tmp_path, "def test_ok():\n    assert 1 + 1 == 2\n")
    passed, output = sandbox.run_tests(work)
    assert passed, output


def test_a_failing_test_fails_in_the_sandbox(tmp_path):
    work = _worktree(tmp_path, "def test_bad():\n    assert 1 == 2\n")
    passed, output = sandbox.run_tests(work)
    assert not passed
    assert "assert" in output


def test_secrets_in_the_parent_environment_are_not_visible(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET_DEMO_ALPHA", "do-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "do-not-leak")
    work = _worktree(
        tmp_path,
        "import os\n\n\ndef test_no_secrets():\n"
        "    assert 'WEBHOOK_SECRET_DEMO_ALPHA' not in os.environ\n"
        "    assert 'ANTHROPIC_API_KEY' not in os.environ\n",
    )
    passed, output = sandbox.run_tests(work)
    assert passed, output


def test_the_sandbox_home_is_not_the_users_home(tmp_path):
    work = _worktree(
        tmp_path,
        "import os\n\n\ndef test_home_is_sandbox():\n"
        f"    assert os.environ['HOME'] != {str(Path.home())!r}\n",
    )
    passed, output = sandbox.run_tests(work)
    assert passed, output


def test_a_hung_test_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "TIMEOUT", 3)
    work = _worktree(tmp_path, "import time\n\n\ndef test_hang():\n    time.sleep(30)\n")
    passed, output = sandbox.run_tests(work)
    assert not passed
    assert "timed out" in output


def test_the_git_folder_is_not_copied(tmp_path):
    work = _worktree(
        tmp_path,
        "from pathlib import Path\n\n\ndef test_no_git():\n"
        "    assert not (Path(__file__).parent / '.git').exists()\n",
    )
    (work / ".git").mkdir()
    (work / ".git" / "config").write_text("x", encoding="utf-8")
    passed, output = sandbox.run_tests(work)
    assert passed, output


def test_the_sandbox_copy_is_deleted_afterwards(tmp_path):
    work = _worktree(tmp_path, "def test_ok():\n    assert True\n")
    sandbox.run_tests(work)
    leftover = list((store.data_dir() / "sandbox").glob("*")) if (store.data_dir() / "sandbox").exists() else []
    assert leftover == []
