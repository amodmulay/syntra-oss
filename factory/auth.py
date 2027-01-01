"""HTTP layer for accounts (phase U1): sign-in, sessions, API tokens, first-run setup and admin user routes.

Routes:
  GET  /setup, GET /login                     static pages (no data embedded; /setup is 404 once a user exists)
  POST /auth/setup                            first admin, only while zero users exist, needs the setup token
  POST /auth/login, POST /auth/logout         cookie session, HttpOnly, SameSite=Strict. The name is
                                              `__Host-syntra_session` over https (Secure), else `syntra_session`
  GET  /auth/me                               who am I, plus the CSRF value for this session
  POST /auth/password                         change own password (rotates the session, ends the others and
                                              every API token; not for API tokens)
  GET  /auth/sessions, DELETE /auth/sessions/{handle}
  GET  /auth/tokens, POST /auth/tokens, DELETE /auth/tokens/{id}
  /admin/...                                  user, team and project-membership management (admin only in U1)

`current_principal` is the one place a request becomes a Principal. Phase U1 does not attach it to the existing
routes, so those are unchanged; phase U2 adds the permission checks. Secrets (passwords, session cookie values,
token secrets) are never written to responses, logs or exceptions. The one exception: a new API token is shown
once, in the 201 response of its creation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import MutableHeaders
from starlette.middleware.trustedhost import TrustedHostMiddleware

from factory import accounts
from factory.accounts import AccountError

COOKIE_NAME = "syntra_session"  # plain http (dev)
SECURE_COOKIE_NAME = "__Host-syntra_session"  # used only with Secure: the __Host- prefix needs Secure, Path=/, no Domain
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
# FACTORY_ALLOWED_HOSTS overrides. Starlette keeps the brackets of an IPv6 Host, so "[::1]" is listed as well.
DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "::1", "[::1]", "testserver")
BOOTSTRAP_TOKEN_MIN = 32
TOKEN_REFUSED = "not available to API tokens"
# Headers that mean a reverse proxy is in front. Auth-off mode refuses them: it trusts every request as the admin.
FORWARDED_HEADERS = frozenset({b"forwarded", b"x-forwarded-for", b"x-forwarded-host", b"x-forwarded-port",
                               b"x-forwarded-proto", b"x-real-ip"})
PAGE_PATHS = frozenset({"/login", "/setup"})
PAGE_HEADERS = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff"}
MUST_CHANGE_ALLOWED = frozenset({"/auth/me", "/auth/password", "/auth/logout"})
SETUP_FAILURES_LIMIT = 10
STATIC_DIR = Path(__file__).parent / "static"

router = APIRouter()


# ---- principal and public marker -----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Principal:
    user_id: int
    username: str
    global_role: str
    via: str  # 'session' | 'token' | 'dev' | 'test'
    token_id: int | None = None
    role_cap: str | None = None
    project_ids: list[str] | None = None
    csrf: str | None = None
    must_change_pw: bool = False


def public(reason: str):
    """Mark a route as open on purpose. The reason is recorded on the function for the permission layer (phase U2)."""

    def _open() -> None:
        return None

    _open.__perm__ = ("public", reason)  # type: ignore[attr-defined]
    return _open


# ---- settings read at call time (tests change them with monkeypatch) ------------------------------------------------

def auth_mode() -> str:
    """'off' only when FACTORY_AUTH is exactly off. Anything else, including a typo, keeps auth on."""
    return "off" if os.environ.get("FACTORY_AUTH", "on").strip().lower() == "off" else "on"


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _bounded(name: str, default: float, low: float, high: float) -> float:
    """A number from the environment, clamped to [low, high]. Not a number, inf or nan gives the default."""
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return float(default)
    if not math.isfinite(value):
        return float(default)
    return min(max(value, low), high)


def session_idle_seconds() -> int:
    return int(_bounded("FACTORY_SESSION_IDLE_HOURS", 8, 0.25, 720) * 3600)


def session_absolute_seconds() -> int:
    return int(_bounded("FACTORY_SESSION_DAYS", 7, 1, 90) * 86400)


def allowed_hosts() -> list[str]:
    names = [h.strip().lower() for h in os.environ.get("FACTORY_ALLOWED_HOSTS", "").split(",") if h.strip()]
    return names or list(DEFAULT_ALLOWED_HOSTS)


def public_origin() -> str | None:
    """FACTORY_PUBLIC_ORIGIN, for example https://factory.example.com. When set, the CSRF Origin check compares to it."""
    return os.environ.get("FACTORY_PUBLIC_ORIGIN", "").strip().rstrip("/").lower() or None


