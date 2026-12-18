"""Helpers shared by the accounts tests (phase U1). Not a test module: pytest collects only test_*.py."""

from __future__ import annotations

from fastapi.testclient import TestClient

from factory import accounts, auth
from factory.api import app

PASSWORD = "correct-horse-42"  # 16 characters, not on the blocklist


def fixed_clock(monkeypatch, start: int = 1_800_000_000) -> dict:
    """Every expiry and lockout reads accounts.now(); this makes it a number the test moves by hand."""
    state = {"t": start}
    monkeypatch.setattr(accounts, "now", lambda: state["t"])
    return state


def first_admin(username: str = "root-admin", password: str = PASSWORD) -> TestClient:
    """Run first-run setup and return a client signed in as the new admin, with the CSRF header set."""
    token = auth._expected_setup_token()
    client = TestClient(app)
    response = client.post("/auth/setup", json={"token": token, "username": username, "password": password})
    assert response.status_code == 201, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
    return client


def signed_in(username: str, password: str = PASSWORD) -> TestClient:
    """A new client with its own cookie. Its CSRF header is set, so unsafe requests pass the check."""
    client = TestClient(app)
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
    return client


def make_user(admin: TestClient, username: str, global_role: str = "member", password: str = PASSWORD) -> dict:
    """Create a user through the admin API. The account starts with must_change_pw set (it is admin-created)."""
    response = admin.post("/admin/users", json={"username": username, "password": password,
                                                 "global_role": global_role})
    assert response.status_code == 201, response.text
    return response.json()


def accept_first_password(client: TestClient, username: str, password: str = PASSWORD) -> None:
    """Sign in a must-change user and set their own password, so their account is fully usable."""
    response = client.post("/auth/password", json={"current": password, "new": "fresh-passphrase-99"})
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
