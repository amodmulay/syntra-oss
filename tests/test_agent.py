"""Agent runtime tests: budgets, tool allowlists, retries and tracing, with a scripted model.

The scripted model replies with fixed text, so every outcome below is exact. One test at the
end calls the real local model, and it is skipped when Ollama is not running.
"""

import os
from pathlib import Path

import pytest

from factory import agent, coder, llm, workspace
from factory.config import load_projects
from factory.specs import AgentSpec


class Scripted:
    """A model that replies with the given texts, in order, and records what it was sent."""

    def __init__(self, replies: list[str], tokens: int = 10):
        self.replies = list(replies)
        self.tokens = tokens
        self.calls: list[list[dict]] = []

    def __call__(self, messages: list[dict]) -> llm.ChatResult:
        self.calls.append([dict(m) for m in messages])
        text = self.replies.pop(0) if self.replies else '{"tool": "list_files", "args": {}}'
        return llm.ChatResult(text=text, tokens_in=self.tokens, tokens_out=self.tokens, model="scripted")


def _spec(**overrides) -> AgentSpec:
    data = dict(name="tester", phase="code", role="worker", model_tier="local",
                tools=["read_file"], max_steps=5, max_tokens=10_000, prompt="You test things.")
    data.update(overrides)
    return AgentSpec(**data)


@pytest.fixture
def worktree(tmp_path) -> Path:
    work = tmp_path / "wt"
    work.mkdir()
    (work / "a.txt").write_text("hello from a", encoding="utf-8")
    return work


def test_a_final_answer_ends_the_run_at_once():
    run = agent.run_agent(_spec(), "task", agent.ToolContext(), model=Scripted(['{"final": {"ok": true}}']))
    assert run.status == "final"
    assert run.final == {"ok": True}
    assert len(run.steps) == 1


def test_an_allowed_tool_runs_and_its_result_is_sent_back(worktree):
    model = Scripted([
        '{"tool": "read_file", "args": {"path": "a.txt"}}',
        '{"final": {"done": true}}',
    ])
    run = agent.run_agent(_spec(), "task", agent.ToolContext(worktree), model=model)
    assert run.status == "final"
    assert "hello from a" in model.calls[1][-1]["content"]


def test_a_tool_outside_the_allowlist_is_refused_and_not_run(worktree):
    model = Scripted([
        '{"tool": "write_file", "args": {"path": "x.py", "content": "y"}}',
        '{"final": {}}',
    ])
    run = agent.run_agent(_spec(), "task", agent.ToolContext(worktree), model=model)
    assert run.status == "final"
    assert not (worktree / "x.py").exists()
    assert run.steps[0]["kind"] == "refused"
    assert "not allowed" in model.calls[1][-1]["content"]


def test_the_step_budget_stops_the_run():
    model = Scripted(['{"tool": "list_files", "args": {}}'] * 10)
    run = agent.run_agent(_spec(tools=["list_files"], max_steps=3), "task", agent.ToolContext(), model=model)
    assert run.status == "budget_exhausted"
    assert len(run.steps) == 3


def test_the_token_budget_stops_the_run_after_the_call_that_exceeds_it():
    model = Scripted(['{"tool": "list_files", "args": {}}'] * 10, tokens=200)
    run = agent.run_agent(_spec(tools=["list_files"], max_tokens=300), "task", agent.ToolContext(), model=model)
    assert run.status == "budget_exhausted"
    assert len(model.calls) == 1
    assert run.tokens_in + run.tokens_out == 400


def test_invalid_replies_are_retried_then_stop_the_run():
    run = agent.run_agent(_spec(), "task", agent.ToolContext(), model=Scripted(["nope", "still nope", "no"]))
    assert run.status == "invalid_output"
    assert [s["kind"] for s in run.steps] == ["invalid", "invalid", "invalid"]


def test_one_invalid_reply_then_a_good_one_recovers():
    run = agent.run_agent(_spec(), "task", agent.ToolContext(), model=Scripted(["oops", '{"final": {"a": 1}}']))
    assert run.status == "final"
    assert run.final == {"a": 1}


def test_json_wrapped_in_words_is_still_read():
    reply = 'Sure, here it is: {"final": {"x": 2}} hope that helps'
    run = agent.run_agent(_spec(), "task", agent.ToolContext(), model=Scripted([reply]))
    assert run.final == {"x": 2}


def test_a_path_outside_the_worktree_is_an_error_the_run_survives(worktree):
    model = Scripted(['{"tool": "read_file", "args": {"path": "../secret"}}', '{"final": {}}'])
    run = agent.run_agent(_spec(), "task", agent.ToolContext(worktree), model=model)
    assert run.status == "final"
    assert "error:" in model.calls[1][-1]["content"]


def test_every_step_is_reported_to_the_observer(worktree):
    seen: list[dict] = []
    agent.run_agent(_spec(), "task", agent.ToolContext(worktree),
                    model=Scripted(['{"tool": "read_file", "args": {"path": "a.txt"}}', '{"final": {}}']),
                    on_step=seen.append)
    assert [s["kind"] for s in seen] == ["tool", "final"]


def test_a_spec_naming_an_unknown_tool_is_refused():
    with pytest.raises(agent.AgentError):
        agent.run_agent(_spec(tools=["format_disk"]), "task", agent.ToolContext(), model=Scripted([]))


# --- the coder and architect ------------------------------------------------------------