def trust_proxy() -> bool:
    return _flag("FACTORY_TRUST_PROXY")


def cookie_secure(request: Request) -> bool:
    return request.url.scheme == "https" or _flag("FACTORY_COOKIE_SECURE")


def cookie_name(request: Request) -> str:
    """The name the session cookie is set and read under: the prefixed name exactly when the cookie is Secure."""
    return SECURE_COOKIE_NAME if cookie_secure(request) else COOKIE_NAME


def client_ip(request: Request) -> str:
    """The client address. X-Forwarded-For is read only when FACTORY_TRUST_PROXY is on, and then only its last
    entry (the one the trusted proxy appended). Anything that is not an IP address is ignored."""
    if trust_proxy():
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            candidate = forwarded.split(",")[-1].strip()
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                pass
    return request.client.host if request.client else "unknown"


def csrf_for(token: str) -> str:
    """The CSRF value of a session: derived from its cookie value, so the server can return it again after a reload
    and nothing outside the browser can compute it. Only its hash is stored."""
    return hmac.new(token.encode("utf-8"), b"syntra-csrf-v1", "sha256").hexdigest()


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=401, detail="authentication required")


# ---- request checks ------------------------------------------------------------------------------------------------

def _check_origin(request: Request) -> None:
    """If the browser sent an Origin, it must be FACTORY_PUBLIC_ORIGIN when that is set; otherwise its host must be
    the host this request was addressed to."""
    origin = request.headers.get("origin")
    if origin is None:
        return
    configured = public_origin()
    if configured is not None:
        allowed = origin.strip().rstrip("/").lower() == configured
    else:
        try:
            origin_host = urlsplit(origin).netloc.lower()
        except ValueError:
            origin_host = ""
        allowed = bool(origin_host) and origin_host == request.headers.get("host", "").lower()
    if not allowed:
        raise HTTPException(status_code=403, detail="cross-site request refused")


def _check_csrf(request: Request, session_row) -> None:
    if request.method in SAFE_METHODS:
        return
    supplied = request.headers.get(CSRF_HEADER, "")
    if not supplied or not hmac.compare_digest(accounts.sha256_hex(supplied), session_row["csrf_hash"]):
        raise HTTPException(status_code=403, detail="csrf token missing or wrong")
    _check_origin(request)


def _token_principal(raw: str) -> Principal:
    if not raw.startswith("syt_"):
        raise _unauthorized()
    row = accounts.token_row_by_hash(accounts.sha256_hex(raw))
    ts = accounts.now()
    if row is None or row["revoked_at"] is not None or ts >= row["expires_at"]:
        raise _unauthorized()
    user = accounts.user_row(user_id=row["user_id"])
    if user is None or user["disabled"]:
        raise _unauthorized()
    if row["last_used_at"] is None or ts - row["last_used_at"] >= accounts.SESSION_WINDOW_CHECK_SECONDS:
        accounts.touch_token(row["id"], ts)
    return Principal(
        user_id=user["id"], username=user["username"], global_role=user["global_role"], via="token",
        token_id=row["id"], role_cap=row["role_cap"],
        project_ids=json.loads(row["project_ids"]) if row["project_ids"] else None,
        must_change_pw=bool(user["must_change_pw"]))


def _session_principal(request: Request) -> Principal:
    raw = request.cookies.get(cookie_name(request))
    if not raw:
        raise _unauthorized()
    id_hash = accounts.sha256_hex(raw)
    row = accounts.session_row(id_hash)
    ts = accounts.now()
    if row is None or row["revoked_at"] is not None:
        raise _unauthorized()
    if ts >= row["expires_at"] or ts - row["last_seen_at"] >= session_idle_seconds():
        raise _unauthorized()
    user = accounts.user_row(user_id=row["user_id"])
    if user is None or user["disabled"]:
        raise _unauthorized()
    _check_csrf(request, row)
    if ts - row["last_seen_at"] >= accounts.SESSION_WINDOW_CHECK_SECONDS:
        accounts.touch_session(id_hash, ts)
    return Principal(
        user_id=user["id"], username=user["username"], global_role=user["global_role"], via="session",
        csrf=csrf_for(raw), must_change_pw=bool(user["must_change_pw"]))


