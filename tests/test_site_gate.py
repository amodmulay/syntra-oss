"""The temporary site-wide login (SiteGate)."""

import base64
import hashlib

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from factory.api import app

LOGIN = ("amod", "test-only-password")


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.setenv("FACTORY_SITE_GATE", "on")
    monkeypatch.setenv("FACTORY_SITE_LOGIN_SHA256", hashlib.sha256(":".join(LOGIN).encode()).hexdigest())


def test_off_when_unset(monkeypatch):
    monkeypatch.delenv("FACTORY_SITE_GATE", raising=False)
    monkeypatch.delenv("FACTORY_SITE_LOGIN_SHA256", raising=False)
    assert TestClient(app).get("/health").status_code == 200


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
@pytest.mark.parametrize("path", ["/", "/health", "/login", "/setup", "/docs", "/openapi.json", "/no-such-page"])
def test_every_method_and_path_needs_the_login(gate, method, path):
    response = TestClient(app).request(method, path)
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Basic ")
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("header", [b"Basic !!!", b"Basic", b"Basic \xff\xff", b"Bearer syt_x", b"Basic " + base64.b64encode(b"amod:wrong")])
def test_bad_headers_are_401(gate, header):
    assert TestClient(app).get("/health", headers={b"authorization": header}).status_code == 401


def test_right_login_passes(gate):
    assert TestClient(app).get("/health", auth=LOGIN).status_code == 200


@pytest.mark.parametrize("value", ["", "abc", "z" * 64, "\u00e9" * 64])
def test_gate_on_without_a_valid_hash_is_closed(monkeypatch, value):
    monkeypatch.setenv("FACTORY_SITE_GATE", "on")
    monkeypatch.setenv("FACTORY_SITE_LOGIN_SHA256", value)
    assert TestClient(app).get("/health", auth=LOGIN).status_code == 503


def test_websocket_is_refused(gate):
    with pytest.raises(WebSocketDisconnect):
        with TestClient(app).websocket_connect("/ws"):
            pass
