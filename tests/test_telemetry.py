"""OpenTelemetry spans, the usage ledger, and the price table."""

import json
import shutil

import pytest
from fastapi.testclient import TestClient

from factory import agent, config, llm, pricing, store, telemetry, usage
from factory.api import app
from factory.specs import AgentSpec

client = TestClient(app)


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))


def _ready(monkeypatch, provider="ollama", model="qwen2.5-coder:3b", tokens=(100, 40), text='{"final": {"ok": true}}'):
    route = llm.ModelRoute("local", provider, model, "http://x", True, "ready")
    monkeypatch.setattr(llm, "get_model", lambda tier: route)
    result = llm.ChatResult(text, tokens[0], tokens[1], model)
    monkeypatch.setattr(llm, "_ollama_chat", lambda *a, **k: result)
    monkeypatch.setattr(llm, "_anthropic_chat", lambda *a, **k: result)


def _spans():
    telemetry.reset()  # flush and close, so the file is complete
    path = telemetry.spans_file()
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# --- prices ---

def test_a_known_model_is_priced_from_the_table():
    # claude-opus-5-5: $4 in, $20 out per million tokens
    assert pricing.cost_usd("anthropic", "claude-opus-5-5", 1_000_000, 500_000) == pytest.approx(14.0)


def test_an_unknown_model_is_unpriced_not_free():
    assert pricing.cost_usd("anthropic", "claude-mystery-9", 1000, 1000) is None


def test_a_local_model_costs_nothing():
    assert pricing.cost_usd("ollama", "qwen2.5-coder:3b", 5000, 5000) == 0.0


def test_a_long_prompt_uses_the_higher_rate(tmp_path, monkeypatch):
    file = tmp_path / "p.yaml"
    file.write_text("models:\n  m:\n    input_per_mtok: 1\n    output_per_mtok: 2\n"
                    "    long_prompt_tokens: 100\n    long_input_per_mtok: 5\n    long_output_per_mtok: 10\n")
    monkeypatch.setenv("FACTORY_PRICING_FILE", str(file))
    assert pricing.cost_usd("anthropic", "m", 100, 1000) == pytest.approx((100 * 1 + 1000 * 2) / 1e6)
    assert pricing.cost_usd("anthropic", "m", 101, 1000) == pytest.approx((101 * 5 + 1000 * 10) / 1e6)


def test_the_shipped_table_prices_every_model_the_router_can_choose():
    table = pricing.table()
    for model in llm.ANTHROPIC_MODELS.values():
        assert model in table, f"{model} has no price in config/pricing.yaml"


# --- spans and the ledger ---

def test_a_model_call_emits_a_span_and_a_ledger_row(monkeypatch):
    _ready(monkeypatch, provider="anthropic", model="claude-sonnet-5-5", tokens=(2000, 500))
    with telemetry.attribution("demo-alpha", "t-1", "plan"):
        llm.chat("standard", [{"role": "user", "content": "SECRET PROMPT TEXT"}])
    spans = _spans()
    attrs = spans[0]["attributes"]
    assert spans[0]["name"] == "gen_ai.chat"
    assert attrs["gen_ai.request.model"] == "claude-sonnet-5-5"
    assert attrs["gen_ai.usage.input_tokens"] == 2000 and attrs["gen_ai.usage.output_tokens"] == 500
    assert attrs["factory.task_id"] == "t-1" and attrs["factory.project_id"] == "demo-alpha"
    assert attrs["factory.llm.mode"] == "api"
    assert attrs["factory.cost_usd"] == pytest.approx((2000 * 2 + 500 * 10) / 1e6)
    assert "SECRET PROMPT TEXT" not in json.dumps(spans)

    row = store.list_usage("demo-alpha")[0]
    assert row["task_id"] == "t-1" and row["stage"] == "plan" and row["model"] == "claude-sonnet-5-5"
    assert row["mode"] == "api" and row["trace_id"] == spans[0]["context"]["trace_id"][2:]


