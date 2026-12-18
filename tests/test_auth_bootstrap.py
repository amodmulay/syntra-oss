"""First-run setup: one admin, one token, one console print, and 404 once a user exists (phase U1)."""

import threading

import pytest
from fastapi.testclient import TestClient

from auth_support import PASSWORD, first_admin
from factory import accounts, auth
from factory.api import app
from factory.events import log
from factory.store import data_dir

pytestmark = pytest.mark.real_auth


def _setup_body(token, username="root-admin", password=PASSWORD):
    return {"token": token, "username": username, "password": password}


def test_setup_page_is_served_until_the_first_user_exists():
    client = TestClient(app)
    page = client.get("/setup")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    first_admin()
    assert client.get("/setup").status_code == 404


def test_setup_creates_one_admin_and_signs_them_in_then_404s():
    token = auth._expected_setup_token()
    client = TestClient(app)
    response = client.post("/auth/setup", json=_setup_body(token))
    assert response.status_code == 201
    body = response.json()
    assert body["user"]["global_role"] == "admin"
    assert body["must_change_pw"] is False
    assert "syntra_session" in response.cookies
    again = client.post("/auth/setup", json=_setup_body(token, username="second-admin"))
    assert again.status_code == 404
    assert accounts.count_enabled_admins() == 1


def test_wrong_setup_token_is_refused_and_creates_nobody():
    auth._expected_setup_token()
    response = TestClient(app).post("/auth/setup", json=_setup_body("not-the-token"))
    assert response.status_code == 403
    assert accounts.count_users() == 0


def test_setup_is_rate_limited_per_address(monkeypatch):
    auth._expected_setup_token()
    client = TestClient(app)
    for _ in range(auth.SETUP_FAILURES_LIMIT):
        assert client.post("/auth/setup", json=_setup_body("wrong")).status_code == 403
    assert client.post("/auth/setup", json=_setup_body(auth._expected_setup_token())).status_code == 429
    assert accounts.count_users() == 0


def test_concurrent_setups_make_exactly_one_admin():
    token = auth._expected_setup_token()
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def attempt(index):
        client = TestClient(app)
        barrier.wait()
        response = client.post("/auth/setup", json=_setup_body(token, username=f"racer-{index:02d}"))
        with lock:
            results.append(response.status_code)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results).count(201) == 1
    assert set(results) <= {201, 404}
    assert accounts.count_users() == 1
    assert accounts.count_enabled_admins() == 1


def test_environment_token_is_used_when_set(monkeypatch):
    long_token = "env-token-value-" + "x" * 20  # 36 characters: the minimum is 32
    monkeypatch.setenv("FACTORY_BOOTSTRAP_TOKEN", long_token)
    auth.reset_bootstrap()
    assert auth._expected_setup_token() == long_token
    response = TestClient(app).post("/auth/setup", json=_setup_body(long_token))
    assert response.status_code == 201


def test_a_bootstrap_token_under_32_characters_stops_startup_and_is_never_shown(monkeypatch, capsys):
    short = "x" * 31
    monkeypatch.setenv("FACTORY_BOOTSTRAP_TOKEN", short)
    with pytest.raises(RuntimeError) as err:
        auth.start_bootstrap()
    assert "FACTORY_BOOTSTRAP_TOKEN" in str(err.value)
    assert short not in str(err.value)
    with pytest.raises(RuntimeError):
        with TestClient(app):  # the startup hook runs inside the app's lifespan
            pass
    captured = capsys.readouterr()
    assert short not in captured.out and short not in captured.err


def test_startup_prints_the_token_once_and_nowhere_else(capsys):
    with TestClient(app):  # runs the startup hook
        pass
    out = capsys.readouterr().out
    token = auth._expected_setup_token()
    assert out.count(token) == 1
    assert "/setup" in out


def test_the_token_is_never_written_to_responses_files_or_events(capsys):
    with TestClient(app) as startup:
        startup.get("/health")
    token = auth._expected_setup_token()
    client = TestClient(app)
    texts = [client.get("/setup").text, client.get("/login").text]
    texts.append(client.post("/auth/setup", json=_setup_body("wrong-value-here")).text)
    texts.append(client.post("/auth/setup", json=_setup_body(token)).text)
    texts.append(client.get("/auth/me").text)
    for text in texts:
        assert token not in text
    for path in data_dir().rglob("*"):
        if path.is_file():
            assert token.encode() not in path.read_bytes(), path
    assert all(token not in str(event) for event in log.since(0))
    captured = capsys.readouterr()
    assert token not in captured.err


def test_setup_rejects_extra_fields_and_echoes_no_password():
    token = auth._expected_setup_token()
    response = TestClient(app).post("/auth/setup", json={**_setup_body(token), "role": "admin"})
    assert response.status_code == 422
    assert PASSWORD not in response.text
    weak = TestClient(app).post("/auth/setup", json=_setup_body(token, password="short-one-x"))
    assert weak.status_code == 422
    assert "short-one-x" not in weak.text
    assert accounts.count_users() == 0


def test_setup_refuses_a_password_equal_to_the_username():
    token = auth._expected_setup_token()
    response = TestClient(app).post("/auth/setup", json=_setup_body(token, username="samepassword1",
                                                                  password="samepassword1"))
    assert response.status_code == 422
    assert accounts.count_users() == 0
