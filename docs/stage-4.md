# Stage 4: Code, tests and fixes in a worktree

Version `v0.0.5`. Goal: an approved plan turns into committed code. Each task gets its own
git branch and worktree. Changes are applied in parallel, tests run, and the commit only
happens when they pass. A failing change goes to a person to fix, and after three failed
attempts the task escalates.

**Read this first:** the tests run the code that was submitted, directly on this machine.
There is no sandbox yet. The Docker daemon is not running here, so the sandbox the plan
calls for is not in place. Only submit code you have read. The sandbox is the next thing
to fix before the factory runs anything it did not write itself.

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
- **Tests run in a plain subprocess with a 60-second timeout.** This is the weakest
  part, as above. It is an honest gap, not a finished design.

## Bugs found while testing

- On Windows, `Path("/etc/passwd").is_absolute()` returns `False`. The path check now
  refuses roots and drives under both Windows and POSIX rules. The test suite covers it.
- A change identical to the file already in the repo made `git commit` fail. It now
  commits nothing and reports `committed`.

## Not in this stage

- No sandbox (Docker), no network limits, no CPU or memory limits.
- No LLM coder, researcher or fixer. The fixer waits for a person.
- Paused tasks live in memory, as in stage 3. A restart loses them.
- Nothing is pushed anywhere. Pull requests come in stage 5.

## Next

Stage 5 is review, pull requests and merge, which needs a remote. Tell me what to try
here first, or say go.
