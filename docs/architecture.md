# Architecture

How Syntra OSS is put together today, and how one task moves through it. Everything here
describes the repository as it is. What is not built yet is listed at the end, on its own.

The same picture is on the control room's **How it works** view (`/control-room#how`), with an
animated walkthrough of one task.

## System architecture

Work arrives from five kinds of source. A task is created only at intake. The GitHub issues
connector is the one source with a person in front of it: its issues wait in an approval inbox
until someone approves them.

```mermaid
flowchart LR
  subgraph SRC ["Sources"]
    GH["GitHub issues (pull connector, label-gated)"]
    INB["Approval inbox (a person approves)"]
    HOOK["Webhooks (GitHub, Slack)"]
    CHAT["Chat"]
    REST["REST API"]
    FOLD["Inbox folder data/inbox/{project}/"]
  end
  GH --> INB
  INB -- "approved" --> INTAKE
  HOOK --> INTAKE
  CHAT --> INTAKE
  REST --> INTAKE
  FOLD --> INTAKE

  subgraph ENG ["Playbook engine (factory/pipeline.py, playbook from config/playbooks)"]
    INTAKE["intake"] --> PLAN["plan"] --> CODE["code"] --> REVIEW["review"] --> MERGE["merge"] --> DEPLOY["deploy"] --> OBSERVE["observe"]
  end
  OBSERVE -. "failed probe: new task" .-> INTAKE
  DEPLOY --> REL["Release on local staging"]

  AG["Agents: agents/*.md (intake-triage, architect, coder)"] -.-> INTAKE
  AG -.-> PLAN
  AG -.-> CODE
  SBX["Test sandbox: Docker, no network by default"] -.-> CODE
  ROUTE["Model routing: FACTORY_LLM_PROVIDER (ollama, anthropic, none)"] --> AG
  AG -- "every model call" --> TEL["OpenTelemetry span and llm_usage row"]
  TEL --> UI["Control room and factory room"]
  ENG --> UI
```

## Task workflow with gates

The default playbook (`config/playbooks/default.yaml`) has seven steps. The engine walks them in
order. Each diamond is a check inside an action: the engine cannot pass it by itself, and no agent
output can pass it either. A task stops at `waiting_human`, `blocked`, `failed` or `stopped`, and the
next pipeline pass resumes it once a person has acted.

```mermaid
flowchart TD
  T["Task from any source"] --> I["intake: screen, score risk, drop duplicates"]
  I --> P["plan: architect writes requirements and design"]
  P --> PG{{"Gate: plan approval, if risk reaches human_approval_from"}}
  PG -- "needs a person" --> W1["waiting_human"]
  PG -- "approved, or below the tier" --> C["code: coder writes change and tests on a branch"]
  C --> SG{{"Gate: tests in the sandbox"}}
  SG -- "still failing after automatic fixes" --> H1["waiting_human"]
  SG -- "pass" --> R["review: pull request, automatic review"]
  R --> RG{{"Gate: pull request approval, if risk reaches human_approval_from"}}
  RG -- "needs a person" --> W2["waiting_human"]
  RG -- "approved, or below the tier" --> M["merge: approved pull request only, reviewed commit only"]
  M --> D["deploy: local staging, smoke test"]
  D -- "smoke test fails" --> RB["rolled back, status failed"]
  D --> O["observe: probe the staging release"]
  O -- "probe fails" --> NT["new task, starts at intake"]
  NT -.-> I
```

A task whose risk reaches the project's `human_approval_from` (default `high`) waits at the plan and at
the pull request. A task below that tier skips both gates. Every task still passes the test gate, the
approved-pull-request check before merge, and the staging smoke test.

## Components

