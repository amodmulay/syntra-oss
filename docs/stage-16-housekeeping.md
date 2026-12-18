# Stage 16: force close, purge, and inbox dismiss

A task that is stuck, wrong, or no longer wanted needs a way out. Stage 16 adds three
things. Each one is explicit, each is refused when it would be unsafe, and each keeps the
history that matters.

- **Force close (cancel)** ends a task for good.
- **Purge** deletes a task that has ended, from the project's database and from git.
- **Inbox dismiss** clears an issue from the GitHub inbox, and keeps a tombstone so the
  issue is not pulled again.

Everything here is scoped to one project. Each project's data lives in its own database file,
its own checkpoint threads are named with its id, and its git repository is its own.

## Force close

`POST /projects/{id}/tasks/{task_id}/close` with `{"reason": "...", "by": "..."}`

- `reason` is required (1 to 500 characters, not only spaces).
- `by` is optional, up to 80 characters. **It is self-declared.** The API has no authentication, so
  `by` is a label the caller writes, not a verified identity. It is shown next to the cancellation so a
  reviewer knows who said so; nothing trusts it.

What closing does:

1. The task's `closed_status` becomes `cancelled`, with the reason, `by` and the time. One atomic
   UPDATE, so only the first close wins; a second close returns `409`.
2. Its pull requests that are still live (`open`, `awaiting_approval`, `approved`,
   `changes_requested`) become `rejected`. The review and merge code already refuses a rejected pull
   request, so a merge returns `409`. The review module itself was not changed.
3. Its worktree folder is removed, but only while no pipeline pass is running. A pass holds the pass lock,
   and a folder is never removed out from under a running step. If a pass is running, the folder is kept, and
   the answer says why (`worktree_removed: false`, `worktree_error`). Purge removes it later.
   **The branch `factory/<task_id>` is kept** in every case, so the work is never lost and can still be read in git.
4. The event log gets a `task_closed` line.

What a closed task means:

- The pipeline never runs it again. `advance`, `run_once`, and `step_task` skip it, and a playbook edit
  cannot revive it. Its view shows `current_status: "cancelled"`, `finished: true`, and a `closed` block.
- A step that is already running finishes. The walk stops at the next step boundary. The pipeline
  re-reads the task before each step it starts, so a close made during a step takes effect there.
- A pull request whose merge is already running when the close lands is not undone: the merge's own
  final write sets it `merged`. The close applies to every later step.
- The API accepts a close on any task that is not already cancelled, finished ones included. The factory
  room offers Close only on rows that have not ended.
- The task routes answer `409` with `task is cancelled`: plan, answers, decision, code, code/generate,
  code/fix, pr, and step. A pull request route of a cancelled task answers `409` too. So does one whose task row is gone (a purged
task's leftover pull request counts as cancelled, never as open).
- The close answer is built from the close's own data, so a purge that lands while it runs does not turn it into a `404`.
- Resubmitting the same request from REST or chat creates a **new** task. The duplicate check ignores cancelled tasks for those sources.
- A **redelivered GitHub webhook or Slack event** is the same event again. It matches its cancelled task and answers with
  that task and `duplicate: true`, so no second task is made. The GitHub inbox approves with the `github` source, so an
  approval matches a cancelled task the same way.
- Review and merge re-check the cancel. A cancel that lands during a review's checks leaves the pull request `rejected`:
  the review's write is conditional on the task still being open, so it is skipped. A merge checks again just before it
  runs `git merge`, and refuses a cancelled task. A cancel that lands during the `git merge` itself cannot be undone:
  the merge then records `merged`, as it always did.
- **A cancelled task cannot be reopened** (version 1).

## Purge

`POST /projects/{id}/tasks/{task_id}/purge` with `{"confirm": "<task_id>"}`

The request is refused unless all of these hold:

- `confirm` equals the task id exactly. Otherwise the answer is `422`. The check is on the server.
- The task has ended: it is cancelled, it is finished, or one of its steps is `failed` or `stopped`.
  Otherwise the answer is `409` with `force close it first`.
- No pipeline pass is running. The purge takes the pass lock without waiting; if a pass holds it, the
  answer is `409`.

What is deleted, in one transaction in the project's database:

- the task row and its stage rows;
- its pull request rows (and any `review_runs` rows for the task, if that table exists);
- the two LangGraph checkpoint threads named exactly `{project}:plan:{task}` and `{project}:code:{task}`.
  No other thread is named, so another project's thread with the same task id is never touched.

What is changed, not deleted:

- `observations` keep their text; their `task_id` is cleared.
- Inbox rows that made the task become `dismissed` tombstones, with the title, body and labels scrubbed,
  so the issue is not pulled again (see below).

Git, after the database transaction:

- the worktree folder is removed;
- the **local** branch `factory/<task_id>` is deleted in `data/repos/<project>`, and only when the id is
  twelve lowercase hex characters. No remote ref is deleted, and `data/remotes` is never changed.

The response lists the counts: rows deleted, rows changed, checkpoint threads deleted, whether the
worktree and branch were removed, and any git error. The event log gets a `task_purged` line with the
counts.

**Purge does not clear the event log.** The event log is an in-memory buffer of the last 500 events and is never written to
disk. A purged task's title (and a cancel's reason) stays in its older `run_started` and `task_closed` lines until those
lines roll off the buffer, and a restart clears it.

