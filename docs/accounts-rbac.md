# Accounts and access control

Status: **phase U1 (accounts core and sign-in), with the U1 review fixes.** Sign-in, sessions, API tokens, first-run
setup and admin user management exist. **The existing routes are NOT yet permission-protected.** Phase U2 attaches the
permission checks to them. Until U2 lands, anyone who can reach the API can still call the project, task, playbook
and pipeline routes without signing in. Run the factory on a trusted machine, or keep it on loopback, until U2 is done.

## What exists now

- **Accounts** (`factory/accounts.py`): users (one global role: `admin` or `member`), teams, project memberships
  (roles `viewer` < `developer` < `approver` < `maintainer` < `owner`), sessions and API tokens. Storage is
  `data/auth/accounts.sqlite3`, separate from the per-project files. Set `FACTORY_DATA_DIR` to move it.
- **Passwords**: scrypt (N=2^15, r=8, p=1), a 16-byte random salt, stored as `scrypt$15$8$1$<salt>$<hash>`. A hash
  made at older parameters is upgraded on the next successful sign-in. A password must be 12 to 256 characters,
  must not equal the username, and must not be on a short list of common passwords. There are no composition rules.
- **Sign-in** (`factory/auth.py`): `POST /auth/login` sets the session cookie. The name is `__Host-syntra_session`
  when the cookie is Secure (over https, or with `FACTORY_COOKIE_SECURE=1`), and `syntra_session` on plain http. The
  cookie is HttpOnly, SameSite=Strict, Path=/. Every sign-in gets a new session id. A cookie sent before sign-in is
  ignored. Every failure gets the same `401 invalid username or password`, and an unknown user costs the same as a
  wrong password.
- **Lockout**: 5 failures for one username in 15 minutes lock that username for 15 minutes. The lock runs its full 15
  minutes from the failure that set it. Attempts made while it is locked are refused and count for nothing, so they
  never extend it. The right password during a lock also gets the generic `401`. 30 failures from one address in 15
  minutes give `429`. An IPv6 address counts by its /64, so one host cannot escape the budget by rotating addresses in
  its own /64.
- **Attempt budget under concurrency**: each attempt is counted as a failure before its password is checked, in one
  write transaction. A right password clears the username's counter and gives back the attempt's address count. So N
  concurrent wrong guesses cannot pass the 5-per-user or 30-per-address budget.
- **Password hashing is bounded**: at most 4 hashes run at once, process-wide. A sign-in, first-run setup or password
  change that cannot get a slot within about 2 seconds gets `503 {"detail": "server busy, try again"}`, and that
  answer never says whether the user exists. A refused busy attempt counts for nothing.
- **Sessions**: expire after `FACTORY_SESSION_IDLE_HOURS` (default 8) without activity, or `FACTORY_SESSION_DAYS`
  (default 7) after sign-in, whichever comes first. A password change ends the user's other sessions and every API
  token, and rotates the current session. A disabled user's sessions and API tokens stop working at once. Re-enabling
  the user does not restore the tokens.
- **CSRF**: a cookie session must send `X-CSRF-Token` with every unsafe request (POST, PUT, PATCH, DELETE). The value is
  returned by `/auth/login` and `/auth/me`. If the browser sends an `Origin` header, it must equal
  `FACTORY_PUBLIC_ORIGIN` when that is set, and otherwise its host must match the request `Host`. A request with an
  `Authorization` header whose scheme is not `Bearer` (for example `Basic` from a front-end proxy) is treated as if
  it had no such header, so the cookie decides. Bearer-token requests are not subject to CSRF.
- **API tokens**: `syt_<8 hex>_<secret>`, created from a signed-in session with `POST /auth/tokens`. The full token is
  returned once, in that response. Only its SHA-256 hash is stored. Tokens default to 90 days (max 365). A token can
  carry a `role_cap` and a `project_ids` allowlist. Tokens cannot create tokens. A token may be scoped only to projects
  its creator belongs to. An admin may also name a well-formed project id that does not exist yet. A session can revoke
  any of its user's tokens with `DELETE /auth/tokens/{id}`. A token can revoke only itself, and any other id gets
  `403 not available to API tokens`.
- **Must-change passwords**: accounts made by an admin, or reset by one, must change the password before anything
  else. Until then only `/auth/me`, `/auth/password` and `/auth/logout` answer.
