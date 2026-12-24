# Stage 17: GitHub Issues autopilot (partial)

Label an issue `factory:ready` and the factory runs it through the project's playbook without a person
approving the issue first. It is **off by default** and does not loosen any gate.

## What it does

1. **Trigger.** A GitHub Actions workflow ([template](templates/factory-autopilot.yml)) fires when an issue is
   labelled `factory:ready` and calls `POST /projects/<id>/autopilot/trigger` with the issue number, signed with
   the project's webhook secret. The factory also checks every minute during a pipeline pass, so the workflow is
   optional: use it for speed, or skip it when the factory is not reachable from GitHub. A hosted runner cannot
   reach a factory on localhost; use `runs-on: self-hosted`.
2. **Promotion.** The factory reads the open issues that carry the ready label. For each one it asks GitHub
   *who applied the label* (the issue events API, newest event wins, fail closed on any error). Only a login on
   `allowed_labelers` is approved. An empty list means nobody. Approval goes through the normal inbox
   approval, so intake screening, risk scoring and duplicate checks all still run. A second trigger for the same
   issue does nothing. An issue that was already pending is refreshed first, so edits and later labelling are seen.
3. **The run.** The task goes through the playbook as usual. Autopilot **never** approves a plan, a pull request
   or a deploy that is waiting for a person; those stay `waiting_human`.
4. **Guardrails in code.** After the code step and again before the merge, the factory looks at the real commit.
   A path matching `protected_paths` (default: `.github`, `.env*`, anything with `secret`, `credential` or `auth`
   in the path, keys, Docker files, `vercel.json`, `pyproject.toml`) or more than `max_files` files stops the task for
   a person, whatever its risk tier. At most `max_open_tasks` autopilot tasks are open at once. The token budget is
   the project's existing `token_budget_per_task`.
5. **Status on the issue.** With a write token the factory moves one status label and posts one fixed comment
   when the state changes: `factory:running`, `factory:needs-human`, `factory:local-done`. Comments are fixed
   sentences; no agent or issue text is ever posted. A failed write is logged and never stops the pipeline.

## Set it up

```
PATCH /projects/<id>/github
{"autopilot": {"enabled": true, "allowed_labelers": ["your-login"]}}
```

Other fields: `ready_label`, `protected_paths`, `max_files`, `max_open_tasks`, `write_back`. Set
`GITHUB_TOKEN_<PROJECT>` (read) so the factory can read issues and events, and `GITHUB_WRITE_TOKEN_<PROJECT>` for
the status labels and comments (Issues: write). Labels are created by GitHub on first use. Everything is in the
event log as `autopilot_decision` and `autopilot_error`.

## What is not built yet (read this)

- **No real pull request.** The factory's workspace is still local (stage 15 phases B and C). It does not clone
  the repo, push, open a PR with "Closes #N", wait for CI or merge on GitHub. So the end state is
  `factory:local-done`, and the issue stays open. **`factory:done` is never set**, because nothing reached GitHub.
- No comment trigger, no per-run time limit, and no GitHub App token yet (a personal or fine-grained token
  per project is used). These follow once the GitHub output exists.
- Langfuse tracing is not linked from the issue yet.

## Lesson: why the label is not enough

Anyone with triage rights, and on some repos anyone, can apply a label. The label says *what* to run; the
allowlist, checked against GitHub's own event record, says *who may start it*. Keeping that check in code, and
keeping the approval gates for plans, PRs and deploys out of reach of the autopilot, is what makes autonomy safe.
