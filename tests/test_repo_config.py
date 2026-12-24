"""Phase A of the Git stage: a required, validated GitHub repository, the git settings, and their API.

Nothing here reaches the network: GitHub reads go through a fake, and no test clones, pushes or writes to GitHub.
"""

import re
import shutil

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from factory import config, events, github_api, github_issues, pipeline
from factory.api import app
from factory.config import GITHUB_REPO_ERROR, GithubConfig, normalize_github_repo

client = TestClient(app)
SENTINEL = "ghp_SENTINEL_PHASE_A_DO_NOT_LEAK_98765"
PID = "repo-alpha"  # env suffix REPO_ALPHA
REQUIRED = "a Git repository is required (github.com owner/name)"
INVALID = "repository must be a github.com owner/name; no credentials, other hosts or '..'"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path / "data"))
    projects = tmp_path / "projects"
    shutil.copytree(config.REPO_ROOT / "projects", projects)
    monkeypatch.setenv("FACTORY_PROJECTS_DIR", str(projects))
    # Our own shell's tokens must never change what a test sees.
    for name in ("GITHUB_TOKEN", "GITHUB_WRITE_TOKEN", "GITHUB_TOKEN_REPO_ALPHA", "GITHUB_WRITE_TOKEN_REPO_ALPHA"):
        monkeypatch.delenv(name, raising=False)
    return projects


@pytest.fixture(autouse=True)
def _fresh_connector_state():
    github_issues._state.clear()
    yield
    github_issues._state.clear()


@pytest.fixture
def fake_github(monkeypatch):
    """Records every GitHub read. Any read is a test failure unless a test expects it."""
    calls = []

    def fetch(url, headers, token):
        calls.append(url)
        return 200, {}, b"[]"

    monkeypatch.setattr(github_issues, "_fetch", fetch)
    return calls


def _yaml(_env, pid):
    return yaml.safe_load((_env / pid / "project.yaml").read_text(encoding="utf-8"))


def _create(pid=PID, **extra):
    body = {"id": pid, "name": "Repo alpha", "github_repo": "acme/alpha", **extra}
    return client.post("/projects", json=body)


# --- normalize_github_repo ----------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("acme/app", "acme/app"),
    ("https://github.com/acme/app", "acme/app"),
    ("https://github.com/acme/app.git", "acme/app"),
    ("acme/app.git", "acme/app"),
    ("https://github.com/acme/app/", "acme/app"),
    ("https://github.com/Acme-Org/my_repo.v2", "Acme-Org/my_repo.v2"),
    ("a" * 39 + "/" + "b" * 100, "a" * 39 + "/" + "b" * 100),
])
def test_normalize_accepts_owner_name_and_github_urls(value, expected):
    assert normalize_github_repo(value) == expected


@pytest.mark.parametrize("value", [
    "", "   ", " acme/app", "acme/app ", "acme/app\n", "acme\tapp/x", "acme/app\x00", "acme/app\x7f",
    "http://github.com/acme/app", "file:///etc/passwd", "ssh://git@github.com/acme/app",
    "git@github.com:acme/app.git", "ext::sh -c touch /tmp/x", "https://user:pass@github.com/acme/app",
    "https://user@github.com/acme/app", "https://github.com:443/acme/app", "https://gitlab.com/acme/app",
    "https://github.com.evil.com/acme/app", "https://evil.com/github.com/acme/app", "https://github.com",
    "https://github.com/", "https://github.com/acme/app?x=1", "https://github.com/acme/app#frag",
    "https://github.com/acme/app/tree/main", "https://github.com/acme/%2e%2e", "acme/%2e%2e", "%2e%2e",
    "owner/..", "../x", "../user", ".", "..", "...", "./app", "acme/.", "acme/.git", "acme/...",
    "acme", "acme/", "acme/app/extra", "/acme/app", "acme//app", "-acme/app", "acme/" + "b" * 101,
    "a" * 40 + "/app", "acme/app\\x", "acme/app:1", "acme/app@v1", "acme/app%20",
])
def test_normalize_refuses_everything_else_with_one_fixed_message(value):
    with pytest.raises(ValueError) as excinfo:
        normalize_github_repo(value)
    assert str(excinfo.value) == GITHUB_REPO_ERROR == INVALID


def test_github_config_stores_the_normalized_repo():
    assert GithubConfig(repo="https://github.com/acme/app.git").repo == "acme/app"
    with pytest.raises(ValidationError):
        GithubConfig(repo="https://gitlab.com/acme/app")


def test_open_prs_needs_push_in_the_model():
    with pytest.raises(ValidationError, match="open_prs needs push"):
        GithubConfig(repo="acme/app", open_prs=True)
    assert GithubConfig(repo="acme/app", push=True, open_prs=True).open_prs is True


