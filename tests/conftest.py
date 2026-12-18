"""Every test runs with no model unless it asks for one, so the suite is deterministic."""

import pytest

from factory import accounts, auth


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
def _principal(request):
    """Every test is an admin unless it is marked real_auth (phase U1: existing routes do not check sign-in yet).

    A real_auth test gets no override and owns its accounts; _scratch_data keeps them in its own folder.
    """
    from factory.api import app

    if request.node.get_closest_marker("real_auth"):
        auth.reset_bootstrap()
        yield
        auth.reset_bootstrap()
        return
    app.dependency_overrides[auth.current_principal] = lambda: auth.Principal(
        user_id=0, username="test-admin", global_role="admin", via="test")
    yield
    app.dependency_overrides.pop(auth.current_principal, None)


@pytest.fixture(autouse=True)
def _fast_scrypt(monkeypatch):
    """Password hashes in tests use a cheap cost. Production keeps accounts.DEFAULT_SCRYPT (a test asserts it)."""
    monkeypatch.setattr(accounts, "SCRYPT_PARAMS", (10, 8, 1))


@pytest.fixture(autouse=True)
def _close_telemetry():
    """Close the span file after each test so a temporary data folder can be removed."""
    yield
    from factory import pipeline, telemetry

    pipeline.stop_worker()
    telemetry.reset()
