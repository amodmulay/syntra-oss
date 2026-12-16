# Stage 10: The showcase

Version `v0.0.11`. Goal: one command shows the whole factory, from a task to an observed
release, with every step checked.

```powershell
python -m factory.showcase
```

It runs against a temporary data folder, so your real data is not touched. It uses the
same HTTP routes a person would use, and it exits with status 1 if any step gives an
unexpected result.

## What it shows

```mermaid
flowchart LR
  A[Intake: risk tier] --> B[Plan: ready]
  B --> C[Code: committed in a worktree]
  C --> D[Review: PR approved]
  D --> E[Merge: main, pushed to local remote]
  E --> F[Deploy: staging, smoke test]
  F --> G[Probe: ok]
  G --> H[Change the live release]
  H --> I[Probe: failed -> observe task]
  I --> J[Feedback -> feedback task]
```

Expected output, condensed:

```
 1. Intake: create the task                    risk tier low, needs a human: False
 2. Plan: requirements and design              ready
 3. Code: two files, tests in the sandbox      committed
 4. Review: open a pull request                approved
 5. Merge: into main, pushed to the local remote merged
 6. Deploy: staging, smoke test passed         deployed
 7. Observe: probe the live release            ok
 8. Observe: change the live release, probe again failed
 9. Feedback: a person's report
showcase ok
```

## Every stage, in one place

| Tag | Stage | What it adds | Doc |
| --- | --- | --- | --- |
| `v0.0.1` | 0 Skeleton | Project registry, hello graph, the uv-free venv setup | `docs/stage-0.md` |
| `v0.0.2` | 1 Intake | Task schema, dedupe, risk scoring, injection flags, GitHub and Slack webhooks, agent specs | `docs/stage-1.md` |
| `v0.0.3` | 2 Control room v1 | Intake graph drawn from code, live events over SSE | `docs/stage-2.md` |
| `v0.0.4` | 3 Requirements and design | Plan graph with pauses, rescoring, human gates | `docs/stage-3.md` |
| `v0.0.5` | 4 Code | Worktree per task, parallel coders, tests, fix limit | `docs/stage-4.md` |
| `v0.0.5.1` | Hardening | Process sandbox for tests, SQLite checkpoints | `docs/stage-4.md` |
| `v0.0.6` | 5 Review, PRs, merge | Local bare remote, review checks, merge of the reviewed commit, `get_model()` switch | `docs/stage-5.md` |
| `v0.0.7` | 6 Build and deploy | Release from main, staging pointer, smoke test, rollback | `docs/stage-6.md` |
| `v0.0.8` | 7 Observe and feedback | Integrity probes and feedback, both turned into intake tasks | `docs/stage-7.md` |
| `v0.0.9` | 8 Control room v2 | Every panel, live events for every state change | `docs/stage-8.md` |
| `v0.0.10` | 9 Evals | 22 deterministic cases, gate met, results per version | `docs/stage-9.md` |
| `v0.0.11` | 10 Showcase | This walkthrough | `docs/stage-10.md` |

## What is not finished, and why

- **No Docker sandbox.** Tests run in a process sandbox, which is not a security boundary.
  The Docker daemon is not running on this machine. The sandbox is the first thing to
  change before the factory runs code it did not write itself.
- **No model is called.** Analyst, coder, reviewer and fixer are deterministic. `get_model()`
  chooses a backend, and it is ready for Ollama or an Anthropic key, but no key is set
  and Ollama is not running here.
- **No Langfuse trace.** The plan wants one per stage. Langfuse needs Docker, so it is
  not running, and no trace is recorded.
- **No real remote, no real host.** Pull requests go to a local bare remote, and deploys
  move a local pointer. Nothing leaves this machine.
- **No production environment, no Postgres, no CI.** These are stage 0 items that need
  Docker or a real target.
- **Paused work and events.** Paused plans and fixes persist in SQLite. The live event log
  is held in memory and holds the last 500 events.

## Run it, step by step

1. `python -m factory.showcase`: the summary above.
2. `python -m pytest -q`: 122 tests.
3. `python -m factory.evals`: the score, 22 of 22.
4. Start the factory with `factory`, then open http://127.0.0.1:8000/control-room and
   use the same steps through the API at http://127.0.0.1:8000/docs.

## Decisions made in this stage

- **The showcase uses the API, not the modules.** A person reaches the factory through its
  routes, so the showcase tests those, and not an internal shortcut.
- **It runs in a temporary folder.** Running it cannot change a project's real data.
- **It fails loudly.** Any unexpected status ends the run with exit status 1.
