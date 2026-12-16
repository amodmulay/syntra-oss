"""Stage 6 tests: releases are built from main, staging points at them, and a failed smoke check rolls back."""

import json

import pytest
from fastapi.testclient import TestClient

from factory import deploy, workspace
from factory.api import app

client = TestClient(app)
BROKEN_GREETING = 'def greet(name):\n    return f"Hi {name}"\n'


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))


def _main_head(project_id: str) -> str:
    return workspace._git(["rev-parse", "main"], cwd=workspace.ensure_repo(project_id))


def _commit_on_main(project_id: str, path: str, content: str) -> None:
    repo = workspace.ensure_repo(project_id)
    (repo / path).write_text(content, encoding="utf-8")
    workspace.commit_all(repo, f"change {path}")


def test_a_good_main_is_built_and_deployed_to_staging():
    response = client.post("/projects/demo-alpha/deployments")
    assert response.status_code == 201, response.text
    dep = response.json()
    assert dep["status"] == "deployed"
    assert dep["smoke"] == "passed"
    assert dep["release_id"] == _main_head("demo-alpha")[:12]

    state = client.get("/projects/demo-alpha/environments/staging").json()["state"]
    assert state["current"] == dep["release_id"]
    assert state["previous"] is None

    release = deploy.release_dir("demo-alpha", dep["release_id"])
    assert (release / "greeting.py").exists()
    manifest = json.loads((release / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["sha"] == _main_head("demo-alpha")
    assert "greeting.py" in manifest["files"]


def test_deploying_the_same_head_again_is_unchanged():
    client.post("/projects/demo-alpha/deployments")
    again = client.post("/projects/demo-alpha/deployments").json()
    assert again["status"] == "unchanged"


def test_a_broken_release_rolls_back_to_the_previous_one():
    good = client.post("/projects/demo-alpha/deployments").json()
    _commit_on_main("demo-alpha", "greeting.py", BROKEN_GREETING)

    bad = client.post("/projects/demo-alpha/deployments").json()
    assert bad["status"] == "rolled_back"
    assert "assert" in bad["smoke"]

    state = client.get("/projects/demo-alpha/environments/staging").json()["state"]
    assert state["current"] == good["release_id"]
    # The bad release is kept on disk for a person to look at.
    assert deploy.release_dir("demo-alpha", bad["release_id"]).exists()


def test_a_first_deploy_that_fails_leaves_nothing_live():
    _commit_on_main("demo-beta", "greeting.py", BROKEN_GREETING)
    dep = client.post("/projects/demo-beta/deployments").json()
    assert dep["status"] == "failed"
    state = client.get("/projects/demo-beta/environments/staging").json()["state"]
    assert state == {"current": None, "previous": None}


def test_manual_rollback_returns_to_the_previous_release():
    first = client.post("/projects/demo-alpha/deployments").json()
    _commit_on_main("demo-alpha", "extra.py", "X = 1\n")
    second = client.post("/projects/demo-alpha/deployments").json()
    assert second["status"] == "deployed"

    rolled = client.post("/projects/demo-alpha/environments/staging/rollback").json()
    assert rolled["state"]["current"] == first["release_id"]
    assert rolled["status"] == "manual_rollback"


def test_rollback_with_nothing_to_return_to_is_refused():
    client.post("/projects/demo-alpha/deployments")
    response = client.post("/projects/demo-alpha/environments/staging/rollback")
    assert response.status_code == 409


def test_a_file_that_does_not_compile_stops_the_build():
    _commit_on_main("demo-beta", "broken.py", "def oops(:\n")
    response = client.post("/projects/demo-beta/deployments")
    assert response.status_code == 422
    assert "broken.py" in response.json()["detail"]
    state = client.get("/projects/demo-beta/environments/staging").json()["state"]
    assert state["current"] is None


def test_production_is_not_defined_and_is_refused():
    response = client.get("/projects/demo-alpha/environments/production")
    assert response.status_code == 400
    response = client.post("/projects/demo-alpha/deployments", json={"env": "production"})
    assert response.status_code == 400


def test_deployments_are_listed_in_order():
    client.post("/projects/demo-alpha/deployments")
    _commit_on_main("demo-alpha", "extra.py", "X = 1\n")
    client.post("/projects/demo-alpha/deployments")
    listed = client.get("/projects/demo-alpha/deployments").json()
    assert [d["status"] for d in listed] == ["deployed", "deployed"]