def current_principal(request: Request) -> Principal:
    """Who is calling. Order: dev mode, then bearer token (exempt from CSRF), then session cookie (CSRF checked).
    A user who must change the password can reach only MUST_CHANGE_ALLOWED."""
    if auth_mode() == "off":
        return Principal(user_id=0, username="dev", global_role="admin", via="dev")
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if header and scheme.lower() == "bearer":
        principal = _token_principal(value.strip())
    else:  # no header, or another scheme (a front-end proxy's Basic, say): ignored, and the cookie decides
        principal = _session_principal(request)
    if principal.must_change_pw and request.url.path not in MUST_CHANGE_ALLOWED:
        raise HTTPException(status_code=403, detail="password change required")
    return principal


def _refuse_tokens(principal: Principal) -> None:
    """Account and admin routes need a signed-in person. An API token acts with at most its user's role, and these
    routes are not for tokens at all, capped or not (see CAPPED_TOKEN_RULE)."""
    if principal.via == "token":
        raise HTTPException(status_code=403, detail=TOKEN_REFUSED)


def _admin_gate(principal: Principal = Depends(current_principal)) -> None:
    """A dependency on every /admin route, so a token is refused before the request body is read (a token must not
    learn the body schema from a 422). The admin check itself stays in each route, through _require_admin."""
    _refuse_tokens(principal)


def _require_admin(principal: Principal) -> None:
    _refuse_tokens(principal)
    if principal.global_role != "admin":
        raise HTTPException(status_code=403, detail="admin only")


# ---- sessions ------------------------------------------------------------------------------------------------------

def _start_session(request: Request, response: Response, user_id: int) -> str:
    """A brand-new session and cookie. Returns the CSRF value for the page. Called on every sign-in."""
    token = secrets.token_urlsafe(32)
    csrf = csrf_for(token)
    accounts.insert_session(
        id_hash=accounts.sha256_hex(token), user_id=user_id, csrf_hash=accounts.sha256_hex(csrf),
        expires_at=accounts.now() + session_absolute_seconds(), ip=client_ip(request),
        user_agent=request.headers.get("user-agent", ""))
    response.set_cookie(cookie_name(request), token, max_age=session_absolute_seconds(), httponly=True,
                        samesite="strict", secure=cookie_secure(request), path="/")
    return csrf


def _session_cookie_hash(request: Request) -> str | None:
    raw = request.cookies.get(cookie_name(request))
    return accounts.sha256_hex(raw) if raw else None


def _user_out(user: dict) -> dict:
    return {"id": user["id"], "username": user["username"], "display_name": user["display_name"],
            "global_role": user["global_role"]}


# ---- first-run setup -----------------------------------------------------------------------------------------------

_bootstrap_lock = threading.Lock()
_bootstrap_token: str | None = None


def _configured_bootstrap_token() -> str | None:
    """FACTORY_BOOTSTRAP_TOKEN, or None when unset. A value shorter than BOOTSTRAP_TOKEN_MIN stops startup. The error
    names the variable and never the value."""
    value = os.environ.get("FACTORY_BOOTSTRAP_TOKEN", "")
    if value and len(value) < BOOTSTRAP_TOKEN_MIN:
        raise RuntimeError(f"FACTORY_BOOTSTRAP_TOKEN must be at least {BOOTSTRAP_TOKEN_MIN} characters")
    return value or None


def _expected_setup_token() -> str | None:
    """The setup token while no user exists, else None. Made once per process, kept in memory, never written anywhere."""
    global _bootstrap_token
    with _bootstrap_lock:
        if accounts.count_users() > 0:
            _bootstrap_token = None
            return None
        if _bootstrap_token is None:
            _bootstrap_token = _configured_bootstrap_token() or secrets.token_urlsafe(32)
        return _bootstrap_token


def start_bootstrap() -> None:
    """Startup hook. Refuses a short FACTORY_BOOTSTRAP_TOKEN. While no user exists it prints the setup token to
    stdout, the only place it appears. So a log collector that captures stdout captures it too, and with several
    workers each process prints its own token."""
    _configured_bootstrap_token()
    token = _expected_setup_token()
    if token is not None:
        print(f"[syntra] first-run setup: open /setup and enter this one-time setup token: {token}", flush=True)


