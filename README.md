# Syntra OSS

An open-source system that runs the software lifecycle on its own: it takes a task,
works out requirements, design and code, reviews it, opens a pull request, merges,
builds and deploys. People step in only for decisions that matter.

This repo is being built **one stage at a time**. Each stage is a version tag
(`v0.0.1`, `v0.0.2`, ...) with a doc in `docs/` that explains what was built and why.

**Current version: 0.0.14 (control room v3, live demo run).** See [docs/control-room-v3.md](docs/control-room-v3.md).
[docs/stage-12.md](docs/stage-12.md) (v0.0.13), [docs/stage-11.md](docs/stage-11.md) (v0.0.12). Product gaps: [docs/product.md](docs/product.md).
[docs/stage-11.md](docs/stage-11.md) (v0.0.12). Every stage and how to try it: [docs/stage-10.md](docs/stage-10.md).
[docs/stage-9.md](docs/stage-9.md) (v0.0.10).
[docs/stage-8.md](docs/stage-8.md) (v0.0.9).
[docs/stage-7.md](docs/stage-7.md) (v0.0.8).
[docs/stage-6.md](docs/stage-6.md) (v0.0.7).
[docs/stage-5.md](docs/stage-5.md) (v0.0.6).
[docs/stage-4.md](docs/stage-4.md) (v0.0.5, with the v0.0.5.1 hardening).
Stage 4 runs submitted code without a sandbox. Read the warning in that doc first.
Stage 3: [docs/stage-3.md](docs/stage-3.md) (v0.0.4).
Earlier stages: [docs/stage-0.md](docs/stage-0.md) (v0.0.1), [docs/stage-1.md](docs/stage-1.md) (v0.0.2),
[docs/stage-2.md](docs/stage-2.md) (v0.0.3).

Open http://127.0.0.1:8000/control-room to watch the intake graph run live.
The architecture, with the task workflow and its gates, is in [docs/architecture.md](docs/architecture.md).

## Quick start (Windows PowerShell)

```powershell
cd D:\repo\ai-factory
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"   # first time only
factory                              # starts the API on http://127.0.0.1:8000
```

## First run (accounts)

Sign-in is on by default (`FACTORY_AUTH=on`). On the first start, the factory prints a one-time setup token to
the console. Open http://127.0.0.1:8000/setup, enter that token, and create the first admin. Admins can also be
made from the command line with `python -m factory.cli admin create`. Details, environment variables and what
is not yet protected are in [docs/accounts-rbac.md](docs/accounts-rbac.md).

The interactive API docs at `/docs` are off while sign-in is on. Set `FACTORY_AUTH=off` on your own machine
(loopback only) to get them back.

Two pages show the factory at work:

- http://127.0.0.1:8000/control-room: the live graph and event feed, and each task's stages.
- http://127.0.0.1:8000/factory-room: the pipeline, usage and cost per task and model, which
  model is in use (local or API) with a button to start a local one, project creation, a chat box
  that turns a request into a task, and each project's playbook (see `docs/stage-14.md`).

Run the tests with:

```powershell
python -m pytest -q
```

## What is here