# --- creating a project: the repository is required ----------------------------------------------

def test_a_new_project_without_a_repo_is_refused_with_the_exact_message(_env):
    response = client.post("/projects", json={"id": "no-repo", "name": "No repo"})
    assert response.status_code == 422
    assert response.json()["detail"] == REQUIRED
    assert not (_env / "no-repo").exists()


def test_a_blank_repo_counts_as_missing(_env):
    response = client.post("/projects", json={"id": "blank-repo", "name": "Blank", "github_repo": ""})
    assert response.status_code == 422 and response.json()["detail"] == REQUIRED


@pytest.mark.parametrize("repo", ["http://github.com/acme/app", "../user", "owner/..", "acme app"])
def test_an_invalid_repo_is_refused_with_the_fixed_message(repo, _env):
    response = _create(github_repo=repo)
    assert response.status_code == 422
    assert response.json()["detail"] == INVALID
    assert not (_env / PID).exists()


def test_a_long_repo_with_credentials_gets_the_fixed_message_and_is_not_echoed(_env):
    secret_bearing = "https://user:" + SENTINEL + "@github.com/acme/" + "a" * 400
    response = _create(github_repo=secret_bearing)
    assert response.status_code == 422
    assert response.json()["detail"] == INVALID
    assert SENTINEL not in response.text
    assert not (_env / PID).exists()


def test_patch_with_a_long_repo_with_credentials_gets_the_fixed_message_and_is_not_echoed(_env):
    secret_bearing = "https://user:" + SENTINEL + "@github.com/acme/" + "a" * 400
    response = client.patch("/projects/demo-alpha/github", json={"repo": secret_bearing})
    assert response.status_code == 422
    assert response.json()["detail"] == INVALID
    assert SENTINEL not in response.text
    assert config.load_projects(_env)["demo-alpha"].github is None


def test_creating_a_project_makes_no_network_call(fake_github):
    assert _create(github_mode="issues", github_push=True).status_code == 201
    assert fake_github == []


def test_the_new_project_form_defaults_to_git_only_with_no_write_settings(_env):
    assert _create().status_code == 201
    block = _yaml(_env, PID)["github"]
    assert block == {"repo": "acme/alpha", "labels": ["factory"], "mode": "git_only", "push": False,
                     "open_prs": False, "ci": {"enabled": False, "template": "python-pytest",
                                               "python_version": "3.12", "test_command": "pytest"},
                     "autopilot": block["autopilot"]}
    assert block["autopilot"]["enabled"] is False and block["autopilot"]["allowed_labelers"] == []


def test_the_api_stores_the_normalized_repo_and_the_chosen_settings(_env):
    response = _create(github_repo="https://github.com/acme/alpha.git", github_mode="issues",
                       github_push=True, github_open_prs=True, ci_enabled=True)
    assert response.status_code == 201
    block = _yaml(_env, PID)["github"]
    assert (block["repo"], block["mode"], block["push"], block["open_prs"], block["ci"]["enabled"]) == (
        "acme/alpha", "issues", True, True, True)


def test_open_prs_without_push_is_refused_on_create(_env):
    response = _create(github_open_prs=True)
    assert response.status_code == 422
    assert "open_prs needs push" in response.json()["detail"]
    assert not (_env / PID).exists()


def test_a_legacy_project_without_a_github_block_still_loads(_env):
    assert config.load_projects(_env)["demo-alpha"].github is None
    assert client.get("/projects/demo-alpha").json()["github"] is None


def test_a_yaml_with_only_repo_and_labels_loads_as_issues_mode_with_safe_defaults(_env):
    folder = _env / "legacy-gh"
    folder.mkdir()
    (folder / "project.yaml").write_text(
        "id: legacy-gh\nname: Legacy\ngithub:\n  repo: acme/app\n  labels: [factory]\n", encoding="utf-8")
    github = config.load_projects(_env)["legacy-gh"].github
    assert (github.repo, github.labels, github.mode, github.push, github.open_prs, github.ci.enabled) == (
        "acme/app", ["factory"], "issues", False, False, False)


def test_a_yaml_with_open_prs_and_no_push_does_not_load(_env):
    folder = _env / "bad-prs"
    folder.mkdir()
    (folder / "project.yaml").write_text(
        "id: bad-prs\nname: Bad\ngithub:\n  repo: acme/app\n  open_prs: true\n", encoding="utf-8")
    # A broken file is skipped and logged by id (test_config_write.py), so the others still load.
    assert "bad-prs" not in config.load_projects(_env)
    assert "demo-alpha" in config.load_projects(_env)


