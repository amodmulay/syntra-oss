"""project.yaml writes are atomic and serialised per project; a broken project.yaml is skipped, not fatal.

Every write goes through a temporary file in the project's folder and then os.replace. A PATCH holds the same
per-project lock for its read-modify-write, so two PATCHes that touch different fields both survive.
"""

import logging
import os
import shutil
import threading
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from factory import api, config
from factory.api import app

client = TestClient(app)
PID = "demo-alpha"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path / "data"))
    projects = tmp_path / "projects"
    shutil.copytree(config.REPO_ROOT / "projects", projects)
    monkeypatch.setenv("FACTORY_PROJECTS_DIR", str(projects))
    return projects


def _target(projects: Path) -> Path:
    return projects / PID / "project.yaml"


# --- a broken project.yaml is skipped, the rest still load ---------------------------------------------

def test_a_truncated_or_empty_project_yaml_does_not_break_the_others(_env, caplog):
    (_env / "truncated").mkdir()
    (_env / "truncated" / "project.yaml").write_text("id: truncated\nname: [unclosed", encoding="utf-8")
    (_env / "emptied").mkdir()
    (_env / "emptied" / "project.yaml").write_text("", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="factory.config"):
        loaded = config.load_projects(_env)
    assert PID in loaded and "truncated" not in loaded and "emptied" not in loaded
    assert "truncated" in caplog.text and "emptied" in caplog.text  # logged by id ...
    assert "unclosed" not in caplog.text  # ... never with the file's contents
    response = client.get("/projects")
    assert response.status_code == 200
    assert PID in [p["id"] for p in response.json()]


# --- atomic write: a temporary file in the same folder, then os.replace --------------------------------

def test_a_write_goes_through_a_temp_file_in_the_same_folder_then_os_replace(_env, monkeypatch):
    project = config.load_projects(_env)[PID]
    target = _target(_env)
    old = target.read_bytes()
    seen = {}
    real_replace = os.replace

    def spy(src, dst, *args, **kwargs):
        seen["src"], seen["dst"] = str(src), str(dst)
        seen["target_before"] = target.read_bytes()  # still the complete old file: nothing was written in place
        seen["tmp_text"] = Path(src).read_text(encoding="utf-8")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(config.os, "replace", spy)
    config.write_project(project.model_copy(update={"description": "changed here"}), _env)
    assert seen, "project.yaml was not written with os.replace"
    assert seen["dst"] == str(target)
    assert Path(seen["src"]).parent == target.parent
    assert seen["target_before"] == old
    assert "changed here" in seen["tmp_text"]
    assert not Path(seen["src"]).exists()
    assert "changed here" in target.read_text(encoding="utf-8")


def test_a_failed_write_leaves_the_old_file_whole_and_no_temp_file(_env, monkeypatch):
    project = config.load_projects(_env)[PID]
    target = _target(_env)
    old = target.read_bytes()

    def fail(src, dst, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(config.os, "replace", fail)
    with pytest.raises(OSError):
        config.write_project(project.model_copy(update={"description": "lost"}), _env)
    assert target.read_bytes() == old
    assert config.load_projects(_env)[PID] == project
    assert [p.name for p in target.parent.iterdir()] == ["project.yaml"]


# --- concurrent PATCHes: a per-project lock across read-modify-write -------------------------------------

def test_two_patches_that_touch_different_fields_both_survive(_env, monkeypatch):
    assert client.patch(f"/projects/{PID}/github", json={"repo": "acme/demo"}).status_code == 200
    real_write = api.write_project

    def slow_write(project, folder=None):
        time.sleep(0.2)  # widens the window: without the lock, both PATCHes read the same base
        return real_write(project, folder)

    monkeypatch.setattr(api, "write_project", slow_write)
    results = {}

    def patch_push():
        results["push"] = TestClient(app).patch(f"/projects/{PID}/github", json={"push": True}).status_code

    def patch_labels():
        results["labels"] = TestClient(app).patch(f"/projects/{PID}/github", json={"labels": ["factory", "ai"]}).status_code

    first = threading.Thread(target=patch_push)
    second = threading.Thread(target=patch_labels)
    first.start()
    time.sleep(0.05)
    second.start()
    first.join(timeout=20)
    second.join(timeout=20)
    assert results == {"push": 200, "labels": 200}
    saved = yaml.safe_load(_target(_env).read_text(encoding="utf-8"))["github"]
    assert saved["push"] is True and saved["labels"] == ["factory", "ai"]
    assert config.load_projects(_env)[PID].github.push is True


def test_the_project_lock_is_reentrant_so_a_write_inside_a_patch_does_not_deadlock(_env):
    with config.project_lock(PID):
        project = config.load_projects(_env)[PID]
        config.write_project(project, _env)  # takes the same lock again on the same thread
    assert PID in config.load_projects(_env)
