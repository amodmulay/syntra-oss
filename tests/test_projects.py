"""Creating projects, and running a local model server from inside the project."""

import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from factory import config, llm, localllm
from factory.api import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path / "data"))
    projects = tmp_path / "projects"
    shutil.copytree(config.REPO_ROOT / "projects", projects)
    monkeypatch.setenv("FACTORY_PROJECTS_DIR", str(projects))
    return projects


def test_a_project_is_created_with_its_own_validated_config(_env):
    response = client.post("/projects", json={
        "id": "billing", "name": "Billing", "description": "Invoices", "default_tier": "medium",
        "human_approval_from": "high", "token_budget_per_task": 50000, "github_repo": "acme/billing"})
    assert response.status_code == 201
    assert (_env / "billing" / "project.yaml").is_file()
    created = client.get("/projects/billing").json()
    assert created["risk_policy"] == {"default_tier": "medium", "human_approval_from": "high"}
    assert created["token_budget_per_task"] == 50000
    assert "billing" in [p["id"] for p in client.get("/projects").json()]
    assert client.post("/projects/billing/tasks", json={"title": "First task", "body": "x"}).status_code == 201


def test_an_existing_project_is_never_overwritten(_env):
    before = (_env / "demo-alpha" / "project.yaml").read_text(encoding="utf-8")
    assert client.post("/projects", json={"id": "demo-alpha", "name": "Hijack", "github_repo": "acme/hijack"}).status_code == 409
    assert (_env / "demo-alpha" / "project.yaml").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("bad", ["../escape", "Upper", "a", "has space", "x/y", "-lead", "a" * 41])
def test_an_unsafe_id_is_refused(bad, _env):
    assert client.post("/projects", json={"id": bad, "name": "N", "github_repo": "acme/n"}).status_code == 422
    assert sorted(p.name for p in _env.iterdir()) == ["demo-alpha", "demo-beta"]


def test_the_real_projects_folder_is_not_touched_by_tests():
    assert config.projects_dir() != config.PROJECTS_DIR


# --- the llm route reports local or API ---

def test_the_model_routes_say_local_or_api(monkeypatch):
    assert client.get("/llm").json()["mode"] == "off"
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "ollama")
    assert client.get("/llm").json()["tiers"]["local"]["mode"] == "local"
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "anthropic")
    body = client.get("/llm").json()
    assert body["mode"] == "api" and body["tiers"]["premium"]["mode"] == "api"


def test_the_backend_can_be_switched_for_this_process(monkeypatch):
    assert client.post("/llm/provider", json={"provider": "ollama"}).json()["provider"] == "ollama"
    assert client.post("/llm/provider", json={"provider": "gpt"}).status_code == 422


# --- the local model server ---

class FakeProc:
    pid = 4242
    returncode = None

    def __init__(self):
        self.alive = True
        self.terminated = False

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.terminated = True
        self.alive = False

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.alive = False


@pytest.fixture
def ollama(monkeypatch):
    state = {"up": False, "popen": [], "proc": None}
    monkeypatch.setattr(localllm, "_proc", None)
    monkeypatch.setattr(shutil, "which", lambda name: "C:/bin/ollama.exe" if name == "ollama" else None)
    monkeypatch.setattr(llm, "ollama_reachable", lambda url, timeout=0.5: state["up"])
    monkeypatch.setattr(localllm, "_installed_models", lambda: [])

    def popen(argv, **kwargs):
        state["popen"].append((argv, kwargs))
        state["proc"] = FakeProc()
        state["up"] = True
        return state["proc"]

    monkeypatch.setattr(subprocess, "Popen", popen)
    return state


def test_start_runs_a_fixed_command_with_models_kept_in_the_project(ollama, tmp_path):
    body = client.post("/llm/local/start").json()
    argv, kwargs = ollama["popen"][0]
    assert argv == ["C:/bin/ollama.exe", "serve"]
    assert kwargs["env"]["OLLAMA_MODELS"] == str(tmp_path / "data" / "ollama" / "models")
    assert kwargs["env"]["OLLAMA_HOST"] == "127.0.0.1:11434"
    assert body["started_by_factory"] is True and body["reachable"] is True


def test_start_leaves_a_running_server_alone(ollama):
    ollama["up"] = True
    body = client.post("/llm/local/start").json()
    assert ollama["popen"] == [] and body["started_by_factory"] is False


def test_stop_only_stops_a_server_the_factory_started(ollama):
    ollama["up"] = True
    assert client.post("/llm/local/stop").status_code == 409  # someone else's server
    ollama["up"] = False
    client.post("/llm/local/start")
    assert client.post("/llm/local/stop").json()["started_by_factory"] is False
    assert ollama["proc"].terminated is True


def test_start_says_how_to_install_when_ollama_is_missing(ollama, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    response = client.post("/llm/local/start")
    assert response.status_code == 424 and "ollama.com/download" in response.json()["detail"]


def test_only_this_machine_can_be_started(ollama, monkeypatch):
    monkeypatch.setenv("FACTORY_OLLAMA_URL", "http://10.0.0.5:11434")
    assert client.post("/llm/local/start").status_code == 400
    assert ollama["popen"] == []


def test_pull_needs_a_running_server_and_a_valid_model_name(ollama, monkeypatch):
    assert client.post("/llm/local/pull").status_code == 409
    ollama["up"] = True
    monkeypatch.setenv("FACTORY_OLLAMA_MODEL", "x; rm -rf /")
    assert client.post("/llm/local/pull").status_code == 400


def test_the_status_reports_what_it_sees(ollama):
    body = client.get("/llm/local").json()
    assert body["installed"] is True and body["reachable"] is False and body["model_present"] is False


def test_the_factory_room_page_wires_to_every_new_route():
    html = client.get("/factory-room").text
    for route in ("/usage", "/pipeline", "/llm/local/start", "/llm/provider", "/telemetry", "/projects", "/chat", "/playbook"):
        assert route in html
    assert 'id="c-form"' in html and 'id="pb-save"' in html
    assert 'id="p-form"' in html and 'href="/control-room"' in html
    assert "/factory-room" in client.get("/control-room").text
