"""Stage 1 tests: agent specs are read from Markdown and checked."""

import pytest
from fastapi.testclient import TestClient

from factory.api import app
from factory.specs import load_agents, parse_spec

client = TestClient(app)

GOOD = """---
name: sample-agent
phase: intake
role: worker
model_tier: local
tools: [read_file]
skills: []
---
Do the thing.
"""


def test_parse_valid_spec():
    spec = parse_spec(GOOD)
    assert spec.name == "sample-agent"
    assert spec.tools == ["read_file"]
    assert spec.prompt == "Do the thing."


@pytest.mark.parametrize(
    "text",
    [
        GOOD.replace("phase: intake", "phase: deploy-everything"),
        GOOD.replace("model_tier: local", "model_tier: gpt-9000"),
        GOOD.replace("name: sample-agent", "name: Bad Name"),
        "no front matter here",
    ],
)
def test_invalid_specs_are_rejected(text):
    with pytest.raises(Exception):
        parse_spec(text)


def test_shipped_agents_load():
    agents = load_agents()
    assert "intake-triage" in agents
    assert agents["intake-triage"].phase == "intake"


def test_agents_endpoint_lists_shipped_agent():
    names = {a["name"] for a in client.get("/agents").json()}
    assert "intake-triage" in names
