"""Admin user, team and project-membership routes; last-admin protection; grant caps; the admin CLI (phase U1)."""

import threading

import pytest
from fastapi.testclient import TestClient

from auth_support import PASSWORD, accept_first_password, first_admin, fixed_clock, make_user, signed_in
from factory import accounts, cli
from factory.accounts import AccountError
from factory.api import app

pytestmark = pytest.mark.real_auth


def _admin_pair(monkeypatch):
    """Two enabled admins: the first is the setup admin, the second is created by the first."""
    fixed_clock(monkeypatch)
    root = first_admin()
    second = make_user(root, "second-admin", global_role="admin")
    return root, second


# ---- admin only ----------------------------------------------------------------------------------------------------

def test_admin_routes_refuse_members(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "plain-member")
    member = signed_in("plain-member")
    accept_first_password(member, "plain-member")
    assert member.get("/admin/users").status_code == 403
    assert member.get("/admin/users").json() == {"detail": "admin only"}
    assert member.post("/admin/users", json={"username": "x-new-user", "password": PASSWORD}).status_code == 403


def test_admin_creates_a_user_who_must_change_the_password(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    created = admin.post("/admin/users", json={"username": "new-hire", "password": PASSWORD,
                                               "display_name": "New Hire"})
    assert created.status_code == 201
    assert created.json()["must_change_pw"] is True
    assert "pw_hash" not in created.text
    assert admin.post("/admin/users", json={"username": "new-hire", "password": PASSWORD}).status_code == 409


# ---- last admin ----------------------------------------------------------------------------------------------------

def test_the_last_enabled_admin_cannot_be_disabled_or_demoted(monkeypatch):
    fixed_clock(monkeypatch)
    first_admin()
    only = accounts.get_user(username="root-admin")
    with pytest.raises(AccountError) as demote:
        accounts.set_role(only["id"], "member")
    assert demote.value.status == 409
    with pytest.raises(AccountError) as disable:
        accounts.set_disabled(only["id"], True)
    assert disable.value.status == 409
    assert accounts.count_enabled_admins() == 1


def test_disabling_one_of_two_admins_is_allowed_then_the_other_is_protected(monkeypatch):
    _admin_pair(monkeypatch)
    root = accounts.get_user(username="root-admin")
    second = accounts.get_user(username="second-admin")
    accounts.set_disabled(second["id"], True)
    with pytest.raises(AccountError) as err:
        accounts.set_disabled(root["id"], True)
    assert err.value.status == 409
    assert accounts.get_user(user_id=root["id"])["disabled"] is False


def test_two_concurrent_disables_of_the_last_two_admins_leave_one_admin(monkeypatch):
    _admin_pair(monkeypatch)
    ids = [accounts.get_user(username="root-admin")["id"], accounts.get_user(username="second-admin")["id"]]
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def disable(user_id):
        barrier.wait()
        try:
            accounts.set_disabled(user_id, True)
            outcome = "ok"
        except AccountError as exc:
            outcome = exc.status
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=disable, args=(uid,)) for uid in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(map(str, results)) == ["409", "ok"]
    assert accounts.count_enabled_admins() == 1


# ---- no self changes, no mass assignment ---------------------------------------------------------------------------

def test_nobody_changes_their_own_role_or_status_but_can_change_their_name(monkeypatch):
    root, second = _admin_pair(monkeypatch)
    me = accounts.get_user(username="root-admin")["id"]
    assert root.patch(f"/admin/users/{me}", json={"global_role": "member"}).status_code == 403
    assert root.patch(f"/admin/users/{me}", json={"disabled": True}).status_code == 403
    renamed = root.patch(f"/admin/users/{me}", json={"display_name": "Root"})
    assert renamed.status_code == 200
    assert renamed.json()["global_role"] == "admin"


def test_extra_fields_are_refused_and_the_body_is_not_echoed(monkeypatch):
    root, _ = _admin_pair(monkeypatch)
    me = accounts.get_user(username="root-admin")["id"]
    response = root.patch(f"/admin/users/{me}", json={"display_name": "Root", "pw_hash": "SENTINEL-hash-value-x"})
    assert response.status_code == 422
    assert "SENTINEL-hash-value-x" not in response.text
    assert root.patch(f"/admin/users/{me}", json={"id": 999}).status_code == 422


