"""Upgrade safety for the GitHub repo check.

Loading an existing project.yaml uses the lenient rule, so a deployment saved under an older rule keeps loading.
Creating a project and changing its repo (POST and PATCH) keep the strict rule.
"""

import shutil

import pytest
import yaml
from fastapi.testclient import TestClient

from factory import config
from factory.api import app
from factory.config import GITHUB_REPO_ERROR, normalize_github_repo

client = TestClient(app)
LONG_OWNER = "a" * 80 + "/app"  # longer than the strict 39-character owner, within the legacy 100


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path / "data"))
    projects = tmp_path / "projects"
    shutil.copytree(config.REPO_ROOT / "projects", projects)
    monkeypatch.setenv("FACTORY_PROJECTS_DIR", str(projects))
    return projects


def _legacy(folder, pid, repo):
    (folder / pid).mkdir()
    text = yaml.safe_dump({"id": pid, "name": "Legacy", "github": {"repo": repo, "labels": ["factory"]}})
    (folder / pid / "project.yaml").write_text(text, encoding="utf-8")


# --- legacy files keep loading ---------------------------------------------------------------------------

def test_a_legacy_repo_with_an_underscore_owner_still_loads(_env):
    _legacy(_env, "legacy-us", "my_org/app")
    assert config.load_projects(_env)["legacy-us"].github.repo == "my_org/app"


def test_a_legacy_repo_with_a_long_owner_still_loads(_env):
    _legacy(_env, "legacy-long", LONG_OWNER)
    assert config.load_projects(_env)["legacy-long"].github.repo == LONG_OWNER


def test_a_legacy_project_keeps_working_after_a_patch(_env):
    _legacy(_env, "legacy-long", LONG_OWNER)
    response = client.patch("/projects/legacy-long/github", json={"push": True})
    assert response.status_code == 200, response.text
    assert config.load_projects(_env)["legacy-long"].github.push is True


@pytest.mark.parametrize("repo", [
    "https://user:pass@github.com/acme/app", "https://gitlab.com/acme/app", "../x", "owner/..", "./app",
    "acme/app?x=1", "acme/app\x01",
])
def test_the_lenient_load_still_refuses_credentials_hosts_dots_and_control_characters(_env, repo):
    _legacy(_env, "bad-legacy", repo)
    loaded = config.load_projects(_env)
    assert "bad-legacy" not in loaded  # skipped: the file is refused, and the others still load


# --- strict on create and on a new repo ---------------------------------------------------------------------

def test_creating_a_project_with_the_long_owner_is_still_refused(_env):
    response = client.post("/projects", json={"id": "long-owner", "name": "Long", "github_repo": LONG_OWNER})
    assert response.status_code == 422 and response.json()["detail"] == GITHUB_REPO_ERROR
    assert not (_env / "long-owner").exists()


def test_patching_a_new_repo_with_the_long_owner_is_still_refused(_env):
    response = client.patch("/projects/demo-alpha/github", json={"repo": LONG_OWNER})
    assert response.status_code == 422 and response.json()["detail"] == GITHUB_REPO_ERROR
    assert config.load_projects(_env)["demo-alpha"].github is None


# --- the owner pattern: an underscore is allowed (EMU accounts), the rest of the rule is unchanged --------

def test_the_strict_rule_accepts_an_underscore_in_the_owner():
    assert normalize_github_repo("user_shortcode/app") == "user_shortcode/app"


@pytest.mark.parametrize("repo", ["_user/app", "user_/app/x", "-user/app", "user./app"])
def test_the_strict_rule_still_refuses_other_owner_shapes(repo):
    with pytest.raises(ValueError) as excinfo:
        normalize_github_repo(repo)
    assert str(excinfo.value) == GITHUB_REPO_ERROR


def test_the_lenient_rule_accepts_the_legacy_owner_characters_and_length():
    assert normalize_github_repo("my.org/app", legacy=True) == "my.org/app"
    assert normalize_github_repo(LONG_OWNER, legacy=True) == LONG_OWNER
    with pytest.raises(ValueError):
        normalize_github_repo("../app", legacy=True)
