# Control room v3

Version `v0.0.14`. The control room is the page at `/control-room`. This version rebuilds
it after feedback that the live feed showed very little, and that the layout looked poor.

## What was wrong

1. **The feed was quiet.** The page only showed events from the server's own process. The
   showcase runs in its own process, so its events never reached the page. And the page
   could not start any work, so there was nothing to watch unless someone used the API
   separately.
2. **The layout was dense and hard to scan.** Panels were plain tables, with no hierarchy,
   no navigation, and no theme.

## What changed

- **A demo run you can start from the page.** `Run a demo` calls `POST /demo/run`. The run
  creates a new task on the demo project, plans it, and codes it, all inside the server, so
  each step streams into the live feed as it happens. It never merges or deploys: the change
  stays on its own branch. `GET /demo/status` shows the steps and their results, including
  any failure. Only one run is active at a time; a second request gets `409`.
- **Live feed.** The page subscribes to `/events/stream` (Server-Sent Events). Each graph
  step lights its box in the intake graph: blue while it runs, green when done, red on
  failure. Events are colour-coded and kept to the last 200 lines.
- **Layout.** A sidebar with seven views: Live run, Board, Tasks, Pull requests,
  Environments, Observations, How it works. Summary tiles across the top. Each view is one
  focused panel rather than a grid of tables.
- **Board.** Tasks in columns by where they are now: Intake, Planned, Coded, In review,
  Merged. Each column is computed from the task's plan, its code and its pull request.
- **Theme.** A paper-toned light and dark theme, chosen before the first paint and saved
  in the browser. The palette is inspired by the syntra factory dashboard (the design
  reference Amod pointed to). No code was copied from that repository.
- **Connection state.** A dot in the sidebar shows whether the live stream is connected.

## Added in v0.0.15

The **Tasks** view now shows each task's seven pipeline stages (intake, plan, code, review, merge,
deploy, observe) and the one it is in, from `GET /projects/{id}/pipeline`. The sidebar links to the
factory room (`/factory-room`), which holds cost, models and projects. See `docs/stage-13.md`.

## What the page does not do

- It does not show anything the factory did not record. Empty states say so.
- It does not approve or merge anything. Those actions stay on the API, where they are
  checked. The demo run is the only action the page starts, and it stops before merge.
- It is not a multi-user product. It has no login. The server listens on `127.0.0.1` only.

## Try it

1. Open `http://127.0.0.1:8000/control-room` and press **Run a demo**. The graph lights up
   and the feed fills, and the run panel shows each step and its result.
2. Open **Board** to see the new task in the Coded column.
3. Press **Run a demo** again for another task. Each run needs a sandbox run (Docker must
   be running), so a run takes a few seconds.

## How it works view

The **How it works** view has a static architecture diagram (sources, approval inbox, the seven
playbook steps with their gates, and the agents, sandbox, telemetry and model routing beside
them), and an animated walkthrough of one example task. Play, Pause, Restart, Previous, Next and
the speed control drive the walkthrough. Its Approve button only moves the picture: it calls no
API. With reduced motion on, Play and speed are hidden and Previous and Next step through. The
animation stops when another view is shown. See `docs/architecture.md`.

## Known limits

- Each demo run adds one branch to the demo project's repository. They accumulate in
  `data/`; nothing removes them yet.
- The Board computes each card's stage with two calls per task, so it is fine for dozens
  of tasks and not for thousands.
- Events are in memory and the last 500 are kept. They are lost on restart, as before.
