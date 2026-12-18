"""Models per stage: a playbook step can choose the model tier its agents run on.

The choice is a tier from llm.TIERS, never a model ID. It changes which model the step's agents
call and nothing else: no tools, no risk tier, no gate.
"""

import shutil
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from factory import agent, coder, config, llm, playbook, pipeline
from factory import plan as plan_mod
from factory.api import app
from factory.specs import AgentSpec

client = TestClient(app)
PID = "demo-alpha"
BODY = "Say hello to the user by name, so the greeting reads naturally on screen."
REPLY = '{"final": {"summary": "Add a greeting.", "files": ["polite.py"], "test_plan": ["ok"]}}'


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path / "data"))
    projects = tmp_path / "projects"
    shutil.copytree(config.REPO_ROOT / "projects", projects)
    monkeypatch.setenv("FACTORY_PROJECTS_DIR", str(projects))


def _step(sid, action, extra=""):
    return f"id: {sid}\naction: {action}" + (f"\n{extra}" if extra else "")


FULL = [_step(a, a) for a in ("intake", "plan", "code", "review", "merge", "deploy", "observe")]


def _book(*steps):
    return "\n".join(["name: custom", "steps:"] + ["  - " + s.replace("\n", "\n    ") for s in steps])


# --- parse, validate, round-trip --------------------------------------------------------

def test_a_step_can_name_a_model_tier_and_the_default_is_none():
    text = _book(_step("intake", "intake", "model_tier: premium"), _step("plan", "plan"))
    book = playbook.parse(text)
    assert book.step("intake").model_tier == "premium"
    assert book.step("plan").model_tier is None


@pytest.mark.parametrize("tier", ["local", "standard", "premium", "frontier"])
def test_every_model_tier_is_accepted(tier):
    assert playbook.parse(_book(_step("intake", "intake", f"model_tier: {tier}"))).step("intake").model_tier == tier


@pytest.mark.parametrize("tier", ["low", "critical", "claude-opus-5-5", "gpt-4o", "Premium", ""])
def test_a_tier_that_is_not_a_model_tier_is_refused(tier):
    text = _book(_step("intake", "intake", f"model_tier: '{tier}'"))
    with pytest.raises(playbook.PlaybookError, match="model_tier"):
        playbook.parse(text)


def test_the_refusal_names_the_tiers_it_accepts():
    with pytest.raises(playbook.PlaybookError) as err:
        playbook.parse(_book(_step("intake", "intake", "model_tier: gpt-4o")))
    assert "local, standard, premium, frontier" in str(err.value)


def test_model_tier_round_trips_through_dump_and_write_for():
    text = _book(_step("intake", "intake", "model_tier: standard"), _step("plan", "plan", "model_tier: frontier"),
                 *FULL[2:])
    book = playbook.parse(text)
    again = playbook.parse(playbook.dump(book))
    assert again == book
    assert [s.model_tier for s in again.steps][:2] == ["standard", "frontier"]
    assert playbook.write_for(PID, text).step("plan").model_tier == "frontier"
    assert playbook.load_for(PID)[0].step("intake").model_tier == "standard"
    assert playbook.parse(playbook.dump(playbook.load_for(PID)[0])).step("intake").model_tier == "standard"


def test_the_view_shows_the_chosen_tier_for_each_step():
    view = playbook.parse(_book(_step("intake", "intake", "model_tier: local"), _step("plan", "plan"))).view()
    assert [s["model_tier"] for s in view["steps"]] == ["local", None]


# --- the override reaches the model call -------------------------------------------------

class Recorder:
    """Stands in for llm.chat: records the tier of each call and answers with a final result."""

    def __init__(self, reply=REPLY):
        self.tiers: list[str] = []
        self.reply = reply

    def __call__(self, tier, messages, timeout=180.0, schema=None):
        self.tiers.append(tier)
        return llm.ChatResult(self.reply, 5, 5, f"model-for-{tier}")


def _tester(tier="local"):
    return AgentSpec(name="tester", phase="code", role="worker", model_tier=tier, tools=[], prompt="x")


