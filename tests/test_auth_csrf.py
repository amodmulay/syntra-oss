"""CSRF for cookie sessions, bearer exemption, Origin checks, and the must-change gate (phase U1)."""

import pytest
from fastapi.testclient import TestClient

from auth_support import PASSWORD, accept_first_password, first_admin, make_user, signed_in
from factory.api import app

pytestmark = pytest.mark.real_auth


def _no_csrf_header(client):
    client.headers.pop("X-CSRF-Token", None)
    return client


def test_cookie_post_without_the_csrf_header_is_refused(monkeypatch):
    admin = _no_csrf_header(first_admin())
    response = admin.post("/auth/tokens", json={"name": "ci"})
    assert response.status_code == 403
    assert response.json() == {"detail": "csrf token missing or wrong"}


def test_cookie_post_with_a_wrong_csrf_header_is_refused():
    admin = first_admin()
    admin.headers["X-CSRF-Token"] = "not-the-value"
    assert admin.post("/auth/tokens", json={"name": "ci"}).status_code == 403


def test_cookie_post_with_the_right_csrf_header_works():
    admin = first_admin()
    assert admin.post("/auth/tokens", json={"name": "ci"}).status_code == 201


def test_safe_methods_need_no_csrf_header():
    admin = _no_csrf_header(first_admin())
    assert admin.get("/auth/me").status_code == 200
    assert admin.get("/auth/tokens").status_code == 200


def test_csrf_value_survives_a_reload_through_me():
    admin = first_admin()
    csrf_at_login = admin.headers["X-CSRF-Token"]
    me = _no_csrf_header(admin).get("/auth/me").json()
    assert me["csrf"] == csrf_at_login


def test_a_bad_origin_is_refused_and_a_matching_one_passes():
    admin = first_admin()
    evil = admin.post("/auth/tokens", json={"name": "ci"}, headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403
    assert evil.json() == {"detail": "cross-site request refused"}
    assert admin.post("/auth/tokens", json={"name": "ci"}, headers={"Origin": "http://testserver"}).status_code == 201
    assert admin.post("/auth/tokens", json={"name": "ci"}, headers={"Origin": "null"}).status_code == 403


def test_login_refuses_a_cross_site_origin():
    make_user(first_admin(), "victim")
    response = TestClient(app).post("/auth/login", json={"username": "victim", "password": PASSWORD},
                                    headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


def test_logout_with_a_cookie_needs_the_csrf_header():
    admin = _no_csrf_header(first_admin())
    assert admin.post("/auth/logout").status_code == 403
    assert admin.get("/auth/me").status_code == 200  # still signed in


def test_a_bearer_token_is_exempt_from_csrf(monkeypatch):
    admin = first_admin()
    token = admin.post("/auth/tokens", json={"name": "ci"}).json()
    bearer = TestClient(app)
    headers = {"Authorization": f"Bearer {token['token']}"}
    refused = bearer.post("/auth/tokens", json={"name": "again"}, headers=headers)
    assert refused.status_code == 403
    assert refused.json() == {"detail": "create tokens from a signed-in session"}  # not a csrf refusal
    revoked = bearer.delete(f"/auth/tokens/{token['id']}", headers=headers)
    assert revoked.status_code == 200


def test_must_change_user_reaches_only_me_password_and_logout(monkeypatch):
    admin = first_admin()
    make_user(admin, "newcomer")
    newcomer = signed_in("newcomer")
    assert newcomer.get("/auth/tokens").json() == {"detail": "password change required"}
    assert newcomer.get("/auth/tokens").status_code == 403
    me = newcomer.get("/auth/me")
    assert me.status_code == 200
    assert me.json()["must_change_pw"] is True
    assert newcomer.get("/auth/sessions").status_code == 403
    accept_first_password(newcomer, "newcomer")
    assert newcomer.get("/auth/tokens").status_code == 200


def test_password_change_without_the_csrf_header_is_refused_with_cookie_auth():
    admin = _no_csrf_header(first_admin())
    response = admin.post("/auth/password", json={"current": PASSWORD, "new": "brand-new-passphrase-2"})
    assert response.status_code == 403
    assert response.json() == {"detail": "csrf token missing or wrong"}
    assert admin.get("/auth/me").status_code == 200  # the password did not change and the session still stands
