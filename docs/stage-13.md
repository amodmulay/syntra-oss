# Stage 13: projects, the automated pipeline, OpenTelemetry cost tracking, and the factory room

Version `v0.0.15`. Four things landed together: you can create projects, tasks now move through
the whole lifecycle on their own, every model call is traced and priced, and a second page, the
**factory room**, shows all of it.

## 1. Creating projects

`POST /projects` with `{"id", "name", "description", "default_tier", "human_approval_from",
"token_budget_per_task", "github_repo"}` (`"github_repo"` is required since stage 15, and
`"github_labels"` is optional; see `docs/connector-github.md`) validates the input with the same schema the loader uses and writes
`projects/<id>/project.yaml`. An id that already exists returns `409` and nothing is written. An id
must match `^[a-z][a-z0-9-]{1,39}$`, which rules out slashes and `..`. Each project keeps its own
folder, its own SQLite file (created on first use), its own repository and its own `<id>:` graph
thread ids.

A new project's repository starts with the same small demo codebase as the demo projects
(`workspace.DEMO_FILES`). A real project would start from an import of its own repository; that is
not built yet.

`FACTORY_PROJECTS_DIR` sets where project folders live (the tests use it, so they never write into
`projects/`).

## 2. The automated pipeline

Stages (the default playbook, see `docs/stage-14.md`): `intake → plan → code → review → merge → deploy → observe`. Each stage of each task has a
status: `pending`, `running`, `done`, `waiting_human`, `blocked`, `failed`, `stopped` or `skipped`.

`factory/pipeline.py` walks a task through them by calling the same gated functions the API calls.
It **never decides for a person**:

| Situation | Result |
| --- | --- |
| The plan asks questions, or its risk needs approval | `plan: waiting_human` |
| The pull request is `awaiting_approval` | `review: waiting_human` |
| No model is ready, the sandbox (Docker) is down, or the tests keep failing | `blocked`, retried on the next pass |
| The plan or pull request was rejected | `stopped` |
| The coder returned nothing usable, a merge conflicts, or a deploy's smoke test fails | `failed` |

`failed` and `stopped` tasks are not retried by themselves, so a broken task cannot burn tokens in a
loop. Deploys go to staging only. The coder agent's output is checked by the same path and size rules
as before, and the tests run in the sandbox as before.

**Ingesting tasks.** Tasks arrive through the REST API, the GitHub and Slack webhooks (unchanged), and
now a folder: files dropped in `data/inbox/<project>/` become tasks on the next pass. A `.md` or `.txt`
file has its title on the first line and the description after it; a `.json` file holds `{"title",
"body"}`. Ingested files move to `processed/`, unreadable ones to `rejected/`.

**Running it.**

- `POST /pipeline/run` runs one pass in the background (`202`; `409` if one is running). Body
  `{"project_id", "task_id"}` is optional and narrows the pass.
- `POST /pipeline/autorun` with `{"enabled": true, "interval_seconds": 30}` runs a pass on a timer.
  It is **off** until asked, and it never starts on import or at server start.
- `GET /pipeline` shows whether it is on, how many passes have run, and whether one is running.
- `GET /projects/{id}/pipeline` lists each task with all seven stages and the current one.

Each stage change is also an event on the live feed (`kind: "pipeline"`).

## 3. OpenTelemetry, tokens and cost

`factory/telemetry.py` emits, for every model call, a span named `gen_ai.chat` with:

`gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`,
`factory.project_id`, `factory.task_id`, `factory.stage`, `factory.agent`, `factory.tier`,
`factory.llm.mode` (`local` or `api`), `factory.cost_usd` and `factory.priced`.

Each agent run is a parent span, `factory.agent.run`, that carries no token counts, so adding up the
model-call spans never double counts. Prompt text, replies and keys are **never** put in a span.

