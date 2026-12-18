"""FACTORY_AUTH=off is for one developer on loopback only; request headers and the docs are set as the spec says (phase U1)."""

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from factory import auth
from factory.api import app

pytestmark = pytest.mark.real_auth

LOOPBACK = dict(base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000))


def test_auth_off_lets_a_loopback_request_in_as_dev(monkeypatch):
    monkeypatch.setenv("FACTORY_AUTH", "off")
    response = TestClient(app, **LOOPBACK).get("/auth/me")
    assert response.status_code == 200
    body = response.json()
    assert body["user"]["username"] == "dev"
    assert body["auth_mode"] == "off"


def test_auth_off_refuses_a_remote_client(monkeypatch):
    monkeypatch.setenv("FACTORY_AUTH", "off")
    remote = TestClient(app, base_url="http://127.0.0.1:8000", client=("203.0.113.9", 50000))
    response = remote.get("/health")
    assert response.status_code == 503
    assert response.text == "auth off is loopback only"


def test_auth_off_refuses_a_non_loopback_host_header(monkeypatch):
    monkeypatch.setenv("FACTORY_AUTH", "off")
    monkeypatch.setenv("FACTORY_ALLOWED_HOSTS", "192.0.2.5")  # so the host guard lets it reach the loopback check
    response = TestClient(app, base_url="http://192.0.2.5:8000", client=("127.0.0.1", 50000)).get("/health")
    assert response.status_code == 503
    assert response.text == "auth off is loopback only"


def test_auth_on_never_lets_loopback_in_without_a_sign_in():
    response = TestClient(app, **LOOPBACK).get("/auth/me")
    assert response.status_code == 401


def test_the_loopback_guard_does_nothing_when_auth_is_on(monkeypatch):
    monkeypatch.setenv("FACTORY_ALLOWED_HOSTS", "192.0.2.5")
    remote = TestClient(app, base_url="http://192.0.2.5:8000", client=("203.0.113.9", 50000))
    assert remote.get("/health").status_code == 200


def test_health_reports_the_auth_mode_and_keeps_its_fields(monkeypatch):
    body = TestClient(app).get("/health").json()
    assert body["status"] == "ok" and "version" in body and body["auth"] == "on"
    monkeypatch.setenv("FACTORY_AUTH", "off")
    assert TestClient(app, **LOOPBACK).get("/health").json()["auth"] == "off"


def test_docs_are_not_served_while_auth_is_on():
    client = TestClient(app)
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_every_response_has_a_request_id_and_auth_responses_are_no_store():
    client = TestClient(app)
    first = client.get("/health")
    second = client.get("/health")
    assert len(first.headers["x-request-id"]) == 32
    assert first.headers["x-request-id"] != second.headers["x-request-id"]
    assert "no-store" not in first.headers.get("cache-control", "")
    assert "no-store" in client.post("/auth/login", json={"username": "nobody-x", "password": "wrong-pass-1"}).headers["cache-control"]


def _request(headers, client=("10.0.0.5", 1234)):
    scope = {"type": "http", "method": "GET", "path": "/", "query_string": b"", "scheme": "http",
             "server": ("testserver", 80), "client": client,
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    return Request(scope)


def test_forwarded_for_is_ignored_unless_the_proxy_is_trusted(monkeypatch):
    monkeypatch.delenv("FACTORY_TRUST_PROXY", raising=False)
    assert auth.client_ip(_request({"X-Forwarded-For": "198.51.100.7"})) == "10.0.0.5"


def test_when_the_proxy_is_trusted_the_last_forwarded_address_is_used(monkeypatch):
    monkeypatch.setenv("FACTORY_TRUST_PROXY", "1")
    assert auth.client_ip(_request({"X-Forwarded-For": "198.51.100.7, 10.0.0.9"})) == "10.0.0.9"
    assert auth.client_ip(_request({"X-Forwarded-For": "not-an-address"})) == "10.0.0.5"


@pytest.mark.parametrize("header", ["Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP"])
def test_auth_off_refuses_a_forwarding_header_even_from_loopback(monkeypatch, header):
    monkeypatch.setenv("FACTORY_AUTH", "off")
    response = TestClient(app, **LOOPBACK).get("/health", headers={header: "198.51.100.7"})
    assert response.status_code == 503
    assert response.text == "auth off is loopback only"


def test_auth_off_refuses_when_the_proxy_is_trusted(monkeypatch):
    monkeypatch.setenv("FACTORY_AUTH", "off")
    monkeypatch.setenv("FACTORY_TRUST_PROXY", "1")
    response = TestClient(app, **LOOPBACK).get("/health")
    assert response.status_code == 503
    assert response.text == "auth off is loopback only"


def test_auth_off_refuses_a_non_loopback_server_socket_even_with_a_loopback_host(monkeypatch):
    monkeypatch.setenv("FACTORY_AUTH", "off")
    monkeypatch.setenv("FACTORY_ALLOWED_HOSTS", "127.0.0.1")
    # the request arrived on 192.0.2.5 but names 127.0.0.1 in its Host header
    client = TestClient(app, base_url="http://192.0.2.5:8000", client=("127.0.0.1", 50000))
    response = client.get("/health", headers={"host": "127.0.0.1:8000"})
    assert response.status_code == 503
    assert response.text == "auth off is loopback only"


def test_cli_starts_uvicorn_without_proxy_headers_when_auth_is_off(monkeypatch):
    from factory import cli

    monkeypatch.setenv("FACTORY_AUTH", "off")
    seen = {}
    monkeypatch.setattr(cli.uvicorn, "run", lambda target, **kwargs: seen.update(target=target, **kwargs))
    cli.main([])
    assert seen["host"] == "127.0.0.1"
    assert seen["proxy_headers"] is False
    assert seen["forwarded_allow_ips"] == ""
