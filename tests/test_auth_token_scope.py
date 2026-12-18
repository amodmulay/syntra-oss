"""API tokens never act as an account or an admin. /admin/*, the password change and session ends refuse every token.
A capped token gets at most its cap inside its projects (the U2 rule in factory/auth.py). A token can be scoped only
to projects its creator belongs to, or to any well-formed id when the creator is an admin (phase U1 review, M1)."""

import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from auth_support import PASSWORD, accept_first_password, fixed_clock, first_admin, make_user, signed_in
from factory import accounts, auth
from factory.api import app

pytestmark = pytest.mark.real_auth

REFUSED = {"detail": "not available to API tokens"}
NEW_PASSWORD = "brand-new-passphrase-2"


def _token(client, **body):
    response = client.post("/auth/tokens", json={"name": "scoped", **body})
    assert response.status_code == 201, response.text
    return response.json()["token"]


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_a_capped_viewer_token_is_refused_on_admin_and_password_routes(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    token = _token(admin, role_cap="viewer")
    bearer = TestClient(app)
    created = bearer.post("/admin/users", json={"username": "made-by-token", "password": PASSWORD},
                          headers=_bearer(token))
    assert created.status_code == 403
    assert created.json() == REFUSED
    assert accounts.get_user(username="made-by-token") is None
    changed = bearer.post("/auth/password", json={"current": PASSWORD, "new": NEW_PASSWORD}, headers=_bearer(token))
    assert changed.status_code == 403
    assert changed.json() == REFUSED
    assert signed_in("root-admin").get("/auth/me").status_code == 200  # the password did not change


def test_an_uncapped_token_is_refused_on_admin_and_password_routes_too(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    token = _token(admin)
    bearer = TestClient(app)
    created = bearer.post("/admin/users", json={"username": "uncapped-made", "password": PASSWORD},
                          headers=_bearer(token))
    assert created.status_code == 403
    assert created.json() == REFUSED
    assert accounts.get_user(username="uncapped-made") is None
    assert bearer.post("/auth/password", json={"current": PASSWORD, "new": NEW_PASSWORD},
                       headers=_bearer(token)).status_code == 403


def test_every_admin_route_refuses_a_token(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    token = _token(admin, role_cap="owner")
    bearer = TestClient(app)
    # FastAPI keeps included routers whole, so the admin routes are read from the auth router itself
    routes = [(route.path, method) for route in auth.router.routes
              if isinstance(route, APIRoute) and route.path.startswith("/admin/") for method in route.methods]
    assert len(routes) >= 13  # the known admin surface; a route added later is covered as well
    for path, method in routes:
        concrete = re.sub(r"\{[^}]+\}", "1", path)
        response = bearer.request(method, concrete, json={}, headers=_bearer(token))
        assert response.status_code == 403, (method, path, response.text)
        assert response.json() == REFUSED, (method, path)


def test_a_token_cannot_end_sessions_but_can_still_revoke_itself(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    created = admin.post("/auth/tokens", json={"name": "self"}).json()
    bearer = TestClient(app)
    assert bearer.delete("/auth/sessions/anything", headers=_bearer(created["token"])).json() == REFUSED
    assert bearer.delete(f"/auth/tokens/{created['id']}", headers=_bearer(created["token"])).status_code == 200


def test_a_token_can_revoke_only_itself(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    token_a = admin.post("/auth/tokens", json={"name": "a"}).json()
    token_b = admin.post("/auth/tokens", json={"name": "b"}).json()
    bearer = TestClient(app)
    refused = bearer.delete(f"/auth/tokens/{token_b['id']}", headers=_bearer(token_a["token"]))
    assert refused.status_code == 403
    assert refused.json() == REFUSED
    assert bearer.get("/auth/me", headers=_bearer(token_b["token"])).status_code == 200  # B still works
    assert bearer.delete(f"/auth/tokens/{token_a['id']}", headers=_bearer(token_a["token"])).status_code == 200
    assert bearer.get("/auth/me", headers=_bearer(token_a["token"])).status_code == 401


def test_a_token_can_be_scoped_only_to_projects_its_creator_belongs_to(monkeypatch):
    fixed_clock(monkeypatch)
    admin = first_admin()
    make_user(admin, "member-x")
    member = signed_in("member-x")
    accept_first_password(member, "member-x")
    refused = member.post("/auth/tokens", json={"name": "x", "project_ids": ["demo-alpha"]})
    assert refused.status_code == 403
    assert refused.json() == {"detail": "a token can be scoped only to projects you belong to"}
    member_id = accounts.get_user(username="member-x")["id"]
    admin.put("/admin/projects/demo-alpha/members",
              json={"principal_type": "user", "principal_id": member_id, "role": "viewer"})
    assert member.post("/auth/tokens", json={"name": "x", "project_ids": ["demo-alpha"]}).status_code == 201
    # an admin may scope to a well-formed id that does not exist yet; a malformed id is refused for everyone
    assert admin.post("/auth/tokens", json={"name": "future", "project_ids": ["not-made-yet"]}).status_code == 201
    assert admin.post("/auth/tokens", json={"name": "bad", "project_ids": ["Bad_ID"]}).status_code == 422


def test_a_capped_token_gets_at_most_its_cap_inside_its_projects_and_never_admin_power(monkeypatch):
    fixed_clock(monkeypatch)
    admin_id = accounts.create_user("u2-admin", PASSWORD, global_role="admin")["id"]
    dev_id = accounts.create_user("u2-dev", PASSWORD)["id"]
    accounts.grant_project_role("demo-alpha", "user", dev_id, "developer", granted_by=admin_id,
                                granter_global_role="admin")

    def token(user_id, role_cap=None, project_ids=None, global_role="member"):
        return auth.Principal(user_id=user_id, username="x", global_role=global_role, via="token",
                              role_cap=role_cap, project_ids=project_ids)

    assert auth.capped_project_role(token(dev_id, "viewer", ["demo-alpha"]), "demo-alpha") == "viewer"
    assert auth.capped_project_role(token(dev_id, "owner", ["demo-alpha"]), "demo-alpha") == "developer"
    assert auth.capped_project_role(token(dev_id, "owner", ["demo-beta"]), "demo-alpha") is None
    # an admin's capped token has no implied owner: only real grants count
    assert auth.capped_project_role(token(admin_id, "owner", ["demo-alpha"], "admin"), "demo-alpha") is None
    assert auth.is_capped(token(dev_id)) is False
    with pytest.raises(ValueError):
        auth.capped_project_role(token(dev_id), "demo-alpha")
