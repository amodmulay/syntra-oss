"""Every test runs with no model unless it asks for one, so the suite is deterministic."""

import pytest


@pytest.fixture(autouse=True)
def _no_model(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "none")
