"""Project ids the factory reserves for itself are refused, with a clear 422 (phase U1)."""

import pytest
from fastapi.testclient import TestClient

from factory import config
from factory.api import app

BODY = {"name": "Reserved test", "github_repo": "octo-org/repo-one"}


@pytest.mark.parametrize("project_id", sorted(config.RESERVED_IDS))
def test_api_refuses_a_reserved_project_id(project_id):
    response = TestClient(app).post("/projects", json={**BODY, "id": project_id})
    assert response.status_code == 422
    assert "reserved" in response.text


def test_create_project_refuses_a_reserved_id_before_writing_anything(tmp_path):
    with pytest.raises(config.ReservedProjectId):
        config.create_project({"id": "checkpoints", "name": "Collides", "github": {"repo": "octo-org/repo-one"}},
                              folder=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_the_reserved_list_is_the_agreed_one():
    assert config.RESERVED_IDS == {"auth", "accounts", "checkpoints", "inbox", "releases", "envs", "remotes",
                                   "repos", "run", "sandbox", "ollama", "telemetry"}