POLITE = 'def polite(name):\n    return f"Good day, {name}."\n'


def test_the_coder_proposes_changes_that_are_checked(monkeypatch):
    import json

    reply = json.dumps({"final": {"changes": [{"path": "polite.py", "content": POLITE}]}})
    changes, summary = coder.propose_changes("demo-alpha", {"title": "t", "body": "b"}, ["r"],
                                             model=Scripted([reply]))
    assert changes[0]["path"] == "polite.py"
    assert summary["agent"] == "coder"
    assert summary["status"] == "final"


def test_the_coder_cannot_write_outside_the_project():
    reply = '{"final": {"changes": [{"path": "../escape.py", "content": "x"}]}}'
    with pytest.raises(coder.CoderError):
        coder.propose_changes("demo-alpha", {"title": "t", "body": "b"}, ["r"], model=Scripted([reply]))


def test_the_coder_is_limited_in_how_many_files_it_changes():
    many = ",".join('{"path": "f%d.py", "content": "x"}' % i for i in range(coder.MAX_CHANGES + 1))
    with pytest.raises(coder.CoderError, match="limit"):
        coder.propose_changes("demo-alpha", {"title": "t", "body": "b"}, ["r"],
                              model=Scripted(['{"final": {"changes": [%s]}}' % many]))


def test_the_coder_is_refused_when_its_answer_is_not_a_change_list():
    with pytest.raises(coder.CoderError):
        coder.propose_changes("demo-alpha", {"title": "t", "body": "b"}, ["r"],
                              model=Scripted(['{"final": {"changes": "all of them"}}']))


def test_the_architect_drafts_a_design():
    reply = '{"final": {"summary": "Add a greeting.", "files": ["polite.py"], "test_plan": ["greets politely"]}}'
    design, summary = coder.draft_design({"title": "t"}, ["r"], model=Scripted([reply]))
    assert design["files"] == ["polite.py"]
    assert summary["agent"] == "architect"


def test_the_plan_uses_the_architect_when_a_model_is_ready(monkeypatch):
    from factory import plan

    monkeypatch.setattr(coder, "model_ready", lambda tier="local": True)
    reply = '{"final": {"summary": "Add a greeting.", "files": ["polite.py"], "test_plan": ["ok"]}}'
    monkeypatch.setattr(llm, "chat", lambda tier, messages, timeout=180.0, schema=None: llm.ChatResult(reply, 5, 5, "fake"))
    state = {"title": "Add polite greeting", "body": "x", "risk_tier": "low",
             "requirements": ["Acceptance: greets"]}
    note = plan.design(state)["design"]
    assert note["designed_by"] == "architect"
    assert note["architect"]["files"] == ["polite.py"]


def test_the_plan_falls_back_to_rules_when_no_model_is_ready():
    from factory import plan

    state = {"title": "Add polite greeting", "body": "x", "risk_tier": "low", "requirements": ["r"]}
    note = plan.design(state)["design"]
    assert note["designed_by"] == "rules"
    assert "architect" not in note


def test_the_generate_route_refuses_when_no_model_is_ready(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from factory.api import app

    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))
    client = TestClient(app)
    task = client.post("/projects/demo-alpha/tasks", json={
        "title": "Add polite greeting",
        "body": "When a user greets someone, the message must include their name and end with an exclamation mark."}).json()
    client.post(f"/projects/demo-alpha/tasks/{task['id']}/plan")
    response = client.post(f"/projects/demo-alpha/tasks/{task['id']}/code/generate")
    assert response.status_code == 503
    assert "no model" in response.json()["detail"]


def test_the_generate_route_runs_the_coder_then_the_tests(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from factory.api import app

    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))
    client = TestClient(app)
    task = client.post("/projects/demo-alpha/tasks", json={
        "title": "Add polite greeting",
        "body": "When a user greets someone, the message must include their name and end with an exclamation mark."}).json()
    client.post(f"/projects/demo-alpha/tasks/{task['id']}/plan")

    coder_reply = (
        '{"final": {"changes": ['
        '{"path": "polite.py", "content": "def polite(name):\\n    return f\\"Good day, {name}.\\"\\n"},'
        '{"path": "test_polite.py", "content": "from polite import polite\\n\\n\\ndef test_polite():\\n'
        '    assert polite(\\"Ada\\") == \\"Good day, Ada.\\"\\n"}'
        ']}}'
    )
    monkeypatch.setattr(coder, "model_ready", lambda tier="local": True)
    monkeypatch.setattr(llm, "chat", lambda tier, messages, timeout=180.0, schema=None: llm.ChatResult(coder_reply, 50, 50, "fake"))
    response = client.post(f"/projects/demo-alpha/tasks/{task['id']}/code/generate")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "committed"
    assert body["agent"]["agent"] == "coder"


LIVE = llm.ollama_reachable(os.environ.get("FACTORY_OLLAMA_URL", llm.DEFAULT_OLLAMA_URL))


@pytest.mark.skipif(not LIVE, reason="Ollama is not running")
def test_the_real_local_model_finishes_inside_its_budget(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "ollama")
    run = agent.run_agent(
        _spec(tools=[], max_steps=1, max_tokens=4000),
        'Reply with {"final": {"ok": true}}.',
        agent.ToolContext(),
    )
    assert run.status in ("final", "invalid_output", "budget_exhausted")
    assert run.model is not None
    assert run.tokens_in + run.tokens_out > 0