# --- PATCH /projects/{id}/github ----------------------------------------------------------------

def test_patch_changes_only_the_fields_sent(_env):
    _create(github_labels=["factory", "ai"])
    before = _yaml(_env, PID)["github"]
    response = client.patch(f"/projects/{PID}/github", json={"push": True})
    assert response.status_code == 200
    after = _yaml(_env, PID)["github"]
    assert after["push"] is True
    assert {k: v for k, v in after.items() if k != "push"} == {k: v for k, v in before.items() if k != "push"}
    assert response.json()["push"] is True and response.json()["labels"] == ["factory", "ai"]


def test_patch_ci_merges_into_the_ci_block(_env):
    _create()
    client.patch(f"/projects/{PID}/github", json={"ci": {"python_version": "3.13"}})
    client.patch(f"/projects/{PID}/github", json={"ci": {"enabled": True}})
    ci = _yaml(_env, PID)["github"]["ci"]
    assert ci == {"enabled": True, "template": "python-pytest", "python_version": "3.13", "test_command": "pytest"}


def test_patch_turns_on_open_prs_only_together_with_push(_env):
    _create()
    response = client.patch(f"/projects/{PID}/github", json={"open_prs": True})
    assert response.status_code == 422 and "open_prs needs push" in response.json()["detail"]
    assert _yaml(_env, PID)["github"]["open_prs"] is False  # nothing was saved
    assert client.patch(f"/projects/{PID}/github", json={"push": True, "open_prs": True}).status_code == 200


@pytest.mark.parametrize("body", [
    {"mode": "pull"},
    {"ci": {"python_version": "3.9"}},
    {"ci": {"test_command": "rm -rf /"}},
    {"ci": {"template": "free text"}},
    {"token": SENTINEL},
    {"labels": []},
    {"labels": ["factory,ai"]},
])
def test_patch_refuses_invalid_values_and_unknown_fields(body, _env):
    _create()
    before = _yaml(_env, PID)["github"]
    response = client.patch(f"/projects/{PID}/github", json=body)
    assert response.status_code == 422
    assert _yaml(_env, PID)["github"] == before


def test_patch_on_an_unknown_project_is_404():
    assert client.patch("/projects/no-such-project/github", json={"push": True}).status_code == 404


def test_patch_refuses_a_different_repo_on_a_project_that_has_one(_env):
    _create()
    response = client.patch(f"/projects/{PID}/github", json={"repo": "acme/other"})
    assert response.status_code == 422
    assert _yaml(_env, PID)["github"]["repo"] == "acme/alpha"


def test_patch_creates_the_block_of_a_legacy_project_when_a_repo_is_given(_env):
    response = client.patch("/projects/demo-alpha/github", json={"repo": "https://github.com/acme/demo"})
    assert response.status_code == 200
    assert response.json()["configured"] is True and response.json()["repo"] == "acme/demo"
    assert response.json()["mode"] == "git_only"
    assert config.load_projects(_env)["demo-alpha"].github.repo == "acme/demo"


def test_patch_on_a_legacy_project_without_a_repo_is_refused(_env):
    response = client.patch("/projects/demo-alpha/github", json={"push": True})
    assert response.status_code == 422 and response.json()["detail"] == REQUIRED
    assert config.load_projects(_env)["demo-alpha"].github is None


def test_patch_logs_an_event_with_field_names_only(_env):
    _create()
    client.patch(f"/projects/{PID}/github", json={"push": True})
    saved = [e for e in events.log.since(0) if e["kind"] == "github_settings" and e["run_id"] == PID]
    assert saved and saved[-1]["changed"] == ["push"]


# --- token presence: only yes or no, never the value ----------------------------------------------

def test_write_token_present_has_no_shared_fallback(_env, monkeypatch):
    _create()
    monkeypatch.setenv("GITHUB_WRITE_TOKEN", SENTINEL)
    assert client.get(f"/projects/{PID}/connectors").json()["github"]["write_token_present"] is False
    assert github_api.write_token_for(PID) is None


def test_write_token_present_is_true_only_for_the_project_own_variable(_env, monkeypatch):
    _create()
    monkeypatch.setenv("GITHUB_WRITE_TOKEN_REPO_ALPHA", SENTINEL)
    github = client.get(f"/projects/{PID}/connectors").json()["github"]
    assert github["write_token_present"] is True
    assert github["read_token_present"] is False
    assert github_api.write_token_for("repo-alpha") == SENTINEL


def test_the_read_token_keeps_its_own_then_shared_fallback(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "shared-value")
    assert github_api.token_for(PID) == "shared-value"
    monkeypatch.setenv("GITHUB_TOKEN_REPO_ALPHA", "own-value")
    assert github_api.token_for(PID) == "own-value"
    assert github_issues.token_for(PID) == "own-value"  # the re-export still works


