"""Hardening from the phase U1 review: response headers, the Origin and Host checks, the Authorization scheme, the
cookie name over https, and the clamps on the session settings."""

import pytest
from fastapi.testclient import TestClient

from auth_support import PASSWORD, first_admin, make_user
from factory import auth
from factory.api import app

pytestmark = pytest.mark.real_auth


def test_admin_responses_are_never_cached():
    assert TestClient(app).get("/admin/users").headers["cache-control"] == "no-store"  # signed out: 401
    admin = first_admin()
    response = admin.get("/admin/users")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert admin.get("/admin/nothing-here").headers["cache-control"] == "no-store"  # 404 too


def test_the_sign_in_and_setup_pages_refuse_to_be_framed_and_sniffed():
    for path in ("/login", "/setup"):
        response = TestClient(app).get(path)
        assert response.status_code == 200, path
        assert response.headers["x-frame-options"] == "DENY", path
        assert response.headers["content-security-policy"] == "frame-ancestors 'none'", path
        assert response.headers["x-content-type-options"] == "nosniff", path


def test_public_origin_replaces_the_host_comparison_when_set(monkeypatch):
    admin = first_admin()
    monkeypatch.setenv("FACTORY_PUBLIC_ORIGIN", "https://factory.example.com/")
    ok = admin.post("/auth/tokens", json={"name": "ci"}, headers={"Origin": "https://factory.example.com"})
    assert ok.status_code == 201
    other = admin.post("/auth/tokens", json={"name": "ci2"}, headers={"Origin": "http://testserver"})
    assert other.status_code == 403  # it matches the Host header, but the public origin is the rule now


def test_a_basic_authorization_header_is_ignored_and_the_cookie_decides():
    admin = first_admin()
    response = admin.get("/auth/me", headers={"Authorization": "Basic cm9vdDpyb290"})
    assert response.status_code == 200
    assert response.json()["user"]["username"] == "root-admin"
    assert TestClient(app).get("/auth/me", headers={"Authorization": "Basic cm9vdDpyb290"}).status_code == 401


def test_an_unlisted_host_is_refused_before_anything_else(monkeypatch):
    monkeypatch.setenv("FACTORY_ALLOWED_HOSTS", "factory.example.com")
    refused = TestClient(app).get("/health")
    assert refused.status_code == 400
    assert len(refused.headers["x-request-id"]) == 32  # the refusal is still stamped with a request id
    monkeypatch.setenv("FACTORY_ALLOWED_HOSTS", "factory.example.com, testserver")
    assert TestClient(app).get("/health").status_code == 200


def test_localhost_and_loopback_hosts_are_allowed_by_default(monkeypatch):
    monkeypatch.delenv("FACTORY_ALLOWED_HOSTS", raising=False)
    for base in ("http://localhost:8000", "http://127.0.0.1:8000", "http://[::1]:8000", "http://testserver"):
        assert TestClient(app, base_url=base).get("/health").status_code == 200, base


def test_over_https_the_cookie_is_host_prefixed_and_plain_http_keeps_its_name(monkeypatch):
    admin = first_admin()
    make_user(admin, "https-user")
    https = TestClient(app, base_url="https://testserver")
    response = https.post("/auth/login", json={"username": "https-user", "password": PASSWORD})
    assert response.status_code == 200
    set_cookie = response.headers["set-cookie"]
    assert set_cookie.startswith("__Host-syntra_session=")
    lowered = set_cookie.lower()
    assert "secure" in lowered and "path=/" in lowered and "domain=" not in lowered
    assert https.get("/auth/me").status_code == 200
    value = https.cookies.get("__Host-syntra_session")
    assert TestClient(app, base_url="https://testserver").get(
        "/auth/me", headers={"Cookie": f"syntra_session={value}"}).status_code == 401  # plain name is not read here
    assert TestClient(app).get("/auth/me", headers={"Cookie": f"__Host-syntra_session={value}"}).status_code == 401
    plain = TestClient(app).post("/auth/login", json={"username": "https-user", "password": PASSWORD})
    assert plain.headers["set-cookie"].startswith("syntra_session=")


@pytest.mark.parametrize("raw, seconds", [
    ("0.001", 900), ("99999", 720 * 3600), ("inf", 8 * 3600), ("nan", 8 * 3600), ("abc", 8 * 3600), ("", 8 * 3600),
    ("2.5", int(2.5 * 3600)),
])
def test_idle_hours_are_clamped_and_bad_values_fall_back(monkeypatch, raw, seconds):
    monkeypatch.setenv("FACTORY_SESSION_IDLE_HOURS", raw)
    assert auth.session_idle_seconds() == seconds


@pytest.mark.parametrize("raw, seconds", [
    ("0", 86400), ("1000", 90 * 86400), ("-inf", 7 * 86400), ("nan", 7 * 86400), ("abc", 7 * 86400),
    ("2.5", int(2.5 * 86400)),
])
def test_session_days_are_clamped_and_bad_values_fall_back(monkeypatch, raw, seconds):
    monkeypatch.setenv("FACTORY_SESSION_DAYS", raw)
    assert auth.session_absolute_seconds() == seconds


def test_a_non_numeric_session_setting_does_not_break_sign_in(monkeypatch):
    first_admin()
    monkeypatch.setenv("FACTORY_SESSION_DAYS", "inf")
    monkeypatch.setenv("FACTORY_SESSION_IDLE_HOURS", "nan")
    assert TestClient(app).post("/auth/login", json={"username": "root-admin", "password": PASSWORD}).status_code == 200