- **Admin routes** (admin only in U1): `/admin/users`, `/admin/teams`, `/admin/projects/{id}/members`. Nobody can
  change their own role, status or memberships. The last enabled admin cannot be disabled or demoted: the check and
  the change share one write transaction.
- **Grant rules** (checked inside the same transaction as the write): a grant can never exceed the granter's own
  project role, and a grant that already exists can be replaced or removed only by a granter whose role is at least
  that grant's role. A global admin counts as owner on every project. A user's effective role is never taken from
  the request: it is read from the stored global role, disabled flag and memberships.

### Endpoints

| Method and path | Purpose |
| --- | --- |
| `GET /setup`, `POST /auth/setup` | First-run setup (only while no user exists) |
| `GET /login`, `POST /auth/login`, `POST /auth/logout` | Sign-in and sign-out |
| `GET /auth/me` | Current user, CSRF value, `auth_mode`, `must_change_pw`, `perms` (empty until U2) |
| `POST /auth/password` | Change own password (`current`, `new`). Returns `tokens_revoked`. Not for API tokens. |
| `GET /auth/sessions`, `DELETE /auth/sessions/{handle}` | List or end own sessions. A session's `id` is an opaque handle, never the cookie or its hash. The delete is not for API tokens. |
| `GET /auth/tokens`, `POST /auth/tokens`, `DELETE /auth/tokens/{id}` | Own API tokens. Creating one needs a signed-in session. |
| `GET/POST /admin/users`, `PATCH /admin/users/{id}`, `POST /admin/users/{id}/reset-password` | User management |
| `GET/POST /admin/teams`, `DELETE /admin/teams/{id}`, `/admin/teams/{id}/members[/{user_id}]` | Teams |
| `GET/PUT /admin/projects/{id}/members`, `DELETE /admin/projects/{id}/members/{type}/{principal_id}` | Project roles |

Every request body is strict: an unknown field is a `422`. A `422` from these routes lists the field locations
and messages only, and never echoes the input, so a password is not repeated back.

## API tokens and the U2 rule

- **Tokens are refused on every account and admin route.** That covers every `/admin/*` route, `POST /auth/password`,
  `DELETE /auth/sessions/{handle}` and `POST /auth/tokens`. Each returns `403 {"detail": "not available to API
  tokens"}`, and the refusal comes before the request body is read. Revoking one's own token stays allowed.
- **The U2 rule** (written in `factory/auth.py`, as `CAPPED_TOKEN_RULE` and `capped_project_role`). A capped token,
  meaning one with a `role_cap` or a `project_ids` list, never has global admin power. An admin's token gets no
  implied owner role. Its effective role on a project is `min(role_cap, the user's own project grant)`, and only when
  the project is inside `project_ids` and the user holds a grant there (direct or through a team). Otherwise it has
  nothing there. An uncapped token acts with the user's full role, which is never more than the user has.
- **user_id 0 principals.** The dev and test principals have no account row. A U2 check must read the principal's
  `global_role` before it looks up memberships, because a lookup for user_id 0 finds nothing. Grant and revoke
  checks already do this: only user_id 0 uses the role it was given.

## First-run setup

1. Start the factory: `uv run factory`, or `python -m factory.cli`.
2. While no user exists, startup prints one line to **stdout**:
   `[syntra] first-run setup: open /setup and enter this one-time setup token: ...`
   The generated token is kept in process memory and is never written to a file, the events log or a response. Because
   it goes to stdout, anything that captures stdout (a terminal log, a service manager or a container log collector)
   captures it too. With several workers, each worker prints a different token and accepts only its own, so a setup
   request that lands on another worker gets `403`. For first-run setup, either set `FACTORY_BOOTSTRAP_TOKEN` (one
   value every worker shares) or run a single worker.
3. Open `http://127.0.0.1:8000/setup`, enter the token, and create the first admin. The browser is signed in as
   that admin.
4. After that, `/setup` and `POST /auth/setup` return `404`. Repeated wrong tokens from one address get `429`.

To script setup, set `FACTORY_BOOTSTRAP_TOKEN` to a long random value (at least 32 characters) before starting. The
factory then uses that value instead of generating one, and prints it on the startup line as above. A shorter value
stops startup with an error that names the variable, and never shows the value. That check runs at every startup, even
after setup is done, so a leftover short value stops an existing install too. Remove the variable or lengthen it.