def test_the_connector_view_has_the_settings_and_no_token_value(_env, monkeypatch):
    _create(github_mode="issues", github_push=True)
    monkeypatch.setenv("GITHUB_TOKEN_REPO_ALPHA", SENTINEL)
    github = client.get(f"/projects/{PID}/connectors").json()["github"]
    assert github["mode"] == "issues" and github["push"] is True and github["open_prs"] is False
    assert github["ci"]["enabled"] is False and github["read_token_present"] is True
    assert github["write_token_present"] is False
    assert SENTINEL not in str(github)


def test_a_sentinel_token_never_appears_in_any_response_event_or_file(_env, monkeypatch, fake_github):
    monkeypatch.setenv("GITHUB_TOKEN", SENTINEL)
    monkeypatch.setenv("GITHUB_TOKEN_REPO_ALPHA", SENTINEL)
    monkeypatch.setenv("GITHUB_WRITE_TOKEN_REPO_ALPHA", SENTINEL)
    texts = [
        _create(github_mode="issues", github_push=True).text,
        client.patch(f"/projects/{PID}/github", json={"ci": {"enabled": True}}).text,
        client.patch(f"/projects/{PID}/github", json={"open_prs": True}).text,
        client.get(f"/projects/{PID}").text,
        client.get("/projects").text,
        client.get(f"/projects/{PID}/connectors").text,
        client.get("/events?after=0").text,
        (_env / PID / "project.yaml").read_text(encoding="utf-8"),
    ]
    for text in texts:
        assert SENTINEL not in text


# --- pipeline and sync: a git-only project is never read from GitHub -----------------------------

def test_a_git_only_project_is_skipped_by_the_pipeline_sync(_env, fake_github):
    assert _create().status_code == 201  # git only by default
    pipeline.run_once()
    assert fake_github == []


def test_an_issues_project_is_still_synced_by_the_pipeline(_env, fake_github):
    assert _create(github_mode="issues").status_code == 201
    pipeline.run_once()
    assert len(fake_github) == 1


def test_the_sync_endpoint_refuses_a_git_only_project(_env, fake_github):
    _create()
    response = client.post(f"/projects/{PID}/connectors/github/sync")
    assert response.status_code == 422
    assert "git only" in response.json()["detail"]
    assert fake_github == []


# --- the factory room form and settings panel ------------------------------------------------------

@pytest.mark.parametrize("needle", [
    'id="p-form"', 'name="github_repo" id="p-repo" required',
    'placeholder="owner/name or https://github.com/owner/name"', 'id="p-mode"', 'name="github_mode" value="issues"',
    'name="github_mode" value="git_only" checked', 'id="p-labels-field"', 'id="p-push"', 'id="p-open-prs"',
    'id="p-ci"', "never to or force-pushing your default branch", "GITHUB_WRITE_TOKEN_&lt;PROJECT&gt;",
    'id="ps-form"', 'id="ps-project"', 'id="ps-status"', 'id="ps-repo"', 'id="ps-mode-issues"', 'id="ps-mode-git"',
    'id="ps-labels"', 'id="ps-push"', 'id="ps-open-prs"', 'id="ps-ci"', 'id="ps-python"', 'id="ps-save"', 'id="ps-msg"',
])
def test_the_factory_room_has_the_git_form_and_settings_ids(needle):
    assert needle in client.get("/factory-room").text


def test_the_factory_room_sends_the_settings_with_patch():
    html = client.get("/factory-room").text
    assert 'send("PATCH", `/projects/${id}/github`' in html
    assert 'value="git_only" checked' in html  # the create form defaults to git only


# --- honesty and safety of the settings: nothing is pushed yet, and a 422 never echoes a value ---

def test_the_factory_room_says_the_github_settings_are_saved_and_nothing_is_pushed_yet():
    html = client.get("/factory-room").text
    assert html.count("Nothing is pushed to GitHub yet.") == 2  # the create form and the settings panel
    assert "CI files are not generated yet" in html
    assert "it pushes factory/* branches" not in html  # the old claim
    assert "Git only (branches, commits, push)" not in html  # the old label
    assert "Set up GitHub Actions CI (preview and apply come in a later step)" not in html


def test_a_validation_error_never_echoes_the_offending_value(_env):
    patched = client.patch("/projects/demo-alpha/github", json={"write_token": SENTINEL})
    assert patched.status_code == 422
    assert SENTINEL not in patched.text
    created = client.post("/projects", json={"id": "Bad_" + SENTINEL, "name": "X", "github_repo": "acme/app"})
    assert created.status_code == 422
    assert SENTINEL not in created.text
