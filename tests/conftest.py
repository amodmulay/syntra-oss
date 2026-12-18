"""Every test runs with no model unless it asks for one, so the suite is deterministic."""

import pytest


@pytest.fixture(autouse=True)
def _no_model(monkeypatch):
    monkeypatch.setenv("FACTORY_LLM_PROVIDER", "none")


@pytest.fixture(autouse=True)
def _scratch_data(tmp_path, monkeypatch):
    """Tests write spans and ledgers to a scratch folder, never into the repository's data/.

    A test that needs its own folder sets FACTORY_DATA_DIR again, which overrides this.
    """
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path / "scratch-data"))


@pytest.fixture(autouse=True)
def _close_telemetry():
    """Close the span file after each test so a temporary data folder can be removed."""
    yield
    from factory import pipeline, telemetry

    pipeline.stop_worker()
    telemetry.reset()
