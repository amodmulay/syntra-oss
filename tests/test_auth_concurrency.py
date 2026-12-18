"""Sign-in under concurrency: the attempt budget holds when many guesses arrive at once, password hashing is bounded
to a few at a time, and IPv6 addresses share a budget per /64 (phase U1 review, M4)."""

import threading
import time

import pytest
from fastapi.testclient import TestClient

from auth_support import PASSWORD, fixed_clock, first_admin, make_user
from factory import accounts
from factory.api import app

pytestmark = pytest.mark.real_auth

WRONG = "not-the-password-1"


def test_forty_concurrent_wrong_guesses_hash_the_users_password_at_most_five_times(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "contested")
    target_hash = accounts.user_row(username="contested")["pw_hash"]
    real_verify = accounts.verify_password
    evaluated = []
    guard = threading.Lock()

    def slow_verify(stored, password):
        if stored == target_hash:
            with guard:
                evaluated.append(1)
            time.sleep(0.3)  # a slow hash, so the attempts overlap
        return real_verify(stored, password)

    monkeypatch.setattr(accounts, "verify_password", slow_verify)
    monkeypatch.setattr(accounts, "HASH_SLOT_WAIT_SECONDS", 30)  # so a slow machine cannot turn a wait into a 503
    barrier = threading.Barrier(40)
    statuses = []

    def attempt():
        client = TestClient(app)
        barrier.wait()
        response = client.post("/auth/login", json={"username": "contested", "password": WRONG})
        with guard:
            statuses.append(response.status_code)

    threads = [threading.Thread(target=attempt) for _ in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(statuses) == 40
    assert len(evaluated) <= accounts.USER_FAILURES_BEFORE_LOCK
    assert set(statuses) == {401}  # the rest get the same generic answer, with no 429 and no 503


def test_when_every_hash_slot_is_busy_login_and_password_change_answer_503_and_count_nothing(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "patient")
    monkeypatch.setattr(accounts, "HASH_SLOT_WAIT_SECONDS", 0.05)
    held = 0
    try:
        for _ in range(accounts.HASH_SLOTS):
            assert accounts._hash_slots.acquire(timeout=1)
            held += 1
        login = TestClient(app).post("/auth/login", json={"username": "patient", "password": WRONG})
        change = admin.post("/auth/password", json={"current": PASSWORD, "new": "brand-new-passphrase-2"})
    finally:
        for _ in range(held):
            accounts._hash_slots.release()
    assert login.status_code == 503
    assert login.json() == {"detail": "server busy, try again"}
    assert change.status_code == 503
    assert accounts.failure_state(accounts.user_limit_key("patient"), accounts.now()) == (0, 0)
    assert TestClient(app).post("/auth/login", json={"username": "patient", "password": PASSWORD}).status_code == 200


def test_address_keys_group_ipv6_by_slash_64():
    assert accounts.address_key("2001:db8:1:2::1") == accounts.address_key("2001:db8:1:2:ffff:ffff:ffff:ffff")
    assert accounts.address_key("2001:db8:1:2::1") == "2001:db8:1:2::/64"
    assert accounts.address_key("2001:db8:1:3::1") != accounts.address_key("2001:db8:1:2::1")
    assert accounts.ip_limit_key("2001:db8:1:2::9") == "ip:2001:db8:1:2::/64"
    assert accounts.address_key("::ffff:192.0.2.7") == "192.0.2.7"
    assert accounts.address_key("192.0.2.7") == "192.0.2.7"
    assert accounts.address_key("testclient") == "testclient"


def test_addresses_in_one_slash_64_share_one_sign_in_budget(monkeypatch):
    monkeypatch.setenv("FACTORY_TRUST_PROXY", "1")
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "bystander3")
    for index in range(30):
        response = TestClient(app).post(
            "/auth/login", json={"username": f"guess-{index:03d}", "password": WRONG},
            headers={"X-Forwarded-For": f"2001:db8:7:7::{index + 1:x}"})
        assert response.status_code == 401
    refused = TestClient(app).post(
        "/auth/login", json={"username": "bystander3", "password": PASSWORD},
        headers={"X-Forwarded-For": "2001:db8:7:7:dead:beef::1"})
    assert refused.status_code == 429  # a 31st address in the same /64 is refused, even for a real account
    other = TestClient(app).post(
        "/auth/login", json={"username": "bystander3", "password": PASSWORD},
        headers={"X-Forwarded-For": "2001:db8:7:8::1"})
    assert other.status_code == 200  # another /64 is a separate budget