def reset_bootstrap() -> None:
    """Forget the setup token (tests use this between cases)."""
    global _bootstrap_token
    with _bootstrap_lock:
        _bootstrap_token = None


class SetupIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=256)
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


@router.get("/setup", include_in_schema=False)
def setup_page() -> FileResponse:
    if accounts.count_users() > 0:
        raise HTTPException(status_code=404, detail="Not Found")
    return FileResponse(STATIC_DIR / "setup.html")


@router.post("/auth/setup", status_code=201)
def setup(payload: SetupIn, request: Request, response: Response) -> dict:
    _check_origin(request)
    expected = _expected_setup_token()
    if expected is None:
        raise HTTPException(status_code=404, detail="Not Found")
    ts = accounts.now()
    key = "setup:" + accounts.address_key(client_ip(request))
    failures, _ = accounts.failure_state(key, ts)
    if failures >= SETUP_FAILURES_LIMIT:
        raise HTTPException(status_code=429, detail="too many attempts; wait and try again")
    if not hmac.compare_digest(accounts.sha256_hex(payload.token), accounts.sha256_hex(expected)):
        accounts.record_failure(key, ts)
        raise HTTPException(status_code=403, detail="setup token is wrong")
    try:
        with accounts.hash_slot():
            user = accounts.create_first_admin(payload.username, payload.password)
    except AccountError as exc:
        if exc.status == 409:  # someone else finished setup first
            raise HTTPException(status_code=404, detail="Not Found") from exc
        raise
    reset_bootstrap()
    accounts.clear_failures(key)
    csrf = _start_session(request, response, user["id"])
    return {"user": _user_out(user), "csrf": csrf, "must_change_pw": False}


# ---- sign-in -------------------------------------------------------------------------------------------------------

class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


GENERIC_LOGIN_ERROR = "invalid username or password"


@router.get("/login", include_in_schema=False)
def login_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "login.html")


@router.post("/auth/login")
def login(payload: LoginIn, request: Request, response: Response) -> dict:
    """Every failure (unknown, wrong, disabled, locked) gets the same 401. Lockout: 5 failures for one username in 15
    minutes lock it for 15 minutes. 30 failures from one address (IPv6 counted by /64) in 15 minutes give 429.
    Each attempt is counted before its password is checked, inside one write transaction, so concurrent guesses
    cannot pass the budget. An attempt on a locked username is refused without hashing and counts for nothing.
    The whole body runs in a hash slot, so a refused or busy request never leaves a counted attempt behind."""
    _check_origin(request)
    ts = accounts.now()
    name = payload.username.lower()
    user_key = accounts.user_limit_key(name)
    ip_key = accounts.ip_limit_key(client_ip(request))
    with accounts.hash_slot():
        decision = accounts.reserve_login_attempt(user_key, ip_key, ts)
        if decision == "ip":
            raise HTTPException(status_code=429, detail="too many login attempts; wait and try again")
        if decision == "locked":
            raise HTTPException(status_code=401, detail=GENERIC_LOGIN_ERROR)
        row = accounts.user_row(username=name)
        password_ok = accounts.check_login_password(row["pw_hash"] if row is not None else None, payload.password)
        if not (password_ok and row is not None and not row["disabled"]):
            raise HTTPException(status_code=401, detail=GENERIC_LOGIN_ERROR)
        accounts.settle_login_success(user_key, ip_key)
        if accounts.needs_rehash(row["pw_hash"]):
            accounts.upgrade_password_hash(row["id"], payload.password)
    csrf = _start_session(request, response, row["id"])
    user = accounts.get_user(user_id=row["id"])
    return {"user": _user_out(user), "csrf": csrf, "must_change_pw": bool(row["must_change_pw"])}


@router.post("/auth/logout")
def logout(request: Request, response: Response, principal: Principal = Depends(current_principal)) -> dict:
    if principal.via != "session":
        raise HTTPException(status_code=400, detail="tokens are revoked with DELETE /auth/tokens/{id}")
    accounts.revoke_session(_session_cookie_hash(request))
    response.delete_cookie(cookie_name(request), path="/", httponly=True, samesite="strict", secure=cookie_secure(request))
    return {"ok": True}


