"""Sign-in, cookies, session expiry, revocation and password change (phase U1)."""

import json
import logging
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from auth_support import PASSWORD, accept_first_password, fixed_clock, first_admin, make_user, signed_in
from factory import accounts
from factory.api import app
from factory.store import data_dir

pytestmark = pytest.mark.real_auth

SENTINEL = "SENTINEL-pw-9f3b-correct-horse"  # a secret the tests look for in every response, log and file


def _cookie(client):
    return client.cookies.get("syntra_session")


def test_login_sets_a_hardened_cookie_and_returns_csrf(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "member-one")
    client = TestClient(app)
    response = client.post("/auth/login", json={"username": "Member-One", "password": PASSWORD})
    assert response.status_code == 200
    body = response.json()
    assert body["user"]["username"] == "member-one"
    assert body["must_change_pw"] is True
    assert len(body["csrf"]) == 64
    set_cookie = response.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=strict" in set_cookie and "path=/" in set_cookie
    assert "secure" not in set_cookie  # plain http here; https or FACTORY_COOKIE_SECURE add it


def test_secure_flag_follows_the_environment(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "secure-user")
    monkeypatch.setenv("FACTORY_COOKIE_SECURE", "1")
    response = TestClient(app).post("/auth/login", json={"username": "secure-user", "password": PASSWORD})
    assert "secure" in response.headers["set-cookie"].lower()


def test_each_login_gets_a_new_session_id_and_a_pre_login_cookie_is_ignored(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "twice")
    client = TestClient(app)
    first = client.post("/auth/login", json={"username": "twice", "password": PASSWORD},
                        headers={"Cookie": "syntra_session=attacker-chosen-value"})
    assert first.status_code == 200
    first_cookie = _cookie(client)
    assert first_cookie != "attacker-chosen-value"
    second = client.post("/auth/login", json={"username": "twice", "password": PASSWORD})
    assert second.status_code == 200
    assert _cookie(client) != first_cookie


def test_me_needs_a_session():
    response = TestClient(app).get("/auth/me")
    assert response.status_code == 401
    assert response.json() == {"detail": "authentication required"}


def test_idle_timeout_ends_a_quiet_session(monkeypatch):
    clock = fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "idler")
    client = signed_in("idler")  # headers carry the csrf; idle tests use GET only
    clock["t"] += 7 * 3600
    assert client.get("/auth/me").status_code == 200  # activity inside the 8 hour idle window
    clock["t"] += 8 * 3600 - 1
    assert client.get("/auth/me").status_code == 200
    clock["t"] += 8 * 3600
    assert client.get("/auth/me").status_code == 401


def test_idle_hours_come_from_the_environment(monkeypatch):
    clock = fixed_clock(monkeypatch)
    monkeypatch.setenv("FACTORY_SESSION_IDLE_HOURS", "1")
    admin = first_admin()
    make_user(admin, "short-idle")
    client = signed_in("short-idle")
    clock["t"] += 3601
    assert client.get("/auth/me").status_code == 401


def test_absolute_timeout_ends_an_active_session(monkeypatch):
    clock = fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "busy")
    client = signed_in("busy")
    for _ in range(7 * 24 - 1):  # busy for just under a week, one check an hour
        clock["t"] += 3600
        assert client.get("/auth/me").status_code == 200
    clock["t"] += 3600  # now exactly 7 days after sign-in
    assert client.get("/auth/me").status_code == 401


def test_a_revoked_session_dies_at_once(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "leaver")
    client = signed_in("leaver")
    old = _cookie(client)
    assert client.post("/auth/logout").status_code == 200
    assert TestClient(app).get("/auth/me", headers={"Cookie": f"syntra_session={old}"}).status_code == 401


def test_disabled_user_session_dies_even_without_a_revocation_row(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "frozen")
    client = signed_in("frozen")
    with accounts._db() as con:  # a disable that did not revoke sessions: the check in auth must still refuse
        con.execute("update users set disabled = 1 where username = 'frozen'")
    assert client.get("/auth/me").status_code == 401


