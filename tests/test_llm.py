"""Model routing: the config switch picks a backend, and keys never leave the environment."""

import pytest
from fastapi.testclient import TestClient

from factory import llm
from factory.api import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("FACTORY_OLLAMA_URL", "FACTORY_OLLAMA_MODEL", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_default_is_ollama(monkeypatch):
    monkeypatch.delenv("FACTORY_LLM_PROVIDER", raising=False)
    monkeypatch.setattr(llm, "ollama_reachable", lambda url, timeout=0.5: False)
    route = llm.get_model("local")
    assert route.provider == "ollama"
    assert route.model == llm.DEFAULT_OLLAMA_MODEL
    assert route.ready is False


def test_none_is_no_model(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "none")
    route = llm.get_model("standard")
    assert route.provider == "none"
    assert route.ready is False
    assert route.model is None


def test_ollama_not_running_is_reported_not_faked(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "ollama")
    monkeypatch.setattr(llm, "ollama_reachable", lambda url, timeout=0.5: False)
    route = llm.get_model("local")
    assert route.provider == "ollama"
    assert route.ready is False
    assert "no ollama server" in route.reason


def test_ollama_running_is_ready(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("FACTORY_OLLAMA_MODEL", "qwen2.5-coder")
    monkeypatch.setattr(llm, "ollama_reachable", lambda url, timeout=0.5: True)
    route = llm.get_model("local")
    assert route.ready is True
    assert route.model == "qwen2.5-coder"
    assert route.endpoint == llm.DEFAULT_OLLAMA_URL


def test_anthropic_without_a_key_is_not_ready(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "anthropic")
    route = llm.get_model("premium")
    assert route.ready is False
    assert route.model == "claude-opus-5-5"
    assert "not set" in route.reason


def test_anthropic_tiers_map_to_the_current_models(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "anthropic")
    expected = {
        "local": "claude-haiku-5-5",
        "standard": "claude-sonnet-5-5",
        "premium": "claude-opus-5-5",
        "frontier": "claude-fable-5-2",
    }
    for tier, model in expected.items():
        assert llm.get_model(tier).model == model


def test_a_key_is_checked_but_never_returned(monkeypatch):
    secret = "sk-test-not-a-real-key-123"
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
    assert llm.get_model("standard").ready is True
    body = client.get("/llm").text
    assert secret not in body
    assert "ANTHROPIC_API_KEY" not in body


def test_unknown_provider_is_refused(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "openai")
    with pytest.raises(ValueError):
        llm.get_model("standard")
    assert client.get("/llm").status_code == 503


def test_unknown_tier_is_refused():
    with pytest.raises(ValueError):
        llm.get_model("godlike")


def test_llm_route_lists_every_tier():
    view = client.get("/llm").json()
    assert set(view["tiers"]) == set(llm.TIERS)