@router.get("/auth/me")
def me(principal: Principal = Depends(current_principal)) -> dict:
    row = accounts.get_user(user_id=principal.user_id) if principal.via in ("session", "token") else None
    if row is not None:
        user = _user_out(row)
    else:  # dev mode and the test override have no account row
        user = {"id": principal.user_id, "username": principal.username, "display_name": principal.username,
                "global_role": principal.global_role}
    return {"user": user, "csrf": principal.csrf, "auth_mode": auth_mode(),
            "must_change_pw": principal.must_change_pw, "perms": {}}


class PasswordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current: str = Field(min_length=1, max_length=1024)
    new: str = Field(min_length=1, max_length=1024)


@router.post("/auth/password")
def change_password(payload: PasswordIn, request: Request, response: Response,
                    principal: Principal = Depends(current_principal)) -> dict:
    """Verify the current password (failures count toward the user's lockout). Every session and every API token of
    the user ends, and the caller gets a fresh session. API tokens are refused: a token cannot change its owner's
    password. The response says how many tokens were revoked."""
    _refuse_tokens(principal)
    if principal.via == "dev":
        raise HTTPException(status_code=400, detail="no password in dev mode")
    ts = accounts.now()
    key = accounts.user_limit_key(principal.username)
    _, locked_until = accounts.failure_state(key, ts)
    if locked_until > ts:
        raise HTTPException(status_code=403, detail="current password is wrong")
    with accounts.hash_slot():
        try:
            ended = accounts.change_password(principal.user_id, payload.current, payload.new)
        except AccountError as exc:
            if exc.status == 403:
                accounts.record_failure(key, ts, lock_at=accounts.USER_FAILURES_BEFORE_LOCK)
            raise
    accounts.clear_failures(key)
    csrf = _start_session(request, response, principal.user_id)
    return {"ok": True, "csrf": csrf, "tokens_revoked": ended["tokens_revoked"]}


@router.get("/auth/sessions")
def my_sessions(request: Request, principal: Principal = Depends(current_principal)) -> dict:
    current_hash = _session_cookie_hash(request) if principal.via == "session" else None
    current = accounts.session_handle(current_hash) if current_hash else None
    sessions = [dict(s, current=(s["id"] == current)) for s in accounts.list_sessions(principal.user_id)]
    return {"sessions": sessions}


@router.delete("/auth/sessions/{handle}")
def end_my_session(handle: str, principal: Principal = Depends(current_principal)) -> dict:
    _refuse_tokens(principal)
    if accounts.revoke_own_session(principal.user_id, handle) is None:
        raise HTTPException(status_code=404, detail="no such session")
    return {"ok": True}


# ---- API tokens ----------------------------------------------------------------------------------------------------

class TokenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=64)
    expires_in_days: int = Field(default=90, ge=1, le=365)
    role_cap: Literal["viewer", "developer", "approver", "maintainer", "owner"] | None = None
    project_ids: list[str] | None = Field(default=None, min_length=1, max_length=50)


@router.get("/auth/tokens")
def my_tokens(principal: Principal = Depends(current_principal)) -> dict:
    return {"tokens": accounts.list_tokens(principal.user_id)}


@router.post("/auth/tokens", status_code=201)
def create_token(payload: TokenIn, principal: Principal = Depends(current_principal)) -> dict:
    """The only response that ever shows a token secret. Tokens can be made from a signed-in session, not from a token."""
    if principal.via != "session":
        raise HTTPException(status_code=403, detail="create tokens from a signed-in session")
    name = payload.name.strip()
    if not name or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        raise HTTPException(status_code=422, detail="token name must be 1 to 64 printable characters")
    if payload.project_ids is not None:
        for project_id in payload.project_ids:
            if not accounts.valid_project_id(project_id):
                raise HTTPException(status_code=422, detail="project ids in a token must be valid project ids")
            # An admin may scope a token to any well-formed id, even one that does not exist yet. Anyone else
            # may scope only to projects they are a member of, which implies the project exists.
            if principal.global_role != "admin" and accounts.effective_project_role(principal.user_id, project_id) is None:
                raise HTTPException(status_code=403, detail="a token can be scoped only to projects you belong to")
    token = f"syt_{secrets.token_hex(4)}_{secrets.token_urlsafe(32)}"
    row = accounts.insert_token(
        user_id=principal.user_id, name=name, prefix=token[4:12], token_hash=accounts.sha256_hex(token),
        role_cap=payload.role_cap, project_ids=payload.project_ids,
        expires_at=accounts.now() + payload.expires_in_days * 86400)
    return {**row, "token": token}


