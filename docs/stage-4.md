# Stage 4: Code, tests and fixes in a worktree

Version `v0.0.5`. Goal: an approved plan turns into committed code. Each task gets its own
git branch and worktree. Changes are applied in parallel, tests run, and the commit only
happens when they pass. A failing change goes to a person to fix, and after three failed
attempts the task escalates.

**Read this first:** tests run in a process sandbox (`factory/sandbox.py`), not directly.
Since `v0.0.5.1` the sandbox copies the worktree, runs pytest with a clean environment and a
60-second limit, and deletes the copy afterwards. It is **not** a security boundary: the
code still runs as your user, with your file and network access. Docker is the real
boundary and is planned, but the Docker daemon is not running on this machine yet.

## The flow

```
prepare -> coder x N (parallel) -> test -> commit            tests pass
                                     \-> fixer (pauses) -> coder x N -> test ...
                                      \-> escalate            after 3 failed runs
```

| Status | Meaning | What to send next |
| --- | --- | --- |
| `committed` | Tests passed. The branch has the commit. | nothing |
| `needs_fix` | Tests failed. `pending.test_output` shows why. | `POST .../code/fix` with new changes |
| `escalated` | Three runs failed. A person takes over. | nothing (the branch keeps the work) |

Start code with `POST /projects/{id}/tasks/{task_id}/code` and a body of
`{"changes": [{"path": "polite.py", "content": "..."}]}`. The plan must be `ready` or
`approved`, or the call is refused with 409.

## Try it

1. Create and plan a task on `demo-alpha`, using a full sentence of body text, so the plan is `ready`.
2. Send a change that does not pass. The demo repo's test expects `Hello, Ada!`:
   `{"changes": [{"path": "greeting.py", "content": "def greet(name):\n    return f\"Hi {name}\"\n"}]}`.
   The status is `needs_fix`, and `pending.test_output` shows the failing assertion.
3. Send a fix through `POST .../code/fix`. The status becomes `committed`.
4. Look at the result on disk:
   - the project repo: `data\repos\demo-alpha` (with the default data folder).
   - the task's worktree: `data\worktrees\demo-alpha\<task-id>`.
   - the branch: `factory/<task-id>`, with the commit.
5. Send three failing runs in a row. The status becomes `escalated`.

Run `python -m pytest -q`. Sixty-three tests should pass.

## What to look at in the code

- `factory/code_phase.py`, `fan_out`: `Send` gives each change its own `coder` run. The
  runs happen in parallel, and each one sees only its own change.
- `factory/code_phase.py`, `after_test`: the loop ends at `MAX_ATTEMPTS` (3). Nothing
  else can keep it going.
- `factory/workspace.py`, `check_relative`: the path rules. Absolute paths, drive letters,
  `..` and `.git` are all refused. The API checks them before the graph runs, and the
  writer checks again.
- `factory/workspace.py`, `commit_all`: a change that does nothing new commits nothing,
  and the task still reports `committed`.

## Decisions made in this stage

- **Git worktrees, one per task.** Each task has its own branch, so two tasks never
  share files, and a failed task leaves its branch for a person to look at.
- **Demo repos per project, under `data/repos/`.** Each project's code is kept apart,
  the same as its SQLite data.
- **The coder is not a model yet.** The changes come from whoever calls the API. The
  graph, the fan-out, the test gate and the fix limit do not change when an LLM coder
  is added.

## Bugs found while testing

- On Windows, `Path("/etc/passwd").is_absolute()` returns `False`. The path check now
  refuses roots and drives under both Windows and POSIX rules. The test suite covers it.
- A change identical to the file already in the repo made `git commit` fail. It now
  commits nothing and reports `committed`.

## Not in this stage

- No Docker sandbox yet, no network limits, no CPU or memory limits (see the hardening section).
- No LLM coder, researcher or fixer. The fixer waits for a person.
- Nothing is pushed anywhere. Pull requests come in stage 5.

## Next

Stage 5 is review, pull requests and merge, which needs a remote. Tell me what to try
here first, or say go.

## Hardening, v0.0.5.1

Done before any model-written code runs, as the coordinator asked.

- **Process sandbox** (`factory/sandbox.py`). Tests run on a copy of the worktree, without
  `.git`, with `python -I`, a clean environment (`WEBHOOK_SECRET_*`, `ANTHROPIC_API_KEY` and
  other variables are stripped), HOME and TEMP inside the copy, and a 60-second limit.
  The copy is deleted afterwards. Tests cover secrets, timeouts, the copy being removed,
  and `.git` not being copied.
- **Persistent checkpoints** (`factory/checkpoints.py`). Paused plans and fixes are stored
  in `data/checkpoints.sqlite3` with `langgraph-checkpoint-sqlite`, so a restart keeps
  them. Tests restart the caches and resume a paused plan and a paused fix.
- **The old unsandboxed runner is removed** from `factory/workspace.py`.

Try it: start a plan that waits for answers, stop the server, start it again, and send
the answers. The plan still resumes.

Run `python -m pytest -q`. Seventy-three tests should pass.
