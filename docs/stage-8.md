# Stage 8: Control room v2

Version `v0.0.9`. Goal: one page shows the whole factory, live. Pick a project, and watch
its tasks, pull requests, deployments, environment and observations change as work moves.

Open http://127.0.0.1:8000/control-room.

## What is on the page

- **Project picker.** Every project in `projects/`. The panels show the chosen project only.
- **Intake graph.** Drawn from the real code, as in stage 2.
- **Tasks.** The newest twenty, with source and risk.
- **Pull requests.** Number, branch and status (`approved`, `awaiting_approval`,
  `changes_requested`, `merged`, ...).
- **Environments and deployments.** What is live in staging, and the last ten deployments.
- **Observations.** The last twelve probe results and feedback items.
- **Live events.** Every state change, as it happens, over Server-Sent Events.

Panels refresh when an event for the chosen project arrives. The page does not poll.

## Try it

1. Start the factory and open the control room.
2. Create a task on `demo-alpha` with a full sentence of body, then plan it, code it,
   open a PR, and merge it (stages 3 to 5). Watch each step in the live events, and the
   PR panel change status.
3. Deploy (`POST /projects/demo-alpha/deployments`). The environment panel shows the live
   release, and the deployment appears in the table.
4. Probe the live release after changing a file in it. A failed probe shows in the
   observations panel, and a new task appears in the tasks panel.

Run `python -m pytest -q`. One hundred and sixteen tests should pass.

## What changed in the code

- Every route that changes state publishes an event: `plan`, `code`, `review`, `deploy`,
  `observe`. The event carries the new status and the release or PR number.
- `factory/api.py`, `_ev`: the one place that publishes. A route calls it on its result,
  and the result is returned unchanged.
- Review events are filed under the PR (`pr-<number>`), not the task, so a PR's history
  reads in one place.

## Decisions made in this stage

- **Refresh on event, not on a timer.** A panel reloads when something happens, so a quiet
  factory costs nothing. A short debounce stops a burst of events from causing a burst of
  requests.
- **One HTML file, plain JavaScript.** The same choice as stage 2. A framework would need a
  build step, and this page does not yet need one.
- **Events are still in memory.** The control room shows what happened since the server
  started. The panels themselves come from SQLite, so they survive a restart. Persisting
  the event log is a small follow-up when it is needed.

## Not in this stage

- No editing from the page. Every action still goes through the API.
- No authentication. The server listens on 127.0.0.1 only.
- The event log keeps the last 500 events.

## Next

Stage 9 is evals: a fixed set of cases for the parts that decide things (intake risk,
injection screening, the path rules, the review checks), scored and tracked against
each version.