### What purge keeps, and why

- **`llm_usage` rows are kept.** They are the record of what each model call cost. Deleting a task
  must not make the cost history smaller or change the totals. A purged task's usage stays in the ledger
  under its old id. (The usage views do not yet label it `(purged)`.)
- **Remote branches are kept.** A purge is local. The bare remote under `data/remotes` may still hold
  `factory/<task_id>`. This is deliberate: a purge never deletes anything the factory has pushed.

## Inbox: dismiss, tombstones, forget

The GitHub inbox (see [connector-github.md](connector-github.md)) gets a fourth decision, **dismiss**.
It is for clearing the list. It does not approve, and it does not create a task.

- `POST .../connectors/github/inbox/{item_id}/dismiss` clears one pending, rejected, or **stuck** item.
  A stuck item is an approval with no task that is older than the stale threshold (five minutes), the
  same rule an approval retry uses. The two cannot race: both use one conditional UPDATE.
- `POST .../connectors/github/inbox/dismiss` with `{"status": "rejected" | "stuck", "confirm": "<n>"}`
  clears every item of that kind. `confirm` must equal the number of rows the request would change,
  computed on the server in the same transaction. A mismatch is `422` and changes nothing.
- `DELETE .../connectors/github/inbox/{item_id}?confirm=<external id>` forgets a **dismissed** row, so
  the next sync can pull the issue again. The external id (for example `acme/app#12`) must match.

A dismissed row is a **tombstone**. It keeps the external id, so a sync sees the issue as already known
and does not add it again, but its title, body and labels are removed. It can be forgotten only on
purpose. An approved item whose task is still open is refused (`409`, "close that task instead"). Once that task is cancelled,
the item can be dismissed too. So a
task is always cancelled or purged, never silently orphaned.

## The factory room

- **Pipeline**: each row has **Step** (not on cancelled rows), **Close task** (on rows that have not
  ended), and **Purge** (on rows that have ended). Close asks for confirmation and a reason. Purge asks
  you to type the task id. A row shows a `cancelled` pill and a `stale` pill.
  - `stale` means a step is marked `running` but no pass is running. It was left behind, for example by a
    crash. Stale is a display flag only. The next pass re-runs the step, as it always has.
- **Issue inbox**: each pending, rejected, and stuck row has **Dismiss**. **Clear rejected** and **Clear
  stuck** dismiss every such item in each project, after a confirmation with the count. A collapsed
  **Dismissed** list shows the tombstones, each with **Forget**. Server errors appear inline.

## API summary

| Route | What it does |
|---|---|
| `POST /projects/{id}/tasks/{task_id}/close` | Cancel the task. `{reason, by?}`. `409` if already cancelled. |
| `POST /projects/{id}/tasks/{task_id}/purge` | Delete an ended task. `{confirm}`. `422` on a wrong id, `409` if not ended or a pass is running. |
| `POST /projects/{id}/connectors/github/inbox/{item}/dismiss` | Dismiss one pending, rejected, or stale stuck item, or an approval whose task is cancelled. `409` for an approval whose task is still open. |
| `POST /projects/{id}/connectors/github/inbox/dismiss` | Dismiss all rejected or all stuck. `{status, confirm: count}`. `422` on a wrong count. |
| `DELETE /projects/{id}/connectors/github/inbox/{item}?confirm=<external id>` | Forget a dismissed row. `422` on a wrong id, `409` if the row is not dismissed. |

All routes answer `404` for an unknown project, task, or item.

## Tests

`tests/test_review_race.py` covers a cancel that lands inside a review or a merge, and `tests/test_webhook_redelivery.py`
covers redelivered webhooks and Slack events after a cancel (REST still makes a new task). `tests/test_housekeeping.py`
covers: cancel stops `advance`, `run_once` and `step_task`; a close during
a step stops the walk at the next step; an approved pull request becomes rejected and its merge is `409`;
the worktree is removed and the branch kept; a playbook edit does not revive a cancelled task; the task
routes answer `409`; a resubmitted request is a new task. Purge is refused for an unended task, for a
wrong or missing `confirm`, and while a pass runs. It deletes the rows and the two threads, leaves another
project's thread alone, keeps `llm_usage`, deletes only the local branch (the remote's refs are compared
before and after), and leaves another project's tasks alone. The inbox tests cover dismissed items not
being re-added, forget, the stuck-row race, bulk counts, and the page's controls.

## Not done

- No reopen. A cancelled task stays cancelled.
- No authentication, so `by` is self-declared, as above.
- No undo for purge. The local branch is deleted; the bare remote keeps its copy.
- A close does not stop a step that is already running, and the worktree is not removed while one runs.
- A narrow race remains. The task routes `/code`, `/code/generate` and `/code/fix` do not take the pass lock.
  One that passed the open-task check just before a close can still write into the worktree after the close
  removed it. Such a write is recorded on the task's branch or fails, and the task stays cancelled. Closing
  these routes against the lock would change their existing behavior, so it is left for a later stage.
- The usage views do not mark purged tasks as `(purged)` yet.
