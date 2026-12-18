"""API tokens: shown once, stored hashed, revocable, expiring, capped, and dead when the user is disabled (phase U1)."""

import re

import pytest
from fastapi.testclient import TestClient

from auth_support import accept_first_password, fixed_clock, first_admin, make_user, signed_in
from factory import accounts
from factory.api import app
from factory.store import data_dir

pytestmark = pytest.mark.real_auth

TOKEN_SHAPE = re.compile(r"syt_[0-9a-f]{8}_[A-Za-z0-9_-]{43}")


def _bearer(token):
    return TestClient(app), {"Authorization": f"Bearer {token}"}


def test_token_is_shown_once_in_the_creation_response_and_has_the_agreed_shape(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    created = admin.post("/auth/tokens", json={"name": "ci runner"})
    assert created.status_code == 201
    body = created.json()
    assert TOKEN_SHAPE.fullmatch(body["token"])
    assert body["prefix"] == body["token"][4:12]
    listing = admin.get("/auth/tokens").json()["tokens"]
    assert len(listing) == 1
    assert "token" not in listing[0]
    assert body["token"] not in admin.get("/auth/tokens").text


def test_only_the_hash_is_stored(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    token = admin.post("/auth/tokens", json={"name": "hashed"}).json()["token"]
    stored = accounts.token_row_by_hash(accounts.sha256_hex(token))
    assert stored is not None
    assert token not in str([tuple(r) for r in _all_token_rows()])
    for path in data_dir().rglob("*.sqlite3*"):
        assert token.encode() not in path.read_bytes(), path


def _all_token_rows():
    with accounts._db() as con:
        return con.execute("select * from api_tokens").fetchall()


def test_bearer_authenticates_as_the_user(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    token = admin.post("/auth/tokens", json={"name": "me"}).json()["token"]
    client, headers = _bearer(token)
    me = client.get("/auth/me", headers=headers).json()
    assert me["user"]["username"] == "root-admin"
    assert me["csrf"] is None


def test_revoked_token_stops_working(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    created = admin.post("/auth/tokens", json={"name": "gone"}).json()
    client, headers = _bearer(created["token"])
    assert client.get("/auth/me", headers=headers).status_code == 200
    assert admin.delete(f"/auth/tokens/{created['id']}").status_code == 200
    response = client.get("/auth/me", headers=headers)
    assert response.status_code == 401
    assert response.json() == {"detail": "authentication required"}


def test_expired_token_stops_working(monkeypatch):
    clock = fixed_clock(monkeypatch)
    admin = first_admin()
    token = admin.post("/auth/tokens", json={"name": "short", "expires_in_days": 1}).json()["token"]
    client, headers = _bearer(token)
    assert client.get("/auth/me", headers=headers).status_code == 200
    clock["t"] += 86400
    assert client.get("/auth/me", headers=headers).status_code == 401


@pytest.mark.parametrize("days", [0, 366])
def test_expiry_is_between_one_and_365_days(monkeypatch, days):
    fixed_clock(monkeypatch)
    admin = first_admin()
    assert admin.post("/auth/tokens", json={"name": "x", "expires_in_days": days}).status_code == 422


def test_default_expiry_is_ninety_days(monkeypatch):
    clock = fixed_clock(monkeypatch)
    admin = first_admin()
    body = admin.post("/auth/tokens", json={"name": "default"}).json()
    assert body["expires_at"] - clock["t"] == 90 * 86400


def test_role_cap_and_project_allowlist_are_stored_and_listed(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    body = admin.post("/auth/tokens", json={"name": "scoped", "role_cap": "developer",
                                            "project_ids": ["demo-alpha"]}).json()
    assert body["role_cap"] == "developer"
    assert body["project_ids"] == ["demo-alpha"]
    listed = admin.get("/auth/tokens").json()["tokens"][0]
    assert listed["role_cap"] == "developer"
    assert listed["project_ids"] == ["demo-alpha"]
    bad_cap = admin.post("/auth/tokens", json={"name": "bad", "role_cap": "root"})
    assert bad_cap.status_code == 422


def test_a_disabled_users_token_dies(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    member = make_user(admin, "token-holder")
    holder = signed_in("token-holder")
    # The admin-created account must change its password before it can make a token.
    accept_first_password(holder, "token-holder")
    token = holder.post("/auth/tokens", json={"name": "laptop"}).json()["token"]
    client, headers = _bearer(token)
    assert client.get("/auth/me", headers=headers).status_code == 200
    admin.patch(f"/admin/users/{member['id']}", json={"disabled": True})
    assert client.get("/auth/me", headers=headers).status_code == 401


def test_a_token_cannot_mint_another_token(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    token = admin.post("/auth/tokens", json={"name": "first"}).json()["token"]
    client, headers = _bearer(token)
    response = client.post("/auth/tokens", json={"name": "second"}, headers=headers)
    assert response.status_code == 403


def test_users_cannot_revoke_each_others_tokens(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    token = admin.post("/auth/tokens", json={"name": "admins"}).json()
    make_user(admin, "neighbour")
    neighbour = signed_in("neighbour")
    accept_first_password(neighbour, "neighbour")
    assert neighbour.delete(f"/auth/tokens/{token['id']}").status_code == 404
    client, headers = _bearer(token["token"])
    assert client.get("/auth/me", headers=headers).status_code == 200


def test_last_used_is_written_at_most_once_a_minute(monkeypatch):
    clock = fixed_clock(monkeypatch)
    admin = first_admin()
    token = admin.post("/auth/tokens", json={"name": "timed"}).json()["token"]
    client, headers = _bearer(token)
    client.get("/auth/me", headers=headers)
    first = accounts.token_row_by_hash(accounts.sha256_hex(token))["last_used_at"]
    clock["t"] += 10
    client.get("/auth/me", headers=headers)
    assert accounts.token_row_by_hash(accounts.sha256_hex(token))["last_used_at"] == first
    clock["t"] += 61
    client.get("/auth/me", headers=headers)
    assert accounts.token_row_by_hash(accounts.sha256_hex(token))["last_used_at"] == clock["t"]


def test_a_garbage_bearer_is_refused_without_falling_back_to_a_cookie(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    response = admin.get("/auth/me", headers={"Authorization": "Bearer not-a-token"})
    assert response.status_code == 401


def test_disabling_a_user_revokes_their_tokens_and_re_enabling_does_not_restore_them(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    member = make_user(admin, "lapsed")
    holder = signed_in("lapsed")
    accept_first_password(holder, "lapsed")
    token = holder.post("/auth/tokens", json={"name": "laptop"}).json()["token"]
    assert admin.patch(f"/admin/users/{member['id']}", json={"disabled": True}).status_code == 200
    client, headers = _bearer(token)
    assert client.get("/auth/me", headers=headers).status_code == 401
    assert admin.patch(f"/admin/users/{member['id']}", json={"disabled": False}).status_code == 200
    assert client.get("/auth/me", headers=headers).status_code == 401  # the token stays revoked