Admins can also be made from the command line, on the machine that holds the data folder:

```powershell
uv run python -m factory.cli admin create                 # asks for a username, then a password (typed twice)
uv run python -m factory.cli admin reset-password alice   # temporary password; alice must change it at sign-in
uv run python -m factory.cli admin unlock alice           # clears alice's sign-in lockout
uv run python -m factory.cli admin unlock alice --ip 203.0.113.9   # also clears one address's sign-in budget
```

`admin create` refuses a username that is already taken. Neither command prints the password. `reset-password` also
clears that user's lockout, and so does the admin API's reset. `unlock` needs no account: a lockout can name a
username that does not exist, and the lock on it still clears. `--ip` takes an IP address; an IPv6 address clears the
budget of its whole /64.

## Environment variables (names only; values are never stored in the repo)

| Variable | Default | Meaning |
| --- | --- | --- |
| `FACTORY_AUTH` | `on` | `off` skips sign-in for a developer on loopback. Any other value keeps sign-in on. See "Auth-off mode". |
| `FACTORY_BOOTSTRAP_TOKEN` | generated | The first-run setup token, at least 32 characters. Shorter stops startup. Use only while no user exists. |
| `FACTORY_COOKIE_SECURE` | unset | `1` makes the session cookie `Secure`, and then it is named `__Host-syntra_session`. Needed behind https. |
| `FACTORY_SESSION_IDLE_HOURS` | `8` | Idle timeout for a session, clamped to 0.25 to 720 hours. A value that is not a number, or is inf or nan, gives the default. |
| `FACTORY_SESSION_DAYS` | `7` | Absolute lifetime of a session from sign-in, clamped to 1 to 90 days. A value that is not a number, or is inf or nan, gives the default. |
| `FACTORY_TRUST_PROXY` | unset | `1` reads the client address from the last `X-Forwarded-For` entry. Turn on only behind your own proxy. Not allowed with auth off. |
| `FACTORY_PUBLIC_ORIGIN` | unset | The full origin users reach the factory at, such as `https://factory.example.com`. When set, the CSRF `Origin` check compares to it instead of the `Host` header. |
| `FACTORY_ALLOWED_HOSTS` | `localhost,127.0.0.1,::1,testserver` | Comma list of Host names the API answers. Any other Host gets `400`. `[::1]` is also allowed by default. Set it to your public host name. |

## Auth-off mode

`FACTORY_AUTH=off` makes every request an admin called `dev`. It is only for one developer on one machine. A request
is answered only if all of these hold, and otherwise gets `503 auth off is loopback only`:

- the client address is `127.0.0.1`, `::1` or `localhost`, and so is the server socket it arrived on;
- the `Host` header is loopback too;
- `FACTORY_TRUST_PROXY` is not set to a true value (`1`, `true`, `yes` or `on`);
- there is no `Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Port`, `X-Forwarded-Proto` or `X-Real-IP`
  header.

With auth off, `factory` starts uvicorn with `proxy_headers=False` and `forwarded_allow_ips=""`, so uvicorn never
rewrites the client address from forwarding headers. `GET /health` reports `"auth": "on"` or `"off"`.

## Other behaviour

- `/docs`, `/redoc` and `/openapi.json` are off while auth is on (decided when the app starts).
- Every response carries `X-Request-ID`. Every `/auth/*` and `/admin/*` response carries `Cache-Control: no-store`.
- `/login` and `/setup` carry `X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'` and
  `X-Content-Type-Options: nosniff`, so they cannot be framed or sniffed.
- The login page sends the browser on to a `next` target only if it is a same-origin path. The check
  (`safeNext` in `factory/static/login.html`) rejects absolute URLs, `//host`, `/\host` and control characters. A
  test runs that function under node where node is installed.
- Project ids `auth`, `accounts`, `checkpoints`, `inbox`, `releases`, `envs`, `remotes`, `repos`, `run`, `sandbox`,
  `ollama` and `telemetry` are reserved and refused with `422`.

## Not yet done (later phases)

- U2: permission checks on every existing route, `require(...)` on each route, and enforcement of the U2 rule above
  for project routes.
- Audit log of account and permission changes.
- Web pages for managing users (the admin API exists; the page does not).