Which task a call belongs to is set with `telemetry.attribution(project, task, stage, agent)`, a
context variable. The pipeline, the coder, and the plan graph set it, so the architect that runs
inside the plan graph is attributed correctly. Code that makes a model call on a new thread must set
it inside that thread.

**Where the data goes**

1. `data/telemetry/spans.jsonl`: one JSON span per line, always on, for collating later.
2. An OTLP collector: install the extra (`pip install -e ".[otlp]"`) and set
   `OTEL_EXPORTER_OTLP_ENDPOINT`. Without the extra the setting is reported but ignored.
3. The **usage ledger**: table `llm_usage` in each project's own SQLite file, one row per call with
   the task, stage, agent, model, mode, tokens, cost, duration and the span's trace id. "Which task
   used which model and what it cost" is one query, and `GET /usage` and
   `GET /projects/{id}/usage` answer it, rolled up by project, model, task, stage and agent.

**Cost.** Prices are data, in `config/pricing.yaml` (USD per million tokens), not in code:

| Model | Input | Output |
| --- | --- | --- |
| `claude-haiku-5-5` | $0.10 (prompts over 100K tokens: $0.50) | $0.50 ($2.50) |
| `claude-sonnet-5-5` | $2.00 | $10.00 |
| `claude-opus-5-5` | $4.00 | $20.00 |
| `claude-fable-5-2` | $8.00 | $40.00 |

These are Anthropic's published prices as of 2026-11-03; check them before relying on them for billing.
A local model (ollama) is priced at $0. A model missing from the file is **unpriced**: its cost is
`null`, it is counted as a call with its tokens, and the page shows how many calls were unpriced, so a
total is never presented as complete when it is not. Cache reads and writes are not tracked yet, so a
cached call is priced at the plain rate and may be overstated.

## 4. The factory room

`/factory-room` is a second page, beside the control room (`/control-room`), with five views:

- **Overview:** spend, tokens, calls, tasks, who needs a person, the active model, spend by model.
- **Pipeline:** every task with its seven stage chips; run a pass now; turn the automatic run on.
- **Usage and cost:** by model, stage, agent, task (with the project's token budget and an "over"
  flag), project, the latest calls with trace ids, and where the OpenTelemetry data is going.
- **Models:** each tier's route with a `local` / `API` / `off` label, a switch for the backend, and the
  local server controls (below).
- **Projects:** the project list, a form to create one, and a form to add a task.

The control room's **Tasks** view also shows the stages now.

### Local and API models

`GET /llm` now includes `mode` (`local`, `api` or `off`) for the backend and for each tier.
`POST /llm/provider {"provider": "ollama" | "anthropic" | "none"}` switches the backend **for the
running server only**. It is not saved, and keys are never read from or written to the page.

**Spin up a local model inside the project:**

- `GET /llm/local`: is Ollama installed, is the server answering, did the factory start it, is the
  model downloaded, is a download running.
- `POST /llm/local/start`: runs `ollama serve`, bound to this machine, with the models kept in
  `data/ollama/models` inside the project. If a server already answers, it is left alone.
- `POST /llm/local/pull`: downloads the configured model (`FACTORY_OLLAMA_MODEL`) in the background.
- `POST /llm/local/stop`: stops a server **the factory started**. It will not stop one it did not.

The program is the `ollama` binary found on PATH, the arguments are fixed, the host must be this
machine, and the model name must match a strict pattern. Nothing comes from the request body. If Ollama
is not installed, `start` returns `424` with the download link.

## Not done

- No spend cap: nothing stops the pipeline when a budget is passed. The per-task token budget is shown,
  and flagged when exceeded, but not enforced across agents.
- No Langfuse or other trace viewer ships. Point an OTLP collector at one if you want it.
- Cache-token pricing, and a per-minute or per-month cost view.
- The pipeline's `blocked` tasks are retried every pass; there is no back-off.
- Importing a real repository into a new project.
- The page has no login, as before; the server listens on `127.0.0.1` only.
