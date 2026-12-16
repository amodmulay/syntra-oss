"""Docker sandbox tests: the container has no network, a read-only filesystem, no root, and refuses to run without Docker."""

from pathlib import Path

import pytest

from factory import sandbox

pytestmark = pytest.mark.skipif(not sandbox.docker_available(), reason="Docker is not running")


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FACTORY_SANDBOX", "docker")


def _worktree(tmp_path: Path, test_source: str) -> Path:
    work = tmp_path / "wt"
    work.mkdir()
    (work / "test_probe.py").write_text(test_source, encoding="utf-8")
    return work


def test_tests_run_inside_the_container(tmp_path):
    work = _worktree(tmp_path, "import os\n\n\ndef test_in_container():\n"
                               "    assert os.path.exists('/.dockerenv') or os.getcwd() == '/work'\n")
    passed, output = sandbox.run_tests(work)
    assert passed, output


def test_the_code_runs_as_nobody_not_root(tmp_path):
    work = _worktree(tmp_path, "import os\n\n\ndef test_not_root():\n    assert os.getuid() == 65534\n")
    passed, output = sandbox.run_tests(work)
    assert passed, output


def test_there_is_no_network(tmp_path):
    work = _worktree(tmp_path, (
        "import socket\n\n\ndef test_no_network():\n"
        "    try:\n"
        "        socket.create_connection(('1.1.1.1', 80), timeout=3)\n"
        "    except OSError:\n"
        "        return\n"
        "    raise AssertionError('network reachable')\n"
    ))
    passed, output = sandbox.run_tests(work)
    assert passed, output


def test_the_root_filesystem_is_read_only(tmp_path):
    work = _worktree(tmp_path, (
        "def test_read_only():\n"
        "    try:\n"
        "        open('/usr/share/evil.txt', 'w')\n"
        "    except OSError:\n"
        "        return\n"
        "    raise AssertionError('root filesystem was writable')\n"
    ))
    passed, output = sandbox.run_tests(work)
    assert passed, output


def test_the_worktree_mount_is_read_only(tmp_path):
    work = _worktree(tmp_path, (
        "def test_mount_read_only():\n"
        "    try:\n"
        "        open('/work/written.txt', 'w')\n"
        "    except OSError:\n"
        "        return\n"
        "    raise AssertionError('the mounted code was writable')\n"
    ))
    passed, output = sandbox.run_tests(work)
    assert passed, output


def test_host_secrets_are_not_passed_in(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "do-not-leak")
    monkeypatch.setenv("WEBHOOK_SECRET_DEMO_ALPHA", "do-not-leak")
    work = _worktree(tmp_path, (
        "import os\n\n\ndef test_no_host_env():\n"
        "    assert 'ANTHROPIC_API_KEY' not in os.environ\n"
        "    assert 'WEBHOOK_SECRET_DEMO_ALPHA' not in os.environ\n"
    ))
    passed, output = sandbox.run_tests(work)
    assert passed, output


def test_a_hung_container_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "TIMEOUT", 8)
    work = _worktree(tmp_path, "import time\n\n\ndef test_hang():\n    time.sleep(60)\n")
    passed, output = sandbox.run_tests(work)
    assert not passed
    assert "timed out" in output


def test_a_failing_test_is_reported(tmp_path):
    work = _worktree(tmp_path, "def test_bad():\n    assert 1 == 2\n")
    passed, output = sandbox.run_tests(work)
    assert not passed
    assert "assert" in output


def test_without_docker_the_run_is_refused_not_downgraded(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "docker_available", lambda: False)
    work = _worktree(tmp_path, "def test_ok():\n    assert True\n")
    with pytest.raises(sandbox.SandboxError, match="Docker is not running"):
        sandbox.run_tests(work)


def test_an_unknown_mode_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_SANDBOX", "vm")
    work = _worktree(tmp_path, "def test_ok():\n    assert True\n")
    with pytest.raises(sandbox.SandboxError):
        sandbox.run_tests(work)