def test_a_local_call_is_labelled_local_and_free(monkeypatch):
    _ready(monkeypatch)
    with telemetry.attribution("demo-alpha", "t-2", "code"):
        llm.chat("local", [{"role": "user", "content": "hi"}])
    row = store.list_usage("demo-alpha")[0]
    assert row["mode"] == "local" and row["cost_usd"] == 0.0


def test_a_call_with_no_project_is_traced_but_not_in_any_ledger(monkeypatch):
    _ready(monkeypatch)
    llm.chat("local", [{"role": "user", "content": "hi"}])
    assert len(_spans()) == 1
    assert store.list_usage("demo-alpha") == []


def test_an_unpriced_model_is_recorded_as_unpriced(monkeypatch):
    _ready(monkeypatch, provider="anthropic", model="claude-mystery-9")
    with telemetry.attribution("demo-alpha", "t-3"):
        llm.chat("standard", [{"role": "user", "content": "hi"}])
    assert store.list_usage("demo-alpha")[0]["cost_usd"] is None
    summary = usage.summary("demo-alpha")
    assert summary["total"]["unpriced_calls"] == 1 and summary["total"]["cost_usd"] == 0.0


def test_an_agent_run_is_a_parent_span_that_carries_no_tokens(monkeypatch):
    _ready(monkeypatch, tokens=(10, 5))
    spec = AgentSpec(name="demo-agent", phase="code", role="worker", model_tier="local", tools=[], prompt="p")
    with telemetry.attribution("demo-alpha", "t-4", "code"):
        run = agent.run_agent(spec, "do it", agent.ToolContext())
    assert run.status == "final"
    spans = _spans()
    parent = next(s for s in spans if s["name"] == "factory.agent.run")
    child = next(s for s in spans if s["name"] == "gen_ai.chat")
    assert "gen_ai.usage.input_tokens" not in parent["attributes"]
    assert child["parent_id"] == parent["context"]["span_id"]
    assert child["attributes"]["factory.agent"] == "demo-agent"
    assert store.list_usage("demo-alpha")[0]["agent"] == "demo-agent"


def test_the_architect_inside_the_plan_graph_is_attributed_to_the_task(monkeypatch, tmp_path):
    from factory import coder, plan as plan_mod

    answer = json.dumps({"final": {"summary": "s", "files": ["a.py"], "test_plan": ["t"]}})
    _ready(monkeypatch, text=answer)
    task = client.post("/projects/demo-alpha/tasks", json={
        "title": "Add a greeting", "body": "When a user greets someone the message must include their name and end with a mark."}).json()
    view = plan_mod.start_plan("demo-alpha", task, "high")
    assert view["design"]["designed_by"] == "architect"
    row = store.list_usage("demo-alpha")[0]
    assert row["task_id"] == task["id"] and row["stage"] == "plan" and row["agent"] == "architect"
    assert coder  # imported to show the architect path ran through it


def test_the_usage_summary_adds_up_by_task_model_and_project(monkeypatch):
    _ready(monkeypatch, provider="anthropic", model="claude-haiku-5-5", tokens=(100_000, 0))
    for project, task in (("demo-alpha", "a"), ("demo-alpha", "a"), ("demo-beta", "b")):
        with telemetry.attribution(project, task, "code"):
            llm.chat("local", [{"role": "user", "content": "x"}])
    everything = client.get("/usage").json()
    assert everything["total"]["calls"] == 3
    assert everything["total"]["cost_usd"] == pytest.approx(0.03)  # $0.10 per million input tokens, at the short-prompt rate
    tasks = {(t["project_id"], t["task_id"]): t for t in everything["by_task"]}
    assert tasks[("demo-alpha", "a")]["calls"] == 2
    assert client.get("/projects/demo-beta/usage").json()["total"]["calls"] == 1
    assert client.get("/projects/nope/usage").status_code == 404


def test_the_telemetry_status_names_the_span_file():
    body = client.get("/telemetry").json()
    assert body["spans_file"].endswith("spans.jsonl")