def test_the_override_replaces_the_agent_tier_for_its_run_only(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(llm, "chat", recorder)
    with agent.tier_override("premium"):
        run = agent.run_agent(_tester("local"), "task", agent.ToolContext())
    assert recorder.tiers == ["premium"]
    assert run.model == "model-for-premium"  # the model actually used is recorded
    agent.run_agent(_tester("local"), "task", agent.ToolContext())
    assert recorder.tiers == ["premium", "local"]


def test_without_an_override_the_agent_keeps_its_own_tier(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(llm, "chat", recorder)
    agent.run_agent(_tester("standard"), "task", agent.ToolContext())
    with agent.tier_override(None):
        agent.run_agent(_tester("standard"), "task", agent.ToolContext())
    assert recorder.tiers == ["standard", "standard"]


def test_an_override_that_is_not_a_tier_is_refused():
    with pytest.raises(ValueError):
        with agent.tier_override("claude-opus-5-5"):
            pass


def test_a_playbook_step_sends_its_tier_to_the_architect_and_then_lets_go(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(llm, "chat", recorder)
    monkeypatch.setattr(coder, "model_ready", lambda tier="local": True)
    client.put(f"/projects/{PID}/playbook/models", json={"steps": {"plan": "premium"}})
    task = client.post(f"/projects/{PID}/tasks", json={"title": "Add polite greeting", "body": BODY}).json()
    pipeline.advance(PID, task["id"], max_steps=2)  # intake, then plan: the architect runs here
    assert recorder.tiers == ["premium"]
    assert agent.active_tier() is None  # the override ends with the step


# --- GET and PUT ------------------------------------------------------------------------

def test_get_lists_each_step_with_its_agent_tier_and_route():
    body = client.get(f"/projects/{PID}/playbook/models").json()
    assert body["source"] == "default"
    steps = {s["step_id"]: s for s in body["steps"]}
    assert list(steps) == ["intake", "plan", "code", "review", "merge", "deploy", "observe"]
    plan = steps["plan"]
    assert plan["action"] == "plan" and plan["agent"] == "architect"
    assert plan["agent_tier"] and plan["model_tier"] is None and plan["effective_tier"] == plan["agent_tier"]
    assert set(plan["route"]) == {"provider", "model", "mode", "ready", "reason"}
    assert steps["review"]["agent"] is None and steps["review"]["route"] is None
    assert body["tiers"] == list(llm.TIERS)
    assert set(body["routes"]["tiers"]) == set(llm.TIERS)


def test_get_never_returns_a_key_value(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-do-not-leak-123")
    body = client.get(f"/projects/{PID}/playbook/models").text
    assert "sk-test-do-not-leak-123" not in body
    route = client.get(f"/projects/{PID}/playbook/models").json()["routes"]["tiers"]["premium"]
    assert route["ready"] is True and route["provider"] == "anthropic"


def test_put_sets_only_the_model_tier_of_the_named_steps():
    before = client.get(f"/projects/{PID}/playbook").json()["playbook"]["steps"]
    resp = client.put(f"/projects/{PID}/playbook/models",
                      json={"steps": {"plan": "premium", "intake": "local", "code": None}})
    assert resp.status_code == 200
    body = resp.json()
    tiers = {s["step_id"]: s["model_tier"] for s in body["steps"]}
    assert tiers["plan"] == "premium" and tiers["intake"] == "local" and tiers["code"] is None
    assert {s["step_id"]: s["effective_tier"] for s in body["steps"]}["plan"] == "premium"
    assert body["source"] == "project"

    after = client.get(f"/projects/{PID}/playbook").json()["playbook"]["steps"]
    assert [(s["id"], s["action"], s["agent"], s["description"], s["next"]) for s in after] == \
        [(s["id"], s["action"], s["agent"], s["description"], s["next"]) for s in before]
    assert {s["id"]: s["model_tier"] for s in after}["plan"] == "premium"


def test_put_cannot_change_anything_but_model_tier():
    original = yaml.safe_load(client.get(f"/projects/{PID}/playbook").json()["yaml"])
    client.put(f"/projects/{PID}/playbook/models", json={"steps": {"review": "frontier", "deploy": "standard"}})
    saved = yaml.safe_load(Path(playbook.project_file(PID)).read_text(encoding="utf-8"))
    for before, after in zip(original["steps"], saved["steps"]):
        after = {k: v for k, v in after.items() if k != "model_tier"}
        assert after == before
    assert [s["id"] for s in saved["steps"]] == [s["id"] for s in original["steps"]]
    assert saved["name"] == original["name"] and saved.get("version") == original.get("version")


def test_put_with_an_unknown_tier_is_refused_and_nothing_is_saved():
    before = client.get(f"/projects/{PID}/playbook/models").json()
    resp = client.put(f"/projects/{PID}/playbook/models", json={"steps": {"plan": "gpt-4o"}})
    assert resp.status_code == 422 and "model_tier" in resp.json()["detail"]
    assert client.get(f"/projects/{PID}/playbook/models").json() == before


def test_put_with_an_unknown_step_is_404_and_nothing_is_saved():
    before = client.get(f"/projects/{PID}/playbook/models").json()
    resp = client.put(f"/projects/{PID}/playbook/models", json={"steps": {"ghost": "premium"}})
    assert resp.status_code == 404 and "ghost" in resp.json()["detail"]
    assert client.get(f"/projects/{PID}/playbook/models").json() == before


def test_models_endpoints_are_404_for_an_unknown_project():
    assert client.get("/projects/nope/playbook/models").status_code == 404
    assert client.put("/projects/nope/playbook/models", json={"steps": {}}).status_code == 404


def test_put_logs_the_change_like_the_playbook_save():
    from factory import events

    seq = events.log.since(0)[-1]["seq"] if events.log.since(0) else 0
    client.put(f"/projects/{PID}/playbook/models", json={"steps": {"plan": "local"}})
    logged = [e for e in events.log.since(seq) if e.get("kind") == "playbook_saved"]
    assert logged and logged[-1]["status"] == "models"


# --- the plan and code API routes use the playbook's tier too -----------------------------

def test_resuming_a_plan_through_the_answers_route_uses_the_plan_step_tier(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(llm, "chat", recorder)
    monkeypatch.setattr(coder, "model_ready", lambda tier="local": True)
    client.put(f"/projects/{PID}/playbook/models", json={"steps": {"plan": "premium"}})
    task = client.post(f"/projects/{PID}/tasks", json={"title": "Add polite greeting", "body": "Users want it."}).json()
    base = f"/projects/{PID}/tasks/{task['id']}/plan"
    assert client.post(base).json()["status"] == "needs_answers"  # a thin task pauses before the architect
    assert recorder.tiers == []
    client.post(f"{base}/answers", json={"answers": [BODY, "The greeting reads well."]})  # the design step runs here
    assert recorder.tiers == ["premium"]
    assert agent.active_tier() is None


def test_tier_for_action_reads_the_projects_playbook():
    client.put(f"/projects/{PID}/playbook/models", json={"steps": {"plan": "premium", "intake": "local"}})
    assert playbook.tier_for_action(PID, "plan") == "premium"
    assert playbook.tier_for_action(PID, "intake") == "local"
    assert playbook.tier_for_action(PID, "code") is None  # no tier chosen: each agent keeps its own
    assert playbook.tier_for_action(PID, "no-such-action") is None


# --- the design readiness check uses the architect's own tier -------------------------------

def test_the_readiness_check_uses_the_architects_tier_unless_a_step_chose_one(monkeypatch):
    seen = []
    monkeypatch.setattr(coder, "model_ready", lambda tier="local": seen.append(tier) or False)
    state = {"title": "Add greeting", "body": "", "risk_tier": "low", "requirements": ["Acceptance: x"]}
    plan_mod.design(state)
    assert seen == [coder._spec("architect").model_tier]  # no override: the spec's tier, as before
    with agent.tier_override("premium"):
        plan_mod.design(state)
    assert seen[-1] == "premium"


def test_without_an_architect_spec_the_readiness_check_falls_back_to_local(monkeypatch):
    seen = []

    def no_spec(name):
        raise coder.CoderError(f"no agent spec named '{name}'")

    monkeypatch.setattr(coder, "_spec", no_spec)
    monkeypatch.setattr(coder, "model_ready", lambda tier="local": seen.append(tier) or False)
    plan_mod.design({"title": "Add greeting", "body": "", "risk_tier": "low", "requirements": ["x"]})
    assert seen == ["local"]


# --- the factory room has the table ----------------------------------------------------

def test_factory_room_has_the_models_per_stage_table():
    html = (config.REPO_ROOT / "factory" / "static" / "factory_room.html").read_text(encoding="utf-8")
    for element_id in ("models-table", "models-body", "models-save", "models-status"):
        assert f'id="{element_id}"' in html