| Box | What it does | Files |
| --- | --- | --- |
| GitHub issues connector | Reads open, labelled issues into the approval inbox. Read-only toward GitHub. | `factory/github_issues.py`, `docs/connector-github.md` |
| Approval inbox | Pending, approved and rejected issue items. Approving creates one task. | `factory/github_issues.py`, `factory/store.py` |
| Webhooks | GitHub and Slack requests, checked against an HMAC signature. | `factory/adapters.py`, `factory/api.py` |
| Chat | A plain-words request becomes an ordinary task. | `factory/chat.py` |
| REST API | Every route the control room and the factory room call. | `factory/api.py` |
| Inbox folder | `.md`, `.txt` and `.json` files in `data/inbox/` become tasks. | `factory/pipeline.py` (`ingest_inbox`) |
| Intake | Screens the request, scores risk, drops duplicates. | `factory/intake.py`, `agents/intake-triage.md` |
| Playbook | The steps of a project's workflow as YAML; the loader refuses a playbook that skips a gate or loops. | `factory/playbook.py`, `config/playbooks/default.yaml` |
| Execution engine | Walks the playbook and runs each step's action; stops at every gate. | `factory/pipeline.py` |
| Plan | Clarifying questions, requirements, design; plan approval for high risk. | `factory/plan.py`, `agents/architect.md` |
| Code and tests | Writes the change on a branch, runs the tests, fixes failures a few times. | `factory/code_phase.py`, `factory/coder.py`, `factory/workspace.py`, `agents/coder.md` |
| Test sandbox | Runs tests in Docker with no network. A process sandbox exists as an explicit choice. | `factory/sandbox.py`, `docker/sandbox/Dockerfile` |
| Review and merge | Pull requests against a local bare remote; approval; merge of the reviewed commit. | `factory/review.py` |
| Deploy | Builds a release from main, points staging at it, smoke-tests, rolls back on failure. | `factory/deploy.py` |
| Observe | Integrity probes and feedback; a failed probe opens a task. | `factory/observe.py` |
| Agent runtime | Tools, allowlists, budgets, retries and trace for an agent run. | `factory/agent.py` |
| Model routing | `FACTORY_LLM_PROVIDER` picks the provider (ollama, anthropic or none). A route that is not ready blocks the task; there is no fallback. A playbook step can set `model_tier`, a tier and never a model ID. | `factory/llm.py`, `factory/localllm.py`, `factory/agent.py` |
| Telemetry | An OpenTelemetry span per model call and agent run; prices are data. | `factory/telemetry.py`, `factory/pricing.py`, `config/pricing.yaml` |
| Usage ledger | One row per model call: tokens, model, cost, task. Cost roll-ups per project. | `factory/usage.py`, `factory/store.py` |
| Events | The live event log behind the control room's feed. | `factory/events.py` |
| Control room | Live run, board, tasks, pull requests, environments, observations, how it works. | `factory/static/control_room.html` |
| Factory room | Stages, usage and cost, models, projects, chat, playbooks, the issue inbox. | `factory/static/factory_room.html` |
| Storage | One SQLite file per project. | `factory/store.py` |
| Configuration | Loads and validates each project's `project.yaml`. | `factory/config.py` |
| Accounts and sign-in | Users, teams, project roles, cookie sessions, API tokens, first-run setup, admin routes. Existing routes are not yet permission-checked (phase U2). | `factory/accounts.py`, `factory/auth.py`, `docs/accounts-rbac.md` |

## Principles

- **Gates live in code.** Plan approval, pull-request approval, the sandbox test gate, the merge
  check and the staging-only deploy are checks inside the actions (`factory/plan.py`,
  `factory/review.py`, `factory/sandbox.py`, `factory/deploy.py`). A playbook can reorder or route
  steps. It cannot add an action, skip a required step or remove a gate.
- **Agent text is data.** Agent output can change files on the task's own branch. It cannot approve,
  change a risk tier or edit a playbook. The same holds for request text: a chat message can raise a
  risk flag at intake, and nothing more (`factory/chat.py`).
- **Projects are isolated.** Each project has its own folder under `projects/`, its own SQLite file,
  its own repository, and graph thread ids that start with the project id.
- **Keys come from the environment.** Model keys are read from the environment, are never written to
  a file, and are never returned by the API.
- **Every decision is recorded.** Tasks, plan answers, approvals, pull-request decisions, merges,
  deploys, rollbacks and observations are rows with timestamps, and each change is published as an
  event.

## Not built yet

These are gaps, not plans with dates. `docs/product.md` has the full list for an enterprise version.

- **Sign-in and roles.** Phase U1 adds accounts: sign-in with a cookie session or an API token, global admin and member roles, and project roles (`docs/accounts-rbac.md`). The existing routes are not yet permission-checked; phase U2 adds that. Until then the server binds to 127.0.0.1 and its routes trust anyone who can reach them.
  Approvals are not tied to a person's role.
- **A secrets manager.** Secrets come from environment variables.
- **Real GitHub pull requests and merges.** Pull requests and merges happen on a local bare remote.
  The GitHub connector only reads issues.
- **Production deploys.** Only `staging` is defined, and nothing is deployed off this machine.
- **Postgres.** State is in SQLite, one file per project.
- **A durable event log.** Events are kept in memory, and the last 500 are lost on restart.
- **Metrics, alerts and a spend cap.** The factory room shows spend. Nothing stops the pipeline when a
  budget is reached, and there is no project-wide or monthly budget.
- **A tamper-evident audit log**, and retention or deletion rules for spans and the usage ledger.
- **Importing an existing repository.** A new project starts from the demo codebase.
- **A seccomp or AppArmor profile** for the sandbox container.
