"""Password hashes, the password and username rules, and the timing shape of a login (phase U1)."""

import base64

import pytest

from auth_support import PASSWORD, fixed_clock, signed_in
from factory import accounts
from factory.accounts import AccountError


def test_production_cost_is_the_documented_one():
    assert accounts.DEFAULT_SCRYPT == (15, 8, 1)  # n=2**15, r=8, p=1
    assert accounts.SCRYPT_MAXMEM == 64 * 1024 * 1024
    assert accounts.SCRYPT_DKLEN == 32


def test_hash_has_the_stored_format_and_a_16_byte_salt():
    stored = accounts.hash_password("correct-horse-42", params=accounts.DEFAULT_SCRYPT)
    parts = stored.split("$")
    assert parts[:4] == ["scrypt", "15", "8", "1"]
    assert len(base64.b64decode(parts[4], validate=True)) == 16
    assert len(base64.b64decode(parts[5], validate=True)) == 32


def test_verify_accepts_the_right_password_and_refuses_others():
    stored = accounts.hash_password("correct-horse-42")
    assert accounts.verify_password(stored, "correct-horse-42")
    assert not accounts.verify_password(stored, "correct-horse-43")
    assert not accounts.verify_password("not-a-hash", "correct-horse-42")


def test_each_hash_gets_its_own_salt():
    assert accounts.hash_password("correct-horse-42") != accounts.hash_password("correct-horse-42")


def test_verify_compares_in_constant_time(monkeypatch):
    stored = accounts.hash_password("correct-horse-42")
    calls = []
    real = accounts.hmac.compare_digest

    def spy(a, b):
        calls.append(1)
        return real(a, b)

    monkeypatch.setattr(accounts.hmac, "compare_digest", spy)
    accounts.verify_password(stored, "correct-horse-42")
    assert calls == [1]


def test_rehash_is_needed_only_when_stored_params_differ(monkeypatch):
    monkeypatch.setattr(accounts, "SCRYPT_PARAMS", (10, 8, 1))
    old = accounts.hash_password("correct-horse-42")
    assert not accounts.needs_rehash(old)
    monkeypatch.setattr(accounts, "SCRYPT_PARAMS", (11, 8, 1))
    assert accounts.needs_rehash(old)
    assert accounts.needs_rehash("garbage")


def test_login_upgrades_an_old_hash_and_keeps_the_password(monkeypatch):
    fixed_clock(monkeypatch)
    accounts.create_user("upgrader", PASSWORD)
    before = accounts.user_row(username="upgrader")["pw_hash"]
    monkeypatch.setattr(accounts, "SCRYPT_PARAMS", (11, 8, 1))
    signed_in("upgrader")
    after = accounts.user_row(username="upgrader")["pw_hash"]
    assert after != before
    assert after.split("$")[1] == "11"
    assert accounts.verify_password(after, PASSWORD)


def test_unknown_user_still_spends_one_hash(monkeypatch):
    accounts._dummy_hash_for(tuple(accounts.SCRYPT_PARAMS))  # warm the cache so only the login cost is counted
    calls = []
    real = accounts._derive

    def counting(*args):
        calls.append(1)
        return real(*args)

    monkeypatch.setattr(accounts, "_derive", counting)
    assert accounts.check_login_password(None, "correct-horse-42") is False
    assert calls == [1]


def test_wrong_password_spends_the_same_one_hash(monkeypatch):
    stored = accounts.hash_password("correct-horse-42")
    calls = []
    real = accounts._derive

    def counting(*args):
        calls.append(1)
        return real(*args)

    monkeypatch.setattr(accounts, "_derive", counting)
    assert accounts.check_login_password(stored, "wrong-horse-42!") is False
    assert calls == [1]


@pytest.mark.parametrize("password", ["a" * 11, "short-pw-1"])
def test_passwords_shorter_than_twelve_are_refused(password):
    with pytest.raises(AccountError) as err:
        accounts.check_password_policy(password, "someone")
    assert err.value.status == 422
    assert password not in str(err.value)  # the message never echoes the password


def test_length_limits_are_twelve_and_two_hundred_fifty_six():
    accounts.check_password_policy("a" * 12, "someone")
    accounts.check_password_policy("b" * 256, "someone")
    with pytest.raises(AccountError):
        accounts.check_password_policy("c" * 257, "someone")


def test_password_equal_to_the_username_is_refused():
    with pytest.raises(AccountError, match="username"):
        accounts.check_password_policy("Alice.Dev-Admin", "alice.dev-admin")


def test_common_passwords_are_refused_and_there_are_about_thirty():
    assert len(accounts.COMMON_PASSWORDS) >= 30
    with pytest.raises(AccountError, match="too common"):
        accounts.check_password_policy("Password1234", "someone")


def test_there_are_no_composition_rules():
    accounts.check_password_policy("lowercaseonlyphrase", "someone")
    accounts.check_password_policy("1234567890123", "someone")


@pytest.mark.parametrize("name, ok", [
    ("Alice.Dev", True), ("ab", False), ("a" * 33, False), ("-bad", False),
    ("bad name", False), ("x_y-z.1", True), ("trailing\n", False), ("", False),
])
def test_username_rules(name, ok):
    if ok:
        assert accounts.normalize_username(name) == name.lower()
    else:
        with pytest.raises(AccountError):
            accounts.normalize_username(name)


def test_set_password_applies_the_policy_and_can_end_sessions(monkeypatch):
    from factory import accounts as acc
    user = acc.create_user("setter-user", "correct-horse-42")
    with pytest.raises(AccountError):
        acc.set_password(user["id"], "setter-user")  # equal to the username
    acc.set_password(user["id"], "a-brand-new-passphrase", must_change_pw=True)
    row = acc.user_row(user_id=user["id"])
    assert acc.verify_password(row["pw_hash"], "a-brand-new-passphrase")
    assert row["must_change_pw"] == 1


def test_stored_user_never_holds_the_plain_password_and_public_view_omits_the_hash():
    user = accounts.create_user("hash-check", "correct-horse-42")
    assert "pw_hash" not in user
    assert "correct-horse-42" not in str(accounts.user_row(user_id=user["id"])["pw_hash"])
    assert "pw_hash" not in accounts.get_user(user_id=user["id"])
