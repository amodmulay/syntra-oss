"""Login lockout per username and per address, and the one generic answer every failure gets (phase U1)."""

import pytest
from fastapi.testclient import TestClient

from auth_support import PASSWORD, fixed_clock, first_admin, make_user, signed_in
from factory import accounts
from factory.api import app

pytestmark = pytest.mark.real_auth

WRONG = "not-the-password-1"
GENERIC = {"detail": "invalid username or password"}


def _login(client, username, password=PASSWORD):
    return client.post("/auth/login", json={"username": username, "password": password})


@pytest.fixture
def clock(monkeypatch):
    state = fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "target")
    make_user(admin, "bystander")
    return state


def test_five_failures_lock_the_username_for_fifteen_minutes(clock):
    client = TestClient(app)
    for _ in range(5):
        response = _login(client, "target", WRONG)
        assert response.status_code == 401
        assert response.json() == GENERIC
    locked = _login(client, "target", PASSWORD)  # the right password is refused while locked
    assert locked.status_code == 401
    assert locked.json() == GENERIC
    assert _login(client, "bystander").status_code == 200  # other usernames are not locked
    clock["t"] += 5 * 60  # T+5m: this refusal of the right password must not extend the lock
    assert _login(client, "target", PASSWORD).status_code == 401
    clock["t"] += 10 * 60  # exactly T+15m: the lock set at T has expired
    assert _login(client, "target", PASSWORD).status_code == 200


def test_a_locked_answer_is_identical_to_a_wrong_password_answer(clock):
    client = TestClient(app)
    wrong = _login(client, "bystander", WRONG)
    for _ in range(5):
        _login(client, "target", WRONG)
    locked = _login(client, "target", WRONG)
    assert (wrong.status_code, wrong.json()) == (locked.status_code, locked.json()) == (401, GENERIC)


def test_unknown_user_gets_the_same_answer_as_a_wrong_password(clock):
    client = TestClient(app)
    unknown = _login(client, "nobody-here", WRONG)
    wrong = _login(client, "bystander", WRONG)
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json() == GENERIC
    assert set(unknown.headers.keys()) == set(wrong.headers.keys())


def test_a_disabled_user_gets_the_same_answer(clock):
    admin = signed_in("root-admin")
    admin_user = make_user(admin, "parked")
    admin.patch(f"/admin/users/{admin_user['id']}", json={"disabled": True})
    response = _login(TestClient(app), "parked", PASSWORD)
    assert response.status_code == 401
    assert response.json() == GENERIC


def test_a_lock_runs_its_full_length_even_when_the_failures_were_spread_out(clock):
    client = TestClient(app)
    _login(client, "target", WRONG)  # the first failure at T
    clock["t"] += 14 * 60
    for _ in range(4):  # four more at T+14m: the fifth sets the lock to T+29m
        _login(client, "target", WRONG)
    clock["t"] += 60  # T+15m: the first window has rolled over, but the lock has not run out
    assert _login(client, "target", PASSWORD).status_code == 401
    clock["t"] += 14 * 60 - 1  # T+29m minus one second: still locked
    assert _login(client, "target", PASSWORD).status_code == 401
    clock["t"] += 2  # past T+29m
    assert _login(client, "target", PASSWORD).status_code == 200


def test_four_failures_then_the_window_passes_do_not_lock(clock):
    client = TestClient(app)
    for _ in range(4):
        _login(client, "target", WRONG)
    clock["t"] += 15 * 60 + 1  # a new window starts
    assert _login(client, "target", WRONG).status_code == 401
    assert _login(client, "target", PASSWORD).status_code == 200


def test_thirty_failures_from_one_address_give_429_whatever_the_username(clock):
    client = TestClient(app)
    for index in range(30):
        response = _login(client, f"guess-{index:03d}", WRONG)
        assert response.status_code == 401
    refused = _login(client, "bystander", PASSWORD)  # even a real account is refused for this address now
    assert refused.status_code == 429
    assert refused.json() == {"detail": "too many login attempts; wait and try again"}
    clock["t"] += 15 * 60 + 1
    assert _login(client, "bystander", PASSWORD).status_code == 200


def test_the_ip_counter_only_counts_failures(clock):
    client = TestClient(app)
    for _ in range(29):
        _login(client, "bystander", PASSWORD)  # successes do not add up to a limit
    assert _login(client, "bystander", PASSWORD).status_code == 200


def test_attempts_on_a_locked_account_do_not_extend_the_lock(clock):
    client = TestClient(app)
    for _ in range(5):
        _login(client, "target", WRONG)  # the fifth sets the lock: until T+15m
    clock["t"] += 600  # T+10m, still locked
    for _ in range(3):
        assert _login(client, "target", WRONG).status_code == 401  # refused, and counted for nothing
    clock["t"] += 299  # T+14m59s: the lock still holds, so the right password is refused
    assert _login(client, "target", PASSWORD).status_code == 401
    clock["t"] += 1  # T+15m: the lock set at T has run its 15 minutes and was not pushed back
    assert _login(client, "target", PASSWORD).status_code == 200


def test_an_admin_reset_clears_the_lock_at_once(clock):
    admin = signed_in("root-admin")
    target = accounts.get_user(username="target")
    client = TestClient(app)
    for _ in range(5):
        _login(client, "target", WRONG)
    assert _login(client, "target", PASSWORD).status_code == 401
    reset = admin.post(f"/admin/users/{target['id']}/reset-password", json={"temporary_password": "temp-passphrase-7"})
    assert reset.status_code == 200
    assert _login(TestClient(app), "target", "temp-passphrase-7").status_code == 200  # no wait for the lock
