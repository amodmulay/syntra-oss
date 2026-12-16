# Stage 3: Requirements and design, with the first human gates

Version `v0.0.4`. Goal: a task gets a plan. The factory asks questions when a task is
too thin, writes the requirements, drafts a design, re-scores the risk, and stops for a
person when the risk is high. This is the first stage where the graph **waits**.

## The flow

```
analyse -> ask -> requirements -> design -> gate
            |                                |
     pauses: questions            pauses: approve or reject
     (only if the task is thin)   (only if risk >= the project's approval level)
```

A plan is started for a stored task with `POST /projects/{id}/tasks/{task_id}/plan`.
It runs until it either finishes or pauses. A pause is shown as `status`:

| Status | Meaning | What to send next |
| --- | --- | --- |
| `needs_answers` | The task is too thin. The graph asks two questions. | `POST .../plan/answers` with `{"answers": [...]}` |
| `needs_approval` | The re-scored risk needs a person. | `POST .../plan/decision` with `{"decision": "approve"}` or `"reject"` |
| `ready` | The plan finished with no human needed (low or medium risk). | nothing |
| `approved` / `rejected` | A person made the decision. | nothing |

`GET .../plan` shows the same view at any time.

## Try it

1. Start the factory and open http://127.0.0.1:8000/docs.
2. Create a thin task on `demo-alpha`:
   `POST /projects/demo-alpha/tasks` with `{"title": "Add CSV export", "body": "Users want it."}`.
3. Start its plan: `POST /projects/demo-alpha/tasks/{id}/plan`. Status is `needs_answers`,
   with the two questions in `pending`.
4. Answer them: `POST .../plan/answers` with two sentences. Status becomes `ready`, and
   the requirements and design appear.
5. Create a high-risk task: `{"title": "Change login flow", "body": "<a full sentence or two>"}`.
   Start its plan. Status is `needs_approval`. Send `{"decision": "approve"}` to finish.
6. Try `{"decision": "approve"}` on a `ready` plan. It is refused with 409, because
   nothing is waiting.

Run `python -m pytest -q`. Forty-nine tests should pass.

## What to look at in the code

- `factory/plan.py`, `ask` and `gate`: each calls `interrupt()`. The value passed to
  `Command(resume=...)` becomes the node's answer. That is the whole mechanism for pausing.
- `factory/plan.py`, `rescore`: the policy engine's second look. It reuses the intake
  rules, and it can only raise a tier.
- `factory/plan.py`, `plan_view`: the status is worked out from the saved graph state,
  not stored separately, so it cannot drift from what the graph actually did.
- `tests/test_plan.py`: the rules the gate must keep, such as "reject stops the plan" and
  "a decision with nothing waiting is refused".

## Decisions made in this stage

- **Deterministic analyst and architect, not LLM agents yet.** The plan uses Sonnet
  here. No API key is set up, and an LLM answer cannot be tested reliably. The nodes
  have the same shape the LLM version will have, so the graph, the gates and the API do
  not change when the models arrive.
- **Checkpoints in memory.** `interrupt()` needs a checkpointer. `InMemorySaver` is
  enough for one process. A restart loses paused plans, so Postgres checkpoints are the
  next step before anything runs for long.
- **The gate is fixed in code.** A task at or above the project's approval level always
  pauses. No setting, answer or design can skip it. Design can raise risk, never lower it.
- **Critical-risk tasks** still use the same gate here. The plan says they also need the
  requirements approved and a two-step confirm on deploy. Those come with the deploy stage.

## Not in this stage

- No LLM analyst or architect, and no model router (`get_model()` is still a stage 0 gap).
- No file list in the design. The code phase, stage 4, fills it in.
- Paused plans do not survive a restart, as above.

## Next

Stage 4 is Code: a researcher, parallel coders, a tester, and a fixer loop, each in a
sandbox on a branch. Tell me what to try here first, or say go.
