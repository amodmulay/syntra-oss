# GitHub Issues connector (pull, with an approval inbox)

The factory can read open GitHub issues. It asks GitHub for them, so it needs no webhook and no
inbound network access. Issues do not go straight into the workflow. Each one waits in the project's
**issue inbox** until a person approves it. Only an approved issue becomes a task.

This is the polling counterpart of the webhook at `POST /webhooks/github/{project_id}` (stage 1).
The webhook still creates tasks directly; the connector does not.

## Set it up

1. Give the project a repo and labels, either when you create it:

   ```
   POST /projects  {"id": "my-service", "name": "My service", "github_repo": "my-org/my-service", "github_labels": ["factory"]}
   ```

   or by hand in `projects/<id>/project.yaml`:

   ```yaml
   github:
     repo: my-org/my-service
     labels: [factory]
   ```

   `github_labels` is optional and defaults to `["factory"]`. The repo must look like `owner/name`
   (letters, digits, `_`, `.`, `-`). Neither segment may be `.` or `..`, so `../user` and `owner/..` are refused.
   A label cannot contain a comma. A bad repo or label is refused with `422`.

2. Set a token, if you need one (see below). Put it in the environment, never in a file:

   - `GITHUB_TOKEN_<PROJECT>` for one project, where `<PROJECT>` is the project id in upper case with
     dashes turned into underscores (`my-service` becomes `GITHUB_TOKEN_MY_SERVICE`).
   - `GITHUB_TOKEN` for every project that has no token of its own.

   Prefer a token per project (`GITHUB_TOKEN_<PROJECT>`). A shared `GITHUB_TOKEN` lets any project point at any
   repo that token can read, because each project chooses its own repo.

   A token needs read access to the repo's issues. A fine-grained token with "Issues: read" is enough.

3. Check it: `GET /projects/<id>/connectors` returns `"github": {"configured", "repo", "labels",
   "token_present", "last_sync", "last_error", "inbox": {"pending", "approved", "rejected", "stuck"},
   "ingested_total"}`. `token_present` says only yes or no; the token itself is never returned.
   `approved` and `ingested_total` count only approved items that have a task (`task_id` set).
   `stuck` counts approved items with no task yet (see "Stuck approvals" below).

4. Read issues now with `POST /projects/<id>/connectors/github/sync`. The reply has `fetched` (how many
   issues GitHub returned) and `new_in_inbox` (how many were new). The factory room (Projects view) has a
   GitHub connector panel with a "Sync now" button for each project.

## The approval inbox

Each new labelled issue is stored as a **pending** item. Nothing else happens to it until a person decides:

- `GET /projects/<id>/connectors/github/inbox?status=pending|approved|rejected|all` lists items. The
  default is `pending`.
- `POST /projects/<id>/connectors/github/inbox/<item_id>/approve` with an optional `{"comment": "..."}`
  creates **one** task from the issue. The task has source `github`, the issue title, and the issue body.
  If a comment is given (at most 2000 characters), it is added after the issue body, inside a delimiter:

  ```
  --- reviewer-note <token> ---
  <comment>
  --- end reviewer-note <token> ---
  ```

  The issue text cannot forge a note. A line of the issue that starts `Reviewer note:` is rewritten to
  `Issue text: reviewer note:`, and the words `reviewer-note` in the issue are rewritten too, so the issue
  can never contain a delimiter line of its own. The token is a hash of the item, the issue body and the
  comment. It pairs the start and end lines and keeps a retry identical; it is not a secret. The task then
  goes through intake like any other task: screening, risk scoring and
  duplicate checks all still apply. Approving changes no risk tier and skips no later gate. A duplicate
  of an existing task is not created again; the item is marked approved and points at the existing task.
- `POST /projects/<id>/connectors/github/inbox/<item_id>/reject` with an optional `{"comment": "..."}`
  marks the item rejected. No task is created, and the comment is kept on the item.

A decision is final. Approving or rejecting an item that is not pending returns `409`, and an unknown
item returns `404`. Two approvals at the same time cannot both create a task: only one decision can move
an item out of pending. The one exception is a stuck approval, below.

