# Stage 14: playbooks, the execution engine, and chat

Version `v0.0.16`. Every project now has a **playbook**: a YAML file that lists the steps of its
workflow, the agent each step directs, and where each step hands off to. The pipeline from stage 13
is now an execution engine that reads the playbook instead of a hard-coded sequence. A person can
also tell a project what to build in a chat box.

The design follows Anthropic's "Building effective agents": a playbook is a **workflow** (a fixed,
code-defined path with gates between steps) and the agents do the open-ended work inside a step.
A `next` that routes on risk tier is the *routing* pattern. The factory keeps open-ended agent
autonomy out of the control flow on purpose.

## The playbook file

The factory-wide default is `config/playbooks/default.yaml`. A project can have its own at
`projects/<id>/playbook.yaml`; without one it follows the default. A project created through
`POST /projects` gets its own copy of the default, so it can change it without touching others.

```yaml
name: default
version: 1
steps:
  - id: intake        # the stage name the dashboard shows
    action: intake    # intake | plan | code | review | merge | deploy | observe
    agent: intake-triage   # optional: an agent in agents/ that does this step's work
    next: plan        # a step id or "end"; leave out to go to the following step
  - id: deploy
    action: deploy
    next: {by: risk_tier, low: end, default: observe}   # routing on the task's risk tier
```

Handoffs: `next` names the step a task goes to. Routing picks the target from the task's risk tier
(`low`, `medium`, `high`, `critical`, with a required `default`). Steps a task's path never visits
are recorded as `skipped` when its walk ends, so the dashboard still shows a finished task.

## What a playbook cannot do

A playbook orders actions; it cannot create them or take a gate away.

- `ACTIONS` in `factory/playbook.py` is the full list. An unknown action is refused.
- Approval, merge and deploy gates are inside the actions (plan approval, the pull-request
  approval, the test gate, staging-only deploy), so every playbook stops at them.
- The loader refuses a playbook where an action can run without the one before it on **every**
  path (code needs plan, review needs code, merge needs review, deploy needs merge, observe needs
  deploy), one that loops, one with a step no handoff reaches, one that uses an action twice,
  one that does not start with intake, and one that names an agent not in `agents/`.
- The file is read with `yaml.safe_load` and validated. Agent text never edits it.

## The execution engine

`factory/pipeline.py` loads the project's playbook, starts at its first step, runs the step's
action (`HANDLERS`), records the stage under the step's id, and follows `next`. Everything else
from stage 13 is unchanged: `waiting_human`, `blocked`, `failed` and `stopped` stop the walk, the
walk resumes on the next pass, and failed or stopped tasks are not retried. If a project's
playbook is broken, that project is skipped with a `pipeline_error` event and the others still run.

## Chat

`POST /projects/{id}/chat` with `{"message", "run": true}` opens a task with source `chat`. It goes
through the normal intake (screening, risk scoring, de-duplication), then follows the playbook. With
`run` true a background thread starts the walk; if a pass is already running the next pass picks it
up. The reply is built from the task and the playbook, not by a model. A message that tries to
set a risk tier or approve something is flagged at intake like any ticket and cannot act.

## API

| Route | What it does |
|---|---|
| `GET /playbook` | The factory default: the parsed steps, the YAML, and the available actions. |
| `GET /projects/{id}/playbook` | The project's playbook (`source` is `project` or `default`). `422` if it is invalid. |
| `PUT /projects/{id}/playbook` | Replace it with `{"yaml": "..."}`. Validated first; `422` with the reason and nothing saved if invalid. |
| `POST /projects/{id}/chat` | Tell the factory what to build. |

The factory room has two new views: **Chat** and **Playbooks** (the steps and handoffs, an editor,
and a save that shows the validation error).

## Not done

- Actions cannot be added from YAML. A new action is code in `pipeline.HANDLERS` and
  `playbook.ACTIONS`.
- No parallel steps, and no loop back (for example review sending work back to code). A task
  that the automatic review rejects still waits for a person.
- Per-step model tier, budget, or retry settings are not in the playbook yet. The `agent` field
  names the agent and is shown on the page; the agents' own specs still choose the model tier.
- The control room's task panel still counts stages from the same API, so it follows the
  playbook, but it was not otherwise changed.
- Editing a playbook while a task is mid-walk keeps its recorded stages; stage rows for ids the
  new playbook no longer has are ignored by the views.
- Chat is one message in, one task out. It has no memory of earlier messages and does not ask
  follow-up questions itself; the plan step's analyst does that.