| Path | What it is |
| --- | --- |
| `projects/<name>/project.yaml` | One file per project. Two demo projects ship in stage 0. |
| `factory/config.py` | Loads and validates every project file. |
| `factory/graph.py` | A hello LangGraph graph: the smallest possible "phase". |
| `factory/api.py` | A FastAPI app that lists projects and runs the graph. |
| `factory/accounts.py`, `factory/auth.py`, `docs/accounts-rbac.md` | Phase U1 of accounts and access control: users, teams, project roles, sessions, API tokens, first-run setup and admin user routes. The existing routes are not yet permission-checked (phase U2). |
| `factory/cli.py` | The `factory` command that starts the API. |
| `factory/intake.py` | Stage 1: the intake graph (normalise, screen, risk, dedupe, store). |
| `factory/store.py` | Stage 1: one SQLite file per project under `data/`. |
| `factory/adapters.py` | Stage 1: GitHub and Slack webhooks, with signature checks. |
| `factory/specs.py`, `agents/` | Stage 1: agent specs as Markdown with front matter. |
| `factory/events.py`, `factory/static/` | Stage 2: live events and the control room page. |
| `factory/plan.py` | Stage 3: requirements and design, with pauses and human gates. |
| `factory/workspace.py`, `factory/code_phase.py` | Stage 4: worktrees, parallel coders, tests, fix limit. |
| `factory/sandbox.py`, `factory/checkpoints.py`, `docker/sandbox/` | Stage 11: Docker sandbox (default); process sandbox as an explicit choice. SQLite checkpoints. |
| `factory/review.py` | Stage 5: review, pull requests and merge, against a local bare remote. |
| `factory/llm.py` | Model routing: one config switch (`FACTORY_LLM_PROVIDER`). |
| `factory/deploy.py` | Stage 6: build a release from main, deploy to staging, roll back on a failed smoke check. |
| `factory/observe.py` | Stage 7: integrity probes and feedback, both turned into intake tasks. |
| `factory/evals.py`, `evals/` | Stage 9: deterministic evals for intake risk and path rules; results per version. |
| `factory/showcase.py` | Stage 10: one command that walks the whole factory, end to end. |
| `factory/agent.py`, `factory/coder.py`, `agents/` | Stage 12: agent runtime (tools, allowlists, budgets, retries, trace); coder and architect agents. |
| `factory/demo.py`, `factory/static/control_room.html` | v0.0.14: live demo run from the control room, and the rebuilt page. |
| `factory/telemetry.py`, `factory/pricing.py`, `factory/usage.py`, `config/pricing.yaml` | Stage 13: OpenTelemetry spans for every model call and agent run, a per-project usage ledger, prices as data, and cost roll-ups. |
| `factory/pipeline.py` | Stage 13/14: the execution engine. Ingests tasks (inbox folder, API, webhooks, chat) and walks each one through its project's playbook, stopping at every human gate. |
| `factory/playbook.py`, `config/playbooks/default.yaml`, `factory/chat.py` | Stage 14: playbooks (the workflow of a project as YAML: steps, agents, handoffs, a model tier per step), the checks that stop a playbook from skipping a gate, and chat intake. See `docs/stage-14.md`. |
| `factory/localllm.py` | Stage 13: start, stop and fill a local Ollama server from inside the project. |
| `factory/github_issues.py`, `docs/connector-github.md` | GitHub Issues pull connector: reads open, labelled issues into a per-project approval inbox. Only an approved issue becomes a task. Read-only toward GitHub, polled, no webhook needed. |
| `factory/github_api.py`, `factory/config.py` (`normalize_github_repo`, `GithubConfig`), `docs/stage-15-git.md` | Stage 15, phase A: a required GitHub repository per project (`owner/name` or a github.com URL), the git settings (mode, push, open PRs, CI), and the token helpers (environment only). Nothing is pushed or written to GitHub yet. `project.yaml` is written atomically under a per-project lock, and a broken file is skipped with a log line (see Stage 15). |
| `factory/housekeeping.py`, `factory/store.py` (`close_task`, `purge_task_rows`, inbox dismiss and forget), `docs/stage-16-housekeeping.md`, `docs/connector-github.md` | Stage 16: force close (cancel) a task, which rejects its open pull requests and keeps its branch; purge an ended task from the database and the local git branch (usage costs are kept); dismiss inbox issues as tombstones that sync never re-adds, and forget them on purpose. |
| `factory/static/factory_room.html` | Stage 13: the factory room at `/factory-room`: pipeline stages, usage and cost, models, projects, chat, playbooks. |
| `tests/` | Smoke tests for all of the above. |
| `docs/` | One doc per stage. |

## Rules that hold from stage 0

- Secrets never go in git. Use `.env`, which is ignored. `.env.example` lists the names.
- Each project is isolated: its own config, and graph thread ids prefixed with its id.
- Every stage ships with a doc, a runnable demo and a tag.

## Live deploy

Every push deploys to Vercel: `main` is production, other branches and PRs get preview URLs. See [docs/deploy-vercel.md](docs/deploy-vercel.md).
