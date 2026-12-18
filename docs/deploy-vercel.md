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
