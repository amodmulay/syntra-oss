# Live deploys on Vercel

Every push to GitHub deploys the FastAPI app (`factory.api:app`) to Vercel through the Vercel GitHub integration.

- Push to `main` = **production** deploy (the stable project URL).
- Push to any other branch or open a PR = **preview** deploy with its own URL (Vercel comments it on the PR).
- `/` redirects to `/control-room`; `/health` shows the running version.

## Settings (Vercel project environment variables)

| Variable | Value | Why |
|---|---|---|
| `FACTORY_DATA_DIR` | `/tmp/syntra-data` | The function filesystem is read-only except `/tmp`. |
| `FACTORY_ALLOWED_HOSTS` | `*.vercel.app` | Host allowlist for the Vercel URLs. |
| `FACTORY_TRUST_PROXY` | `1` | Vercel sits in front as a reverse proxy. |
| `FACTORY_BOOTSTRAP_TOKEN` | secret (sensitive) | Setup token for `/setup` to create the first admin. |

## Limits

This is a live view of the UI and API, not a full factory host. `/tmp` is wiped whenever an instance
restarts, so accounts and runs there are temporary (create the admin again with the bootstrap token).
Docker sandboxes, local Ollama and long pipeline runs need a real host (see `docker/`).

## Temporary site login (stopgap)

`factory/auth.py` has a `SiteGate` middleware that puts HTTP Basic login in front of every path and method
on the Vercel deployment. It is a temporary stopgap, to be removed when issue #1 ships.

| Variable | Value | Why |
|---|---|---|
| `FACTORY_SITE_GATE` | `on` | Turns the gate on. |
| `FACTORY_SITE_LOGIN_SHA256` | sha256 hex of `user:password` (64 lowercase hex chars) | The only copy of the login; the password itself is never stored. |

- Set both variables in Vercel **before** the PR that adds this gate is merged. Merging to `main` deploys
  production immediately; without these variables set, the gate answers 503 and the site is closed.
- With the gate on and no valid hash, every request gets 503. With the gate off (both variables unset), the
  site behaves as before.
- Reverting or rolling back the deploy to a version without this gate reopens the site with no login.
- Remove this middleware (and these variables) when issue #1 ships.
