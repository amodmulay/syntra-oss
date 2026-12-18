"""Accounts, teams, project grants, sessions and API tokens (phase U1). This is the storage core; HTTP is in factory/auth.py.

Stdlib only: scrypt for passwords, sha256 for stored session and token secrets, SQLite for storage.
The database is data/auth/accounts.sqlite3 (FACTORY_DATA_DIR moves it). It is separate from the per-project
files, so no project file ever holds a credential.

Every time is whole epoch seconds from now(). Tests monkeypatch that one function to control expiry and lockout.
Writes run inside BEGIN IMMEDIATE, so a check and the write it guards cannot interleave with another writer.
"""

from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

from factory import store

# ---- clock -------------------------------------------------------------------------------------------------------

def now() -> int:
    return int(time.time())


# ---- errors and vocabulary ------------------------------------------------------------------------------------------

class AccountError(Exception):
    """A refused account operation. `status` is the HTTP status the API should answer with; `message` is safe to show."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


ROLE_ORDER = ("viewer", "developer", "approver", "maintainer", "owner")
ROLE_RANK = {role: rank for rank, role in enumerate(ROLE_ORDER)}
GLOBAL_ROLES = ("admin", "member")
PRINCIPAL_TYPES = ("user", "team")

_USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}")
_TEAM_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,39}")
_PROJECT_ID = re.compile(r"[a-z][a-z0-9-]{1,39}")

SESSION_WINDOW_CHECK_SECONDS = 60  # last_seen_at and last_used_at are written at most this often
LOGIN_WINDOW_SECONDS = 15 * 60
LOCK_SECONDS = 15 * 60
USER_FAILURES_BEFORE_LOCK = 5
IP_FAILURES_LIMIT = 30
HASH_SLOTS = 4  # password hashes run at most this many at once (see hash_slot)
HASH_SLOT_WAIT_SECONDS = 2.0  # a login that cannot get a slot in this long is answered 503
_hash_slots = threading.BoundedSemaphore(HASH_SLOTS)


# ---- schema --------------------------------------------------------------------------------------------------------

_V1 = (
    """create table if not exists users (
        id integer primary key autoincrement,
        username text not null unique,
        display_name text not null,
        email text,
        pw_hash text not null,
        global_role text not null,
        disabled integer not null default 0,
        must_change_pw integer not null default 0,
        created_at integer not null,
        updated_at integer not null,
        pw_changed_at integer
    )""",
    """create table if not exists teams (
        id integer primary key autoincrement,
        slug text not null unique,
        name text not null,
        created_at integer not null
    )""",
    """create table if not exists team_members (
        team_id integer not null,
        user_id integer not null,
        primary key (team_id, user_id)
    )""",
    """create table if not exists project_members (
        project_id text not null,
        principal_type text not null,
        principal_id integer not null,
        role text not null,
        granted_by integer,
        granted_at integer not null,
        primary key (project_id, principal_type, principal_id)
    )""",
    """create table if not exists sessions (
        id_hash text primary key,
        user_id integer not null,
        csrf_hash text not null,
        created_at integer not null,
        last_seen_at integer not null,
        expires_at integer not null,
        ip text not null,
        user_agent text not null,
        revoked_at integer
    )""",
    """create table if not exists api_tokens (
        id integer primary key autoincrement,
        user_id integer not null,
        name text not null,
        prefix text not null,
        token_hash text not null unique,
        role_cap text,
        project_ids text,
        created_at integer not null,
        expires_at integer not null,
        last_used_at integer,
        revoked_at integer
    )""",
    """create table if not exists login_attempts (
        key text primary key,
        window_start integer not null,
        failures integer not null,
        locked_until integer not null default 0
    )""",
)

# Each later schema change is additive and appended here under the next version number.
MIGRATIONS: dict[int, tuple[str, ...]] = {1: _V1}


def _db_path() -> Path:
    return store.data_dir() / "auth" / "accounts.sqlite3"


_init_lock = threading.Lock()  # first connections in one process set up the file one at a time (see _connect)


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # The journal-mode switch and the first schema statements can report "database is locked" at once, without
    # waiting for the busy timeout, when several threads open a brand-new file together. Serialise that setup.
    with _init_lock:
        con = sqlite3.connect(path, timeout=5, isolation_level=None)  # transactions are explicit, see _tx
        con.row_factory = sqlite3.Row
        con.execute("pragma busy_timeout = 5000")
        con.execute("pragma journal_mode = wal")
        _migrate(con)
    return con


def _migrate(con: sqlite3.Connection) -> None:
    con.execute("create table if not exists schema_version (version integer not null)")
    if con.execute("select coalesce(max(version), 0) from schema_version").fetchone()[0] >= max(MIGRATIONS):
        return  # the common case: no write lock taken
    with _tx(con):  # re-read inside the lock, so two starting processes apply each version once
        current = con.execute("select coalesce(max(version), 0) from schema_version").fetchone()[0]
        for version in sorted(MIGRATIONS):
            if version > current:
                for statement in MIGRATIONS[version]:
                    con.execute(statement)
                con.execute("insert into schema_version (version) values (?)", (version,))


@contextmanager
def _db():
    con = _connect()
    try:
        yield con
    finally:
        con.close()


@contextmanager
def _tx(con: sqlite3.Connection):
    """One write transaction. BEGIN IMMEDIATE takes the write lock up front, so the checks inside it are final."""
    con.execute("begin immediate")
    try:
        yield con
    except BaseException:
        con.execute("rollback")
        raise
    else:
        con.execute("commit")


def _no_database() -> bool:
    """Read-only callers ask before the file exists, so they never create the auth folder by accident."""
    return not _db_path().exists()


# ---- passwords -----------------------------------------------------------------------------------------------------

DEFAULT_SCRYPT = (15, 8, 1)  # log2(N), r, p. The production cost; a test asserts it.
SCRYPT_PARAMS = DEFAULT_SCRYPT  # read at call time, so a test may lower it
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD = 12
MAX_PASSWORD = 256

COMMON_PASSWORDS = frozenset({
    "password", "password1", "password12", "password123", "password1234", "password12345", "passw0rd",
    "passw0rd1234", "p@ssw0rd1234", "letmein", "letmein12345", "welcome", "welcome12345", "changeme",
    "changeme1234", "qwerty", "qwertyuiop", "qwertyuiop12", "123456789012", "111111111111", "000000000000",
    "abcdefghijkl", "iloveyou1234", "monkey123456", "dragon123456", "football1234", "baseball1234",
    "sunshine1234", "admin1234567", "administrator", "syntra123456", "correct horse battery staple",
})


def check_password_policy(password: object, username: str = "") -> None:
    """Length 12 to 256 characters, no composition rules. Refuses the username itself and a short common-password list."""
    if not isinstance(password, str) or not (MIN_PASSWORD <= len(password) <= MAX_PASSWORD):
        raise AccountError(422, f"password must be {MIN_PASSWORD} to {MAX_PASSWORD} characters")
    lowered = password.lower()
    if username and lowered == username.lower():
        raise AccountError(422, "password must not be the username")
    if lowered in COMMON_PASSWORDS:
        raise AccountError(422, "password is too common; choose another")


def _derive(password: str, salt: bytes, log_n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** log_n, r=r, p=p,
                          dklen=SCRYPT_DKLEN, maxmem=SCRYPT_MAXMEM)


def hash_password(password: str, params: tuple[int, int, int] | None = None) -> str:
    """Return `scrypt$<log2N>$<r>$<p>$<salt_b64>$<hash_b64>`. Params default to SCRYPT_PARAMS."""
    log_n, r, p = params or SCRYPT_PARAMS
    salt = secrets.token_bytes(16)
    digest = _derive(password, salt, log_n, r, p)
    return "scrypt${}${}${}${}${}".format(
        log_n, r, p, base64.b64encode(salt).decode("ascii"), base64.b64encode(digest).decode("ascii"))


def _parse_hash(stored: str) -> tuple[int, int, int, bytes, bytes] | None:
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        log_n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4], validate=True)
        digest = base64.b64decode(parts[5], validate=True)
    except (ValueError, binascii.Error):
        return None
    return log_n, r, p, salt, digest


def verify_password(stored: str, password: str) -> bool:
    parsed = _parse_hash(stored)
    if parsed is None:
        return False
    log_n, r, p, salt, digest = parsed
    return hmac.compare_digest(_derive(password, salt, log_n, r, p), digest)


def needs_rehash(stored: str) -> bool:
    """True when the stored hash was made with older or other parameters than SCRYPT_PARAMS."""
    parsed = _parse_hash(stored)
    return parsed is None or parsed[:3] != tuple(SCRYPT_PARAMS)


@functools.lru_cache(maxsize=8)
def _dummy_hash_for(params: tuple[int, int, int]) -> str:
    return hash_password(secrets.token_urlsafe(24), params)


def check_login_password(stored: str | None, password: str) -> bool:
    """Always spends one scrypt, so an unknown user takes as long as a wrong password. Never True for unknown users."""
    if stored is None:
        verify_password(_dummy_hash_for(tuple(SCRYPT_PARAMS)), password)
        return False
    return verify_password(stored, password)


@contextmanager
def hash_slot():
    """At most HASH_SLOTS password hashes run at once. A caller that cannot get a slot within HASH_SLOT_WAIT_SECONDS
    gets 503. Auth routes hold a slot for their whole password-checking body, the login attempt reservation included,
    so a refused request never leaves a counted attempt behind. Not re-entrant: do not nest it."""
    if not _hash_slots.acquire(timeout=HASH_SLOT_WAIT_SECONDS):
        raise AccountError(503, "server busy, try again")
    try:
        yield
    finally:
        _hash_slots.release()


# ---- helpers -------------------------------------------------------------------------------------------------------

def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def address_key(address: str) -> str:
    """The rate-limit name of a client address. IPv6 is grouped by /64, so one host cannot escape its budget by
    rotating addresses inside its own /64. An IPv4-mapped IPv6 address counts as its IPv4 address. Anything that is
    not an IP address (a test client's name, say) is kept as it is. Only the limit key uses this; sessions keep
    the full address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def ip_limit_key(address: str) -> str:
    return "ip:" + address_key(address)


def user_limit_key(username: str) -> str:
    return "user:" + username.lower()


def normalize_username(value: object) -> str:
    name = value.lower() if isinstance(value, str) else ""
    if not _USERNAME.fullmatch(name):
        raise AccountError(422, "username must be 3 to 32 characters: a-z, 0-9, dot, dash or underscore, "
                                "starting with a letter or digit")
    return name


def _clean_display(value: object, fallback: str) -> str:
    text = (value if isinstance(value, str) else "").strip() or fallback
    if len(text) > 80 or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise AccountError(422, "display name must be 1 to 80 printable characters")
    return text


def _clean_email(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 254 or "@" not in value or any(ch.isspace() for ch in value):
        raise AccountError(422, "email must be a plain address")
    return value


def _check_global_role(role: object) -> str:
    if role not in GLOBAL_ROLES:
        raise AccountError(422, "global role must be admin or member")
    return role  # type: ignore[return-value]


def _check_project_role(role: object) -> str:
    if role not in ROLE_RANK:
        raise AccountError(422, "role must be one of " + ", ".join(ROLE_ORDER))
    return role  # type: ignore[return-value]


def valid_project_id(value: object) -> bool:
    return isinstance(value, str) and _PROJECT_ID.fullmatch(value) is not None


def _check_project_id(project_id: object) -> str:
    if not isinstance(project_id, str) or not _PROJECT_ID.fullmatch(project_id):
        raise AccountError(422, "project id is not valid")
    return project_id


def _user_public(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "username": row["username"], "display_name": row["display_name"],
        "email": row["email"], "global_role": row["global_role"], "disabled": bool(row["disabled"]),
        "must_change_pw": bool(row["must_change_pw"]), "created_at": row["created_at"],
        "updated_at": row["updated_at"], "pw_changed_at": row["pw_changed_at"],
    }


def _user_row(con: sqlite3.Connection, *, user_id: int | None = None, username: str | None = None) -> sqlite3.Row | None:
    if user_id is not None:
        return con.execute("select * from users where id = ?", (user_id,)).fetchone()
    if username is None:
        return None
    return con.execute("select * from users where username = ?", (username.lower(),)).fetchone()


def _enabled_admins(con: sqlite3.Connection, exclude_id: int | None = None) -> int:
    return con.execute(
        "select count(*) from users where global_role = 'admin' and disabled = 0 and id is not ?",
        (exclude_id,)).fetchone()[0]


# ---- users ---------------------------------------------------------------------------------------------------------

def count_users() -> int:
    if _no_database():
        return 0
    with _db() as con:
        return con.execute("select count(*) from users").fetchone()[0]


def count_enabled_admins() -> int:
    if _no_database():
        return 0
    with _db() as con:
        return _enabled_admins(con)


def _insert_user(con: sqlite3.Connection, *, username: str, display_name: str, email: str | None,
                 pw_hash: str, global_role: str, must_change: bool) -> dict:
    ts = now()
    try:
        cur = con.execute(
            "insert into users (username, display_name, email, pw_hash, global_role, disabled, must_change_pw, "
            "created_at, updated_at, pw_changed_at) values (?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
            (username, display_name, email, pw_hash, global_role, int(must_change), ts, ts, ts))
    except sqlite3.IntegrityError as exc:
        raise AccountError(409, "that username is taken") from exc
    return _user_public(_user_row(con, user_id=cur.lastrowid))


def create_user(username: str, password: str, *, display_name: str | None = None, email: str | None = None,
                global_role: str = "member", must_change_pw: bool = False) -> dict:
    name = normalize_username(username)
    _check_global_role(global_role)
    check_password_policy(password, name)
    display = _clean_display(display_name, name)
    mail = _clean_email(email)
    pw_hash = hash_password(password)  # slow; done before the write lock is taken
    with _db() as con, _tx(con):
        return _insert_user(con, username=name, display_name=display, email=mail, pw_hash=pw_hash,
                            global_role=global_role, must_change=must_change_pw)


def create_first_admin(username: str, password: str, *, display_name: str | None = None) -> dict:
    """Make the first admin only while no user exists. The count and the insert share one write transaction."""
    name = normalize_username(username)
    check_password_policy(password, name)
    display = _clean_display(display_name, name)
    pw_hash = hash_password(password)
    with _db() as con, _tx(con):
        if con.execute("select count(*) from users").fetchone()[0]:
            raise AccountError(409, "setup is already complete")
        return _insert_user(con, username=name, display_name=display, email=None, pw_hash=pw_hash,
                            global_role="admin", must_change=False)


def get_user(user_id: int | None = None, username: str | None = None) -> dict | None:
    with _db() as con:
        row = _user_row(con, user_id=user_id, username=username)
    return _user_public(row) if row else None


def user_row(user_id: int | None = None, username: str | None = None) -> sqlite3.Row | None:
    """The raw row, including pw_hash. Only the login and password code may use it."""
    with _db() as con:
        return _user_row(con, user_id=user_id, username=username)


def list_users() -> list[dict]:
    with _db() as con:
        return [_user_public(r) for r in con.execute("select * from users order by id")]


def update_user(user_id: int, *, display_name: str | None = None, global_role: str | None = None,
                disabled: bool | None = None) -> dict:
    """Change display name, global role or disabled state. Refuses any change that leaves zero enabled admins."""
    with _db() as con, _tx(con):
        row = _user_row(con, user_id=user_id)
        if row is None:
            raise AccountError(404, "no such user")
        fields: dict[str, object] = {}
        if display_name is not None:
            fields["display_name"] = _clean_display(display_name, row["username"])
        if global_role is not None:
            fields["global_role"] = _check_global_role(global_role)
        if disabled is not None:
            fields["disabled"] = int(bool(disabled))
        if not fields:
            return _user_public(row)
        was_admin = row["global_role"] == "admin" and not row["disabled"]
        ts = now()
        assignments = ", ".join(f"{column} = ?" for column in fields)
        con.execute(f"update users set {assignments}, updated_at = ? where id = ?", (*fields.values(), ts, user_id))
        if fields.get("disabled"):  # a disabled user's sessions and API tokens end now; re-enabling does not restore them
            con.execute("update sessions set revoked_at = ? where user_id = ? and revoked_at is null", (ts, user_id))
            revoke_user_tokens(con, user_id, ts)
        updated = _user_row(con, user_id=user_id)
        now_admin = updated["global_role"] == "admin" and not updated["disabled"]
        if was_admin and not now_admin and _enabled_admins(con) == 0:
            raise AccountError(409, "at least one enabled admin must remain")
        return _user_public(updated)


def set_role(user_id: int, global_role: str) -> dict:
    return update_user(user_id, global_role=global_role)


def set_disabled(user_id: int, disabled: bool) -> dict:
    return update_user(user_id, disabled=disabled)


def set_password(user_id: int, password: str, *, must_change_pw: bool = False, end_sessions: bool = False,
                 end_tokens: bool = False) -> dict:
    """Apply the policy, hash, and write, in one transaction. Optionally ends the user's sessions and tokens too."""
    with _db() as con:
        row = _user_row(con, user_id=user_id)
    if row is None:
        raise AccountError(404, "no such user")
    check_password_policy(password, row["username"])
    pw_hash = hash_password(password)  # slow; done before the write lock is taken
    ts = now()
    with _db() as con, _tx(con):
        _write_password(con, user_id, pw_hash, must_change=must_change_pw, ts=ts)
        sessions = revoke_user_sessions(con, user_id, ts) if end_sessions else 0
        tokens = revoke_user_tokens(con, user_id, ts) if end_tokens else 0
    return {"sessions_revoked": sessions, "tokens_revoked": tokens}


def change_password(user_id: int, current: str, new: str) -> dict:
    """Self-service change: the current password must match. Every session and every API token of the user ends
    (the caller signs in again). Returns the counts: {"sessions_revoked", "tokens_revoked"}."""
    with _db() as con:
        row = _user_row(con, user_id=user_id)
        if row is None:
            raise AccountError(404, "no such user")
        if not check_login_password(row["pw_hash"], current):
            raise AccountError(403, "current password is wrong")
    return set_password(user_id, new, end_sessions=True, end_tokens=True)


def reset_password(user_id: int, temporary_password: str) -> None:
    """Admin reset (also the CLI's): the user must change it at the next sign-in, every session and token of theirs
    ends, and their sign-in lockout is cleared."""
    set_password(user_id, temporary_password, must_change_pw=True, end_sessions=True, end_tokens=True)
    with _db() as con:
        username = _user_row(con, user_id=user_id)["username"]
    clear_failures(user_limit_key(username))


def upgrade_password_hash(user_id: int, password: str) -> None:
    """Re-hash at the current cost after a successful login. The password is neither changed nor stored."""
    new_hash = hash_password(password)
    with _db() as con, _tx(con):
        con.execute("update users set pw_hash = ? where id = ?", (new_hash, user_id))


def _write_password(con: sqlite3.Connection, user_id: int, pw_hash: str, *, must_change: bool, ts: int) -> None:
    con.execute("update users set pw_hash = ?, must_change_pw = ?, pw_changed_at = ?, updated_at = ? where id = ?",
                (pw_hash, int(must_change), ts, ts, user_id))


# ---- teams ---------------------------------------------------------------------------------------------------------

def create_team(slug: str, name: str) -> dict:
    if not isinstance(slug, str) or not _TEAM_SLUG.fullmatch(slug):
        raise AccountError(422, "team slug must be 2 to 40 characters: a-z, 0-9 or dash")
    label = _clean_display(name, slug)
    ts = now()
    with _db() as con, _tx(con):
        try:
            cur = con.execute("insert into teams (slug, name, created_at) values (?, ?, ?)", (slug, label, ts))
        except sqlite3.IntegrityError as exc:
            raise AccountError(409, "that team slug is taken") from exc
        return dict(con.execute("select * from teams where id = ?", (cur.lastrowid,)).fetchone())


def list_teams() -> list[dict]:
    with _db() as con:
        return [dict(r) for r in con.execute("select * from teams order by id")]


def delete_team(team_id: int) -> None:
    with _db() as con, _tx(con):
        if con.execute("select 1 from teams where id = ?", (team_id,)).fetchone() is None:
            raise AccountError(404, "no such team")
        con.execute("delete from team_members where team_id = ?", (team_id,))
        con.execute("delete from project_members where principal_type = 'team' and principal_id = ?", (team_id,))
        con.execute("delete from teams where id = ?", (team_id,))


def add_team_member(team_id: int, user_id: int) -> None:
    with _db() as con, _tx(con):
        if con.execute("select 1 from teams where id = ?", (team_id,)).fetchone() is None:
            raise AccountError(404, "no such team")
        if _user_row(con, user_id=user_id) is None:
            raise AccountError(404, "no such user")
        con.execute("insert or ignore into team_members (team_id, user_id) values (?, ?)", (team_id, user_id))


def remove_team_member(team_id: int, user_id: int) -> bool:
    with _db() as con, _tx(con):
        return con.execute("delete from team_members where team_id = ? and user_id = ?",
                           (team_id, user_id)).rowcount == 1


def list_team_members(team_id: int) -> list[dict]:
    with _db() as con:
        return [_user_public(r) for r in con.execute(
            "select u.* from users u join team_members tm on tm.user_id = u.id where tm.team_id = ? order by u.id",
            (team_id,))]


# ---- project grants ------------------------------------------------------------------------------------------------

def can_grant_project_role(granter_global_role: str, granter_project_role: str | None, requested: str) -> bool:
    """A grant may never exceed the granter's own effective role. A global admin is owner everywhere."""
    _check_project_role(requested)
    if granter_global_role == "admin":
        return True
    return granter_project_role is not None and ROLE_RANK[granter_project_role] >= ROLE_RANK[requested]


def _membership_role(con: sqlite3.Connection, user_id: int, project_id: str) -> str | None:
    """The highest of the user's direct grant and every team grant. No admin shortcut (see effective_project_role)."""
    roles = [r[0] for r in con.execute(
        "select role from project_members where project_id = ? and principal_type = 'user' and principal_id = ? "
        "union all select pm.role from project_members pm join team_members tm on tm.team_id = pm.principal_id "
        "where pm.project_id = ? and pm.principal_type = 'team' and tm.user_id = ?",
        (project_id, user_id, project_id, user_id))]
    return max(roles, key=ROLE_RANK.__getitem__) if roles else None


def membership_role(user_id: int, project_id: str) -> str | None:
    """The user's own project role from grants only. A global admin gets no implied owner here, which is what a
    capped API token needs (see factory/auth.py, the U2 rule)."""
    _check_project_id(project_id)
    with _db() as con:
        return _membership_role(con, user_id, project_id)


def _granter_role(con: sqlite3.Connection, granter_id: int, granter_global_role: str, project_id: str) -> str | None:
    """The granter's effective project role, read inside the caller's transaction. A real account is judged by its
    stored global role and disabled flag, never by what the caller claims. Only user_id 0 (the dev and test principals,
    which have no account row) uses the role it was given."""
    if granter_id == 0:
        return "owner" if granter_global_role == "admin" else None
    row = _user_row(con, user_id=granter_id)
    if row is None or row["disabled"]:
        return None
    if row["global_role"] == "admin":
        return "owner"
    return _membership_role(con, granter_id, project_id)


def grant_project_role(project_id: str, principal_type: str, principal_id: int, role: str, *,
                       granted_by: int, granter_global_role: str) -> dict:
    """Grant or change a role. The granter's rank is checked in the same transaction as the write: the new role must
    not exceed the granter's own, and the grant being replaced must not rank above the granter's either."""
    _check_project_id(project_id)
    _check_project_role(role)
    if principal_type not in PRINCIPAL_TYPES:
        raise AccountError(422, "principal type must be user or team")
    table = "users" if principal_type == "user" else "teams"
    ts = now()
    with _db() as con, _tx(con):
        granter_role = _granter_role(con, granted_by, granter_global_role, project_id)
        if not can_grant_project_role("member", granter_role, role):
            raise AccountError(403, "a grant cannot exceed your own role")
        if con.execute(f"select 1 from {table} where id = ?", (principal_id,)).fetchone() is None:
            raise AccountError(404, f"no such {principal_type}")
        existing = con.execute("select role from project_members where project_id = ? and principal_type = ? "
                               "and principal_id = ?", (project_id, principal_type, principal_id)).fetchone()
        if existing is not None and not can_grant_project_role("member", granter_role, existing["role"]):
            raise AccountError(403, "that grant is above your own role; only a higher role can change it")
        con.execute(
            "insert into project_members (project_id, principal_type, principal_id, role, granted_by, granted_at) "
            "values (?, ?, ?, ?, ?, ?) on conflict (project_id, principal_type, principal_id) do update set "
            "role = excluded.role, granted_by = excluded.granted_by, granted_at = excluded.granted_at",
            (project_id, principal_type, principal_id, role, granted_by, ts))
        row = con.execute("select * from project_members where project_id = ? and principal_type = ? "
                          "and principal_id = ?", (project_id, principal_type, principal_id)).fetchone()
    return dict(row)


def revoke_project_role(project_id: str, principal_type: str, principal_id: int, *,
                        granted_by: int, granter_global_role: str) -> bool:
    """Remove a grant. The same rank rule as grant_project_role, checked in the same transaction as the delete.
    Returns False when there is no such grant."""
    _check_project_id(project_id)
    with _db() as con, _tx(con):
        existing = con.execute("select role from project_members where project_id = ? and principal_type = ? "
                               "and principal_id = ?", (project_id, principal_type, principal_id)).fetchone()
        if existing is None:
            return False
        granter_role = _granter_role(con, granted_by, granter_global_role, project_id)
        if not can_grant_project_role("member", granter_role, existing["role"]):
            raise AccountError(403, "that grant is above your own role; only a higher role can remove it")
        return con.execute(
            "delete from project_members where project_id = ? and principal_type = ? and principal_id = ?",
            (project_id, principal_type, principal_id)).rowcount == 1


def list_project_members(project_id: str) -> list[dict]:
    _check_project_id(project_id)
    with _db() as con:
        return [dict(r) for r in con.execute(
            "select * from project_members where project_id = ? order by principal_type, principal_id",
            (project_id,))]


def project_grant(project_id: str, principal_type: str, principal_id: int) -> str | None:
    with _db() as con:
        row = con.execute("select role from project_members where project_id = ? and principal_type = ? "
                          "and principal_id = ?", (project_id, principal_type, principal_id)).fetchone()
    return row[0] if row else None


def effective_project_role(user_id: int, project_id: str) -> str | None:
    """A global admin is owner everywhere. A disabled user has none. Otherwise the highest of direct and team grants."""
    _check_project_id(project_id)
    with _db() as con:
        row = _user_row(con, user_id=user_id)
        if row is None or row["disabled"]:
            return None
        if row["global_role"] == "admin":
            return "owner"
        return _membership_role(con, user_id, project_id)


# ---- sessions ------------------------------------------------------------------------------------------------------

def insert_session(*, id_hash: str, user_id: int, csrf_hash: str, expires_at: int, ip: str, user_agent: str) -> None:
    ts = now()
    with _db() as con, _tx(con):
        con.execute(
            "insert into sessions (id_hash, user_id, csrf_hash, created_at, last_seen_at, expires_at, ip, user_agent) "
            "values (?, ?, ?, ?, ?, ?, ?, ?)",
            (id_hash, user_id, csrf_hash, ts, ts, expires_at, ip, user_agent[:200]))


def session_row(id_hash: str) -> sqlite3.Row | None:
    with _db() as con:
        return con.execute("select * from sessions where id_hash = ?", (id_hash,)).fetchone()


def touch_session(id_hash: str, ts: int) -> None:
    """Record activity, but write at most once per SESSION_WINDOW_CHECK_SECONDS."""
    with _db() as con, _tx(con):
        con.execute("update sessions set last_seen_at = ? where id_hash = ? and last_seen_at <= ?",
                    (ts, id_hash, ts - SESSION_WINDOW_CHECK_SECONDS))


def revoke_session(id_hash: str, ts: int | None = None) -> None:
    with _db() as con, _tx(con):
        con.execute("update sessions set revoked_at = ? where id_hash = ? and revoked_at is null",
                    (ts if ts is not None else now(), id_hash))


def revoke_user_sessions(con: sqlite3.Connection, user_id: int, ts: int, keep_hash: str | None = None) -> int:
    """Used inside a transaction the caller already holds."""
    return con.execute(
        "update sessions set revoked_at = ? where user_id = ? and revoked_at is null and id_hash is not ?",
        (ts, user_id, keep_hash)).rowcount


def revoke_all_sessions(user_id: int) -> int:
    with _db() as con, _tx(con):
        return revoke_user_sessions(con, user_id, now())


def session_handle(id_hash: str) -> str:
    """The public name of a session in listings. It is derived from the stored hash, so it never shows the
    cookie's hash, and it cannot be used as a cookie."""
    return sha256_hex("handle:" + id_hash)[:32]


def list_sessions(user_id: int) -> list[dict]:
    """Active sessions only: not revoked, not yet past the absolute expiry. Each carries an opaque handle."""
    with _db() as con:
        rows = con.execute(
            "select * from sessions where user_id = ? and revoked_at is null and expires_at > ? "
            "order by created_at, id_hash", (user_id, now())).fetchall()
    return [{"id": session_handle(r["id_hash"]), "created_at": r["created_at"], "last_seen_at": r["last_seen_at"],
             "expires_at": r["expires_at"], "ip": r["ip"], "user_agent": r["user_agent"]} for r in rows]


def revoke_own_session(user_id: int, handle: str) -> str | None:
    """Revoke one of this user's active sessions by its handle. Returns the revoked session's hash, or None.
    Another user's handle matches nothing, so it cannot end their session."""
    with _db() as con, _tx(con):
        for row in con.execute("select id_hash from sessions where user_id = ? and revoked_at is null",
                               (user_id,)).fetchall():
            if hmac.compare_digest(session_handle(row[0]), handle):
                con.execute("update sessions set revoked_at = ? where id_hash = ?", (now(), row[0]))
                return row[0]
    return None


# ---- API tokens ----------------------------------------------------------------------------------------------------

def insert_token(*, user_id: int, name: str, prefix: str, token_hash: str, role_cap: str | None,
                 project_ids: list[str] | None, expires_at: int) -> dict:
    ts = now()
    ids = json.dumps(project_ids) if project_ids is not None else None
    with _db() as con, _tx(con):
        cur = con.execute(
            "insert into api_tokens (user_id, name, prefix, token_hash, role_cap, project_ids, created_at, expires_at) "
            "values (?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, name, prefix, token_hash, role_cap, ids, ts, expires_at))
        row = con.execute("select * from api_tokens where id = ?", (cur.lastrowid,)).fetchone()
    return token_public(row)


def token_public(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "name": row["name"], "prefix": row["prefix"], "role_cap": row["role_cap"],
        "project_ids": json.loads(row["project_ids"]) if row["project_ids"] else None,
        "created_at": row["created_at"], "expires_at": row["expires_at"],
        "last_used_at": row["last_used_at"], "revoked_at": row["revoked_at"],
    }


def token_row_by_hash(token_hash: str) -> sqlite3.Row | None:
    with _db() as con:
        return con.execute("select * from api_tokens where token_hash = ?", (token_hash,)).fetchone()


def touch_token(token_id: int, ts: int) -> None:
    with _db() as con, _tx(con):
        con.execute("update api_tokens set last_used_at = ? where id = ? and (last_used_at is null or last_used_at <= ?)",
                    (ts, token_id, ts - SESSION_WINDOW_CHECK_SECONDS))


def list_tokens(user_id: int) -> list[dict]:
    with _db() as con:
        return [token_public(r) for r in con.execute(
            "select * from api_tokens where user_id = ? order by id", (user_id,))]


def revoke_token(user_id: int, token_id: int) -> bool:
    with _db() as con, _tx(con):
        return con.execute(
            "update api_tokens set revoked_at = ? where id = ? and user_id = ? and revoked_at is null",
            (now(), token_id, user_id)).rowcount == 1


def revoke_user_tokens(con: sqlite3.Connection, user_id: int, ts: int) -> int:
    return con.execute("update api_tokens set revoked_at = ? where user_id = ? and revoked_at is null",
                       (ts, user_id)).rowcount


# ---- login attempts ------------------------------------------------------------------------------------------------

def _live_failures(con: sqlite3.Connection, key: str, ts: int, window: int = LOGIN_WINDOW_SECONDS) -> tuple[int, int]:
    row = con.execute("select * from login_attempts where key = ?", (key,)).fetchone()
    if row is None:
        return 0, 0
    failures = row["failures"] if ts - row["window_start"] < window else 0
    return failures, row["locked_until"]


def failure_state(key: str, ts: int, window: int = LOGIN_WINDOW_SECONDS) -> tuple[int, int]:
    """(failures in the current window, locked_until). A failure count restarts when its window passes, but an
    active lock does not: it runs its full length from the failure that set it."""
    if _no_database():
        return 0, 0
    with _db() as con:
        return _live_failures(con, key, ts, window)


def _bump(con: sqlite3.Connection, key: str, ts: int, *, lock_at: int | None = None,
          window: int = LOGIN_WINDOW_SECONDS, lock_seconds: int = LOCK_SECONDS) -> None:
    """Count one failure. Used inside a write transaction. A lock that is already running is never extended."""
    row = con.execute("select * from login_attempts where key = ?", (key,)).fetchone()
    locked = row["locked_until"] if row is not None else 0
    if row is None or ts - row["window_start"] >= window:
        window_start, failures = ts, 0
    else:
        window_start, failures = row["window_start"], row["failures"]
    failures += 1
    if lock_at is not None and failures >= lock_at and locked <= ts:
        locked = ts + lock_seconds
    con.execute(
        "insert into login_attempts (key, window_start, failures, locked_until) values (?, ?, ?, ?) "
        "on conflict (key) do update set window_start = excluded.window_start, failures = excluded.failures, "
        "locked_until = excluded.locked_until", (key, window_start, failures, locked))
    con.execute("delete from login_attempts where window_start < ? and locked_until < ?",
                (ts - 86400, ts))  # keep the table small; a row with an active lock is kept


def reserve_login_attempt(user_key: str, ip_key: str, ts: int) -> str:
    """Count one sign-in attempt as a failure BEFORE its password is checked, in one write transaction, so N
    concurrent guesses cannot pass the budget. Returns 'ip' (the address is over its budget: nothing counted),
    'locked' (the user is locked: nothing counted, and the caller must not hash the user's password), or
    'reserved' (both keys were counted; settle_login_success undoes that when the password is right)."""
    with _db() as con, _tx(con):
        ip_failures, _ = _live_failures(con, ip_key, ts)
        if ip_failures >= IP_FAILURES_LIMIT:
            return "ip"
        _, locked_until = _live_failures(con, user_key, ts)
        if locked_until > ts:
            return "locked"
        _bump(con, user_key, ts, lock_at=USER_FAILURES_BEFORE_LOCK)
        _bump(con, ip_key, ts)
        return "reserved"


def settle_login_success(user_key: str, ip_key: str) -> None:
    """A right password: clear the user's counter and lock, and give back this attempt's address count. The address
    count is decremented, not cleared, so a success cannot reset the budget of an address that is guessing."""
    with _db() as con, _tx(con):
        con.execute("delete from login_attempts where key = ?", (user_key,))
        con.execute("update login_attempts set failures = case when failures > 0 then failures - 1 else 0 end "
                    "where key = ?", (ip_key,))


def record_failure(key: str, ts: int, *, lock_at: int | None = None, window: int = LOGIN_WINDOW_SECONDS,
                   lock_seconds: int = LOCK_SECONDS) -> None:
    """Count one failure. Does nothing while a lock is running, so attempts against a locked account never extend it."""
    with _db() as con, _tx(con):
        _, locked_until = _live_failures(con, key, ts, window)
        if locked_until > ts:
            return
        _bump(con, key, ts, lock_at=lock_at, window=window, lock_seconds=lock_seconds)


def clear_failures(key: str) -> None:
    with _db() as con, _tx(con):
        con.execute("delete from login_attempts where key = ?", (key,))
