# Product: what an enterprise-ready Syntra OSS still needs

The goal is a product that each enterprise customer runs for itself, on its own machines,
with its own models and its own code. This page lists what the repository does today, and
what a customer would need before relying on it. It is a list of gaps, not a plan with
dates.

## Design choices that already fit that goal

- **Self-hosted.** Everything runs on the customer's machine or server. Nothing needs a
  factory-operated service. Models run locally (Ollama) or with the customer's own API key.
- **One data store per project.** Each project's tasks, pull requests, deployments and
  observations live in their own files (SQLite today). A project cannot read another
  project's data through the API.
- **Every decision is recorded.** Tasks, plan answers, approvals, PR decisions, merges,
  deploys, rollbacks and observations are rows with timestamps. Events are published for
  each change.
- **Gates that cannot be skipped in code.** A high-risk task waits for a person. A merge
  needs an approved pull request and the reviewed commit. A deploy needs the smoke test to
  pass, or it is rolled back.
- **Keys stay out of files.** Model keys come from the environment only, are never stored,
  and are never returned by the API.
- **Open-source components with permissive licences** so far: LangGraph, FastAPI, pydantic,
  pytest and PyYAML are MIT-licensed; Ollama is MIT; Langfuse core is MIT, with an
  enterprise directory under a separate licence that must not be used without a review.

## What an enterprise version still needs

### Identity and access
- **SSO** (OIDC or SAML) for the control room and the API. Today there is no login at all;
  the server binds to 127.0.0.1 and trusts anyone who can reach it.
- **RBAC.** At least roles for requester, reviewer, approver and operator. Today a
  "decision" can be made by anyone who can call the API. Approvals must be tied to a
  person and checked against the role.
- **Service accounts** for webhooks and CI, with their own scoped credentials.

### Secrets
- **A secrets manager** (for example Vault, or the customer's cloud secrets store) instead
  of environment variables. Today the webhook secrets and the model key come from the
  environment of the process.
- **Rotation** of webhook secrets and model keys without a restart.
- **Sandbox secrets.** The Docker sandbox passes no host variables, which is correct. A
  test that needs a credential would need a scoped, short-lived one, and none exists yet.

### Isolation and execution
- **A real sandbox boundary is in place** (Docker: no network, read-only root, no root user,
  dropped capabilities). It still needs a review by someone who runs containers in
  production, and a seccomp/AppArmor profile, which is not set.
- **Per-tenant isolation at the network and storage level.** One customer per deployment
  is the safe default; shared multi-tenant hosting is not safe yet.
- **Resource quotas per project** (token budgets exist per agent; a project-wide budget and
  a monthly cap do not).

### Audit and compliance
- **An append-only audit log** of who approved what, and when. The database rows can be
  edited; an audit trail needs to be tamper-evident (for example hash-chained).
- **Retention and deletion** rules, including deleting a customer's data on request.
- **Model traces.** Spans (data/telemetry/spans.jsonl) hold names, token counts and cost, never
  prompt text. The usage ledger in each project's SQLite file is likewise numbers only. Both still
  need retention rules, and a collector that receives them needs access rules.

### Reliability
- **Postgres** for state, with migrations, backups and a tested restore. SQLite is for
  development.
- **Durable event log.** Events are in memory today and the last 500 are kept.
- **Health checks, metrics and alerts** for the factory itself. Spans exist (stage 13); metrics
  and alerting on them (a spend cap that stops the pipeline, for example) do not.
- **Upgrades.** A customer must be able to upgrade the factory and roll back the upgrade.

### Licensing and supply chain
- **A licence review** of every dependency, including transitive ones, before shipping to
  a customer. The list in `pyproject.toml` is short, but nothing has been audited.
- **Pinned and scanned images.** The sandbox base image (`python:3.12-slim`) and the Ollama
  model weights each have their own licence and need to be recorded.
- **Model licences.** Local models carry their own terms (some forbid commercial use or
  require attribution). Each model the product offers needs a checked licence.
- **Signed releases**, with a software bill of materials.

### Operations
- **Installer and documentation** for a customer's IT team: requirements, hardware for the
  local model, and an upgrade guide.
- **Support boundaries.** What the factory decides on its own and what a person must
  approve, written down for the customer's risk team.

## What this repository deliberately does not claim

- It does not claim the generated code is correct. The tests and the review are only as
  good as the tests a project has.
- It does not claim the sandbox stops a determined attacker. It stops the common cases:
  network use, writes to the host, root, and host secrets.
- It does not claim a local model is reliable. Stage 12 measures it, and the measured
  results are in its doc.