def test_a_member_cannot_promote_themselves(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    member_record = make_user(admin, "climber")
    member = signed_in("climber")
    accept_first_password(member, "climber")
    response = member.patch(f"/admin/users/{member_record['id']}", json={"global_role": "admin"})
    assert response.status_code == 403
    assert accounts.get_user(user_id=member_record["id"])["global_role"] == "member"


def test_only_an_admin_can_grant_the_admin_role(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "helper")
    target = make_user(admin, "target-user")
    helper = signed_in("helper")
    accept_first_password(helper, "helper")
    assert helper.patch(f"/admin/users/{target['id']}", json={"global_role": "admin"}).status_code == 403


# ---- grant cap -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("granter_global, granter_role, requested, allowed", [
    ("admin", None, "owner", True),
    ("member", "maintainer", "developer", True),
    ("member", "maintainer", "maintainer", True),
    ("member", "maintainer", "owner", False),
    ("member", "developer", "approver", False),
    ("member", None, "viewer", False),
])
def test_a_grant_can_never_exceed_the_granters_own_role(granter_global, granter_role, requested, allowed):
    assert accounts.can_grant_project_role(granter_global, granter_role, requested) is allowed


def test_admin_grants_a_project_role_and_it_is_listed_and_revoked(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    member = make_user(admin, "contributor")
    granted = admin.put("/admin/projects/demo-alpha/members",
                        json={"principal_type": "user", "principal_id": member["id"], "role": "developer"})
    assert granted.status_code == 200
    members = admin.get("/admin/projects/demo-alpha/members").json()["members"]
    assert [(m["principal_type"], m["role"]) for m in members] == [("user", "developer")]
    assert members[0]["granted_by"] == accounts.get_user(username="root-admin")["id"]
    assert admin.delete(f"/admin/projects/demo-alpha/members/user/{member['id']}").status_code == 200
    assert admin.delete(f"/admin/projects/demo-alpha/members/user/{member['id']}").status_code == 404


def test_nobody_grants_themselves_a_project_role(monkeypatch):
    root, _ = _admin_pair(monkeypatch)
    me = accounts.get_user(username="root-admin")["id"]
    response = root.put("/admin/projects/demo-alpha/members",
                        json={"principal_type": "user", "principal_id": me, "role": "owner"})
    assert response.status_code == 403


def test_grant_rejects_unknown_fields_and_roles(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    member = make_user(admin, "bad-grant")
    body = {"principal_type": "user", "principal_id": member["id"], "role": "god"}
    assert admin.put("/admin/projects/demo-alpha/members", json=body).status_code == 422
    body = {"principal_type": "user", "principal_id": member["id"], "role": "viewer", "granted_by": 1}
    assert admin.put("/admin/projects/demo-alpha/members", json=body).status_code == 422


def test_effective_role_is_the_highest_of_direct_and_team_grants(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    member = make_user(admin, "effective")
    team = admin.post("/admin/teams", json={"slug": "reviewers", "name": "Reviewers"}).json()
    admin.post(f"/admin/teams/{team['id']}/members", json={"user_id": member["id"]})
    admin.put("/admin/projects/demo-alpha/members",
              json={"principal_type": "user", "principal_id": member["id"], "role": "developer"})
    admin.put("/admin/projects/demo-alpha/members",
              json={"principal_type": "team", "principal_id": team["id"], "role": "approver"})
    assert accounts.effective_project_role(member["id"], "demo-alpha") == "approver"
    assert accounts.effective_project_role(member["id"], "demo-beta") is None
    accounts.set_disabled(member["id"], True)
    assert accounts.effective_project_role(member["id"], "demo-alpha") is None


def test_a_global_admin_is_owner_everywhere(monkeypatch):
    fixed_clock(monkeypatch)
    root = accounts.create_user("boss", PASSWORD, global_role="admin")
    assert accounts.effective_project_role(root["id"], "demo-alpha") == "owner"


# ---- reset ---------------------------------------------------------------------------------------------------------

def test_a_maintainer_cannot_overwrite_or_revoke_an_owner_grant(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    for name in ("maint", "owner-person", "other"):
        make_user(admin, name)
    maint = accounts.get_user(username="maint")["id"]
    owner = accounts.get_user(username="owner-person")["id"]
    other = accounts.get_user(username="other")["id"]
    admin.put("/admin/projects/demo-alpha/members", json={"principal_type": "user", "principal_id": maint,
                                                          "role": "maintainer"})
    admin.put("/admin/projects/demo-alpha/members", json={"principal_type": "user", "principal_id": owner,
                                                          "role": "owner"})
    # the maintainer acts through the accounts layer (no route lets a member grant yet)
    with pytest.raises(AccountError) as overwrite:
        accounts.grant_project_role("demo-alpha", "user", owner, "viewer", granted_by=maint,
                                    granter_global_role="member")
    assert overwrite.value.status == 403
    assert accounts.project_grant("demo-alpha", "user", owner) == "owner"
    with pytest.raises(AccountError) as revoke:
        accounts.revoke_project_role("demo-alpha", "user", owner, granted_by=maint, granter_global_role="member")
    assert revoke.value.status == 403
    assert accounts.project_grant("demo-alpha", "user", owner) == "owner"
    # a maintainer may grant up to its own rank, and no higher
    accounts.grant_project_role("demo-alpha", "user", other, "maintainer", granted_by=maint,
                                granter_global_role="member")
    with pytest.raises(AccountError) as above:
        accounts.grant_project_role("demo-alpha", "user", other, "owner", granted_by=maint,
                                    granter_global_role="member")
    assert above.value.status == 403
    # an admin may overwrite and revoke the owner grant
    assert admin.put("/admin/projects/demo-alpha/members",
                     json={"principal_type": "user", "principal_id": owner, "role": "viewer"}).status_code == 200
    assert admin.delete(f"/admin/projects/demo-alpha/members/user/{owner}").status_code == 200


def test_admin_reset_forces_a_change_and_ends_sessions_and_tokens(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    member = make_user(admin, "forgetful")
    member_client = signed_in("forgetful")
    accept_first_password(member_client, "forgetful")
    token = member_client.post("/auth/tokens", json={"name": "keep"}).json()["token"]
    assert member_client.get("/auth/me").status_code == 200
    reset = admin.post(f"/admin/users/{member['id']}/reset-password", json={"temporary_password": "temp-passphrase-7"})
    assert reset.status_code == 200
    assert member_client.get("/auth/me").status_code == 401
    assert TestClient(app).get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    again = signed_in("forgetful", "temp-passphrase-7")
    assert again.get("/auth/me").json()["must_change_pw"] is True


def test_reset_refuses_a_weak_temporary_password(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    member = make_user(admin, "weak-reset")
    response = admin.post(f"/admin/users/{member['id']}/reset-password", json={"temporary_password": "short"})
    assert response.status_code == 422
    assert "short" not in response.text


# ---- teams ---------------------------------------------------------------------------------------------------------

def test_team_membership_round_trip_and_no_self_membership(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    member = make_user(admin, "teammate")
    team = admin.post("/admin/teams", json={"slug": "core", "name": "Core"}).json()
    assert admin.post("/admin/teams", json={"slug": "core", "name": "Dup"}).status_code == 409
    assert admin.post(f"/admin/teams/{team['id']}/members", json={"user_id": member["id"]}).status_code == 201
    listed = admin.get(f"/admin/teams/{team['id']}/members").json()["members"]
    assert [m["username"] for m in listed] == ["teammate"]
    me = accounts.get_user(username="root-admin")["id"]
    assert admin.post(f"/admin/teams/{team['id']}/members", json={"user_id": me}).status_code == 403
    assert admin.delete(f"/admin/teams/{team['id']}/members/{member['id']}").status_code == 200
    assert admin.delete(f"/admin/teams/{team['id']}/members/{member['id']}").status_code == 404
    assert admin.delete(f"/admin/teams/{team['id']}").status_code == 200


def test_deleting_a_team_removes_its_project_grants(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    team = admin.post("/admin/teams", json={"slug": "temp-team", "name": ""}).json()
    admin.put("/admin/projects/demo-alpha/members",
              json={"principal_type": "team", "principal_id": team["id"], "role": "viewer"})
    admin.delete(f"/admin/teams/{team['id']}")
    assert admin.get("/admin/projects/demo-alpha/members").json()["members"] == []


# ---- admin CLI -----------------------------------------------------------------------------------------------------

def _prompts(monkeypatch, username, passwords):
    monkeypatch.setattr("builtins.input", lambda prompt="": username)
    values = iter(passwords)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(values))


def test_cli_admin_create_makes_an_admin_and_refuses_a_duplicate(monkeypatch, capsys):
    _prompts(monkeypatch, "cli-admin", [PASSWORD, PASSWORD])
    cli.main(["admin", "create"])
    created = accounts.get_user(username="cli-admin")
    assert created["global_role"] == "admin"
    assert PASSWORD not in capsys.readouterr().out
    _prompts(monkeypatch, "cli-admin", [PASSWORD, PASSWORD])
    with pytest.raises(SystemExit) as err:
        cli.main(["admin", "create"])
    assert err.value.code == 1


def test_cli_admin_create_refuses_mismatched_passwords(monkeypatch):
    _prompts(monkeypatch, "mismatch", [PASSWORD, PASSWORD + "x"])
    with pytest.raises(SystemExit):
        cli.main(["admin", "create"])
    assert accounts.get_user(username="mismatch") is None


def test_cli_reset_password_sets_must_change_and_ends_sessions(monkeypatch):
    fixed_clock(monkeypatch)
    accounts.create_user("resetee", PASSWORD)
    _prompts(monkeypatch, "", ["cli-temp-passphrase-1", "cli-temp-passphrase-1"])
    cli.main(["admin", "reset-password", "Resetee"])
    assert accounts.get_user(username="resetee")["must_change_pw"] is True
    with pytest.raises(SystemExit):
        cli.main(["admin", "reset-password", "nobody-here"])


def test_cli_unlock_clears_a_username_lock(monkeypatch, capsys):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "locked-one")
    for _ in range(5):
        TestClient(app).post("/auth/login", json={"username": "locked-one", "password": "not-the-password-1"})
    assert TestClient(app).post("/auth/login", json={"username": "locked-one", "password": PASSWORD}).status_code == 401
    cli.main(["admin", "unlock", "Locked-One"])
    assert "locked-one" in capsys.readouterr().out
    assert TestClient(app).post("/auth/login", json={"username": "locked-one", "password": PASSWORD}).status_code == 200


def test_cli_unlock_ip_clears_the_address_budget(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "bystander2")
    remote = dict(client=("203.0.113.9", 50000))
    for index in range(30):
        TestClient(app, **remote).post("/auth/login", json={"username": f"guess-{index:03d}",
                                                            "password": "not-the-password-1"})
    refused = TestClient(app, **remote).post("/auth/login", json={"username": "bystander2", "password": PASSWORD})
    assert refused.status_code == 429
    cli.main(["admin", "unlock", "bystander2", "--ip", "203.0.113.9"])
    assert TestClient(app, **remote).post("/auth/login", json={"username": "bystander2",
                                                               "password": PASSWORD}).status_code == 200


def test_cli_unlock_refuses_a_bad_address(monkeypatch):
    with pytest.raises(SystemExit):
        cli.main(["admin", "unlock", "someone", "--ip", "not-an-ip"])


def test_cli_reset_password_clears_a_lock_and_the_temporary_password_signs_in(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "locked-reset")
    for _ in range(5):
        TestClient(app).post("/auth/login", json={"username": "locked-reset", "password": "not-the-password-1"})
    assert TestClient(app).post("/auth/login", json={"username": "locked-reset",
                                                     "password": PASSWORD}).status_code == 401
    _prompts(monkeypatch, "", ["cli-temp-passphrase-2", "cli-temp-passphrase-2"])
    cli.main(["admin", "reset-password", "locked-reset"])
    signed = TestClient(app).post("/auth/login", json={"username": "locked-reset",
                                                       "password": "cli-temp-passphrase-2"})
    assert signed.status_code == 200  # the lock did not survive the reset
    assert signed.json()["must_change_pw"] is True


def test_cli_with_no_arguments_still_starts_the_api(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli.uvicorn, "run", lambda target, **kwargs: seen.update(target=target, **kwargs))
    cli.main([])
    assert seen["target"] == "factory.api:app"
    assert seen["host"] == "127.0.0.1"