**Stuck approvals.** If the factory stops after an item is approved but before its task is saved (a crash,
or a failed save), the item is left approved with no `task_id`. It is shown as `stuck` in the connector
status and in the factory room, which lists it with an "Approve (retry)" button. Once it is five minutes
old it can be approved again. The retry goes through intake's duplicate check, so it returns the task
that was already made and does not make a second one. The retry must send the same note the item was
approved with, or no note (then the stored note is kept). A different note returns `409`, because it would
make a different task body. A stuck item younger than five minutes returns `409` and says when to retry.
A stuck item cannot be rejected either; it returns `409`. If intake itself fails, the item goes back to
pending, so nothing is left stuck.

An issue is stored once, whatever its status. Later syncs do not add it again, and editing it on GitHub
does not create a new item. A rejected issue stays rejected.

The factory room's "Issue inbox" panel lists pending items with an optional note box and Approve and
Reject buttons. It also shows the counts of pending, approved, rejected and stuck items, and lists any stuck
approvals above the pending ones with an "Approve (retry)" button.

Only approved items reach the pipeline. The automatic pass never approves anything.

## The label gate, and why

Anyone can open an issue on a public repo. So an issue is read only if it carries **all** of the
project's labels. Pull requests are skipped. The gate is checked twice: the request asks GitHub for the
labels, and each returned issue is checked again before it is stored. Label names are compared without
regard to case.

Choose a label that only maintainers or trusted triage people apply. The label decides which issues are
read at all. The approval step decides which of those become work.

**Several labels (AND).** With `labels: [factory, ai]` an issue is read only if it carries both `factory`
and `ai`. An issue with only one of them is skipped. This is GitHub's own `labels` filter (it matches every
label), and the local check uses the same rule, so the two always agree. A label cannot contain a comma,
because the filter is comma separated. Fewer labels read more issues; use one label to read the most.

## Automatic reading

- Each pipeline pass reads a configured project's issues, at most once a minute. The pass only fills the
  inbox. A failed read is logged as a `connector_error` event and never stops the pass.
- A manual sync ignores the minute, and it does not create tasks either.
- The last successful sync, the last error and the inbox counts are reported by `status`.

## What it does not do

- It is **read-only** toward GitHub. It never comments on, labels, assigns, closes or edits an issue or a
  pull request. No code path writes to GitHub. The approval comment and the rejection comment stay inside
  the factory.
- It does not receive events. A new issue appears in the inbox on the next sync, not the moment it is opened.
- It reads only the first page: the 50 most recently updated open issues that match. An old labelled
  issue that falls off that page is not seen until it is updated again.
- It does not close the loop: a finished task does not change the issue on GitHub.
- Tokens are never logged, stored in a file, returned by the API or put in an error message. Error
  messages give the HTTP status and a short reason, and nothing from the response body.
- Issue text is data. Intake flags injection-looking text and raises the task to at least `high` risk, so a
  person sees it before anything moves. An approval does not switch those checks off.

## Rate limits and failures

- Without a token GitHub allows 60 requests an hour per IP address. Reading once a minute uses that whole
  allowance for one project. Set a token for any project that reads from GitHub.
- With a token the limit is much higher (5,000 an hour for a user token).
- A failed read (401, 403, 404, 429, a timeout or no network) is recorded as `last_error` and logged as a
  `connector_error` event. The next automatic attempt waits the usual minute, so a broken token is not
  retried on every pass.
- `POST .../sync` answers `422` if the project has no GitHub config, `409` while a pipeline pass is
  running, and `502` with the safe message if GitHub refused the request or could not be reached.

## Not done yet

- Writing back to GitHub: comments, labels or status on the issue. This is outward-facing and a separate decision.
- Pagination beyond the first 50 issues, and `since`-based incremental reads.
- Pull requests, discussions, and any other GitHub object.
- A GitHub App install flow. Tokens are read from the environment only.
- Storing the token anywhere but the environment.