def test_disabling_a_user_through_the_api_ends_their_sessions(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    member = make_user(admin, "dropped")
    client = signed_in("dropped")
    assert admin.patch(f"/admin/users/{member['id']}", json={"disabled": True}).status_code == 200
    assert client.get("/auth/me").status_code == 401


def test_password_change_ends_other_sessions_and_rotates_this_one(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "rotator")
    laptop = signed_in("rotator")
    phone = signed_in("rotator")
    old_laptop = _cookie(laptop)
    response = laptop.post("/auth/password", json={"current": PASSWORD, "new": "brand-new-passphrase-2"})
    assert response.status_code == 200
    assert "csrf" in response.json()
    assert phone.get("/auth/me").status_code == 401
    assert _cookie(laptop) != old_laptop
    assert laptop.get("/auth/me").status_code == 200
    replay = TestClient(app).get("/auth/me", headers={"Cookie": f"syntra_session={old_laptop}"})
    assert replay.status_code == 401


def test_password_change_with_the_wrong_current_password_is_refused(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "guesser")
    client = signed_in("guesser")
    response = client.post("/auth/password", json={"current": "wrong-current-pw", "new": "brand-new-passphrase-2"})
    assert response.status_code == 403
    assert response.json() == {"detail": "current password is wrong"}


def test_sessions_are_listed_with_the_current_one_marked_and_only_mine_can_end(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "lister")
    make_user(admin, "other-person")
    accept_first_password(signed_in("lister"), "lister")  # admin-created accounts must change the password first
    accept_first_password(signed_in("other-person"), "other-person")
    mine = signed_in("lister", "fresh-passphrase-99")
    signed_in("lister", "fresh-passphrase-99")
    theirs = signed_in("other-person", "fresh-passphrase-99")
    listing_response = mine.get("/auth/sessions")
    listing = listing_response.json()["sessions"]
    assert len(listing) == 3  # the password-change client's session, plus the two signed in after it
    assert sum(1 for s in listing if s["current"]) == 1
    assert all("token" not in s for s in listing)
    assert accounts.sha256_hex(_cookie(mine)) not in listing_response.text  # no hash of a session cookie
    assert _cookie(mine) not in listing_response.text
    other_id = theirs.get("/auth/sessions").json()["sessions"][0]["id"]
    assert mine.delete(f"/auth/sessions/{other_id}").status_code == 404
    assert theirs.get("/auth/me").status_code == 200
    second = [s for s in listing if not s["current"]][0]["id"]
    assert mine.delete(f"/auth/sessions/{second}").status_code == 200


def test_login_page_is_static_and_its_next_guard_is_same_origin_only():
    client = TestClient(app)
    html = client.get("/login").text
    assert "<form" in html and "/auth/login" in html
    assert 'value.charAt(0) !== "/"' in html  # must start with a single slash
    assert 'value.charAt(1) === "/"' in html  # no protocol-relative '//host'
    assert 'value.charAt(1) === "\\\\"' in html  # no '/\host' trick


def test_sentinel_secret_never_reaches_a_response_a_log_or_a_file(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    fixed_clock(monkeypatch)
    admin = first_admin()
    texts = []
    texts.append(admin.post("/admin/users", json={"username": "sentinel-user",
                                                   "password": SENTINEL}).text)
    client = TestClient(app)
    texts.append(client.post("/auth/login", json={"username": "sentinel-user", "password": SENTINEL}).text)
    texts.append(client.post("/auth/login", json={"username": "sentinel-user", "password": "wrong-but-long-1"}).text)
    texts.append(client.post("/auth/login", json={"username": "sentinel-user", "password": SENTINEL,
                                                  "extra": SENTINEL}).text)
    texts.append(client.post("/auth/password", json={"current": SENTINEL, "new": SENTINEL + "-two"}).text)
    texts.append(admin.get("/admin/users").text)
    for text in texts:
        assert SENTINEL not in text
    assert SENTINEL not in caplog.text
    for path in data_dir().rglob("*"):
        if path.is_file():
            assert SENTINEL.encode() not in path.read_bytes(), path


def test_a_password_change_revokes_every_api_token_and_says_how_many(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    tokens = [admin.post("/auth/tokens", json={"name": f"t{index}"}).json()["token"] for index in range(2)]
    response = admin.post("/auth/password", json={"current": PASSWORD, "new": "brand-new-passphrase-2"})
    assert response.status_code == 200
    assert response.json()["tokens_revoked"] == 2
    for token in tokens:
        assert TestClient(app).get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_the_login_next_guard_runs_under_node_and_rejects_off_site_targets(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    html = TestClient(app).get("/login").text
    match = re.search(r"  function safeNext\(value\) \{.*?\r?\n  \}\r?\n", html, re.S)
    assert match, "safeNext not found in login.html"
    cases = ["/x", "//evil.com", "https://evil.com", "/\\evil.com", ""]
    script = match.group(0) + "\nprocess.stdout.write(JSON.stringify(%s.map(safeNext)));\n" % json.dumps(cases)
    path = tmp_path / "safe_next.js"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run([node, str(path)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["/x", "/", "/", "/", "/"]