@router.delete("/auth/tokens/{token_id}")
def revoke_my_token(token_id: int, principal: Principal = Depends(current_principal)) -> dict:
    """A session may revoke any of its user's tokens. A token may revoke only itself."""
    if principal.via == "token" and token_id != principal.token_id:
        raise HTTPException(status_code=403, detail=TOKEN_REFUSED)
    if not accounts.revoke_token(principal.user_id, token_id):
        raise HTTPException(status_code=404, detail="no such token")
    return {"ok": True}


# ---- admin: users, teams, project members (admin only in U1) -------------------------------------------------------

class UserCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)  # the initial password; the user must change it
    display_name: str | None = Field(default=None, max_length=80)
    email: str | None = Field(default=None, max_length=254)
    global_role: Literal["admin", "member"] = "member"


class UserPatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = Field(default=None, max_length=80)
    global_role: Literal["admin", "member"] | None = None
    disabled: bool | None = None


class ResetPasswordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    temporary_password: str = Field(min_length=1, max_length=1024)


class TeamIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(min_length=2, max_length=40)
    name: str = Field(default="", max_length=80)


class TeamMemberIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int


class ProjectGrantIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    principal_type: Literal["user", "team"]
    principal_id: int
    role: Literal["viewer", "developer", "approver", "maintainer", "owner"]


SELF_CHANGE_REFUSED = "you cannot change your own role, status or memberships"


@router.get("/admin/users", dependencies=[Depends(_admin_gate)])
def admin_list_users(principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    return {"users": accounts.list_users()}


@router.post("/admin/users", status_code=201, dependencies=[Depends(_admin_gate)])
def admin_create_user(payload: UserCreateIn, principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    return accounts.create_user(payload.username, payload.password, display_name=payload.display_name,
                                email=payload.email, global_role=payload.global_role, must_change_pw=True)


@router.patch("/admin/users/{user_id}", dependencies=[Depends(_admin_gate)])
def admin_update_user(user_id: int, payload: UserPatchIn, principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    if user_id == principal.user_id and (payload.global_role is not None or payload.disabled is not None):
        raise HTTPException(status_code=403, detail=SELF_CHANGE_REFUSED)
    return accounts.update_user(user_id, display_name=payload.display_name, global_role=payload.global_role,
                                disabled=payload.disabled)


@router.post("/admin/users/{user_id}/reset-password", dependencies=[Depends(_admin_gate)])
def admin_reset_password(user_id: int, payload: ResetPasswordIn, principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    accounts.reset_password(user_id, payload.temporary_password)
    return {"ok": True}


@router.get("/admin/teams", dependencies=[Depends(_admin_gate)])
def admin_list_teams(principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    return {"teams": accounts.list_teams()}


@router.post("/admin/teams", status_code=201, dependencies=[Depends(_admin_gate)])
def admin_create_team(payload: TeamIn, principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    return accounts.create_team(payload.slug, payload.name)


@router.delete("/admin/teams/{team_id}", dependencies=[Depends(_admin_gate)])
def admin_delete_team(team_id: int, principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    accounts.delete_team(team_id)
    return {"ok": True}


@router.get("/admin/teams/{team_id}/members", dependencies=[Depends(_admin_gate)])
def admin_list_team_members(team_id: int, principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    return {"members": accounts.list_team_members(team_id)}


@router.post("/admin/teams/{team_id}/members", status_code=201, dependencies=[Depends(_admin_gate)])
def admin_add_team_member(team_id: int, payload: TeamMemberIn, principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    if payload.user_id == principal.user_id:
        raise HTTPException(status_code=403, detail=SELF_CHANGE_REFUSED)
    accounts.add_team_member(team_id, payload.user_id)
    return {"ok": True}


@router.delete("/admin/teams/{team_id}/members/{user_id}", dependencies=[Depends(_admin_gate)])
def admin_remove_team_member(team_id: int, user_id: int, principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    if user_id == principal.user_id:
        raise HTTPException(status_code=403, detail=SELF_CHANGE_REFUSED)
    if not accounts.remove_team_member(team_id, user_id):
        raise HTTPException(status_code=404, detail="not a member")
    return {"ok": True}


def _grant_target_is_self(principal: Principal, principal_type: str, principal_id: int) -> bool:
    if principal_type == "user":
        return principal_id == principal.user_id
    return any(m["id"] == principal.user_id for m in accounts.list_team_members(principal_id))


@router.get("/admin/projects/{project_id}/members", dependencies=[Depends(_admin_gate)])
def admin_list_project_members(project_id: str, principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    return {"members": accounts.list_project_members(project_id)}


@router.put("/admin/projects/{project_id}/members", dependencies=[Depends(_admin_gate)])
def admin_grant_project_role(project_id: str, payload: ProjectGrantIn,
                             principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    if _grant_target_is_self(principal, payload.principal_type, payload.principal_id):
        raise HTTPException(status_code=403, detail=SELF_CHANGE_REFUSED)
    # The rank checks (new role and the grant being replaced) run inside the write transaction in accounts.
    return accounts.grant_project_role(project_id, payload.principal_type, payload.principal_id, payload.role,
                                       granted_by=principal.user_id, granter_global_role=principal.global_role)


@router.delete("/admin/projects/{project_id}/members/{principal_type}/{principal_id}", dependencies=[Depends(_admin_gate)])
def admin_revoke_project_role(project_id: str, principal_type: str, principal_id: int,
                              principal: Principal = Depends(current_principal)) -> dict:
    _require_admin(principal)
    if principal_type not in accounts.PRINCIPAL_TYPES:
        raise HTTPException(status_code=422, detail="principal type must be user or team")
    if _grant_target_is_self(principal, principal_type, principal_id):
        raise HTTPException(status_code=403, detail=SELF_CHANGE_REFUSED)
    if not accounts.revoke_project_role(project_id, principal_type, principal_id,
                                        granted_by=principal.user_id, granter_global_role=principal.global_role):
        raise HTTPException(status_code=404, detail="no such grant")
    return {"ok": True}


# ---- middleware and handlers (installed by api.py) -----------------------------------------------------------------

def _auth_off_allowed(scope) -> bool:
    """Auth-off trusts every request as the admin, so it answers only a direct loopback connection: the peer, the
    server socket and the Host are all loopback, FACTORY_TRUST_PROXY is off, and no forwarding header is present."""
    client = scope.get("client") or ("", 0)
    server = scope.get("server") or ("", 0)
    if client[0] not in LOOPBACK_HOSTS or server[0] not in LOOPBACK_HOSTS:
        return False
    if _host_name(_header(scope, b"host")) not in LOOPBACK_HOSTS:
        return False
    if trust_proxy():
        return False
    return not any(name in FORWARDED_HEADERS for name, _ in scope.get("headers", []))


class AuthOffGuard:
    """FACTORY_AUTH=off skips every check, so it is refused unless the request is a direct loopback connection."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and auth_mode() == "off" and not _auth_off_allowed(scope):
            response = PlainTextResponse("auth off is loopback only", status_code=503)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class RequestContext:
    """Adds X-Request-ID to every response. Cache-Control: no-store on every /auth/* and /admin/* response. The
    sign-in and setup pages also get the framing and sniffing headers of PAGE_HEADERS."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = uuid.uuid4().hex
        path = scope["path"]
        no_store = path.startswith(("/auth/", "/admin/"))
        page = path in PAGE_PATHS

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
                if no_store:
                    headers["Cache-Control"] = "no-store"
                if page:
                    for name, value in PAGE_HEADERS.items():
                        headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


class HostGuard:
    """FACTORY_ALLOWED_HOSTS: a request whose Host is not listed gets Starlette's TrustedHostMiddleware 400. The list
    is read on each request, so the environment decides and tests can change it."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        guard = TrustedHostMiddleware(self.app, allowed_hosts=allowed_hosts())
        await guard(scope, receive, send)


class SiteGate:
    """Temporary site-wide HTTP Basic login. Active when FACTORY_SITE_GATE or FACTORY_SITE_LOGIN_SHA256 is set.
    The second is the sha256 hex of 'user:password'. No path is exempt. Active without a valid hash answers 503."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        want = os.environ.get("FACTORY_SITE_LOGIN_SHA256", "").strip().lower()
        active = bool(want or os.environ.get("FACTORY_SITE_GATE", "").strip())
        if scope["type"] == "lifespan" or not active:
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        if not re.fullmatch(r"[0-9a-f]{64}", want):
            response = PlainTextResponse("site login is not configured", status_code=503,
                                         headers={"Cache-Control": "no-store"})
        elif self._login_ok(_header(scope, b"authorization"), want):
            await self.app(scope, receive, send)
            return
        else:
            response = PlainTextResponse("login required", status_code=401, headers={
                "WWW-Authenticate": 'Basic realm="syntra", charset="UTF-8"', "Cache-Control": "no-store"})
        await response(scope, receive, send)

    @staticmethod
    def _login_ok(header: str, want: str) -> bool:
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            raw = base64.b64decode(value.strip(), validate=True)
        except ValueError:  # binascii.Error is a ValueError; so is a non-ASCII value
            return False
        return hmac.compare_digest(hashlib.sha256(raw).hexdigest(), want)


def _header(scope, name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key == name:
            return value.decode("latin-1")
    return ""


def _host_name(host_header: str) -> str:
    value = host_header.strip().lower()
    if value.startswith("["):
        return value[1:].split("]")[0]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


async def _account_error(request: Request, exc: AccountError) -> JSONResponse:
    return JSONResponse({"detail": exc.message}, status_code=exc.status)


async def _validation_error(request: Request, exc: RequestValidationError):
    """Every route answers a 422 with the field locations and messages only. FastAPI's default repeats each offending
    value as `input` (and `ctx`), so a token or a password sent by mistake would come back in the response."""
    detail = [{"type": e["type"], "loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse({"detail": detail}, status_code=422)


def install(app: FastAPI) -> None:
    """Add the middleware and error handlers. api.py calls this once, before it includes the router."""
    # The last one added is the outermost. RequestContext stays outermost so every response, the host guard's
    # 400 included, carries X-Request-ID.
    app.add_middleware(AuthOffGuard)
    app.add_middleware(HostGuard)
    app.add_middleware(SiteGate)
    app.add_middleware(RequestContext)
    app.add_exception_handler(AccountError, _account_error)
    app.add_exception_handler(RequestValidationError, _validation_error)


# ---- the U2 rule for capped API tokens ------------------------------------------------------------------------------
#
# Phase U2 attaches permission checks to the project, task and pipeline routes. Until then this is the rule those
# checks must follow for a token, so that it is written down once:
#
# 1. Account and admin routes (/admin/*, POST /auth/password, DELETE /auth/sessions/{id}, creating tokens) refuse
#    every token, capped or not (TOKEN_REFUSED). Revoking one's own token stays allowed.
# 2. A capped token (role_cap or project_ids set) never has global admin power. An admin's token gets no implied
#    owner role. Its effective role on a project is min(role_cap, the user's own project grant) when the project is
#    in project_ids and the user has a grant there (direct or team), and nothing otherwise.
# 3. An uncapped token acts with the user's full role, which is still never more than the user has.
# 4. A principal with user_id 0 (the dev and test principals) has no account row. A U2 check must read the
#    principal's global_role before any membership lookup, because a lookup for user_id 0 finds nothing.

CAPPED_TOKEN_RULE = (
    "A capped API token (role_cap or project_ids set) never has global admin power. Its effective role on a project "
    "is min(role_cap, the user's own project grant) inside project_ids, and nothing outside it. Account and admin "
    "routes refuse every token."
)


def is_capped(principal: Principal) -> bool:
    return principal.via == "token" and (principal.role_cap is not None or principal.project_ids is not None)


def capped_project_role(principal: Principal, project_id: str) -> str | None:
    """The effective role a capped token gets on one project (the U2 rule, number 2). Uses the user's own grants
    only, never the admin shortcut, so a capped token of an admin gets nothing it was not granted."""
    if not is_capped(principal):
        raise ValueError("not a capped token")
    if principal.project_ids is not None and project_id not in principal.project_ids:
        return None
    membership = accounts.membership_role(principal.user_id, project_id)
    if membership is None:
        return None
    if principal.role_cap is None:
        return membership
    return min(membership, principal.role_cap, key=accounts.ROLE_RANK.__getitem__)


__all__ = ["Principal", "current_principal", "public", "router", "install", "capped_project_role", "is_capped"]
