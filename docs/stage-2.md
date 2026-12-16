# Stage 2: Control room v1

Version `v0.0.3`. Goal: see the factory work. A read-only page draws the intake graph
from the real code and shows each run as it happens. Nothing here changes data.

## What you can see

Open http://127.0.0.1:8000/control-room while the factory runs.

- **The graph** is drawn from the compiled LangGraph (`/graphs/intake`), not drawn by
  hand. If someone adds a node in `factory/intake.py`, it appears here without any change
  to the page. A node lights up while it runs and turns green when it has finished.
- **Runs** lists each intake run: the project, the source, the title, the risk tier and
  the result (`stored`, `duplicate` or `failed`).
- **Live events** shows each event as it happens. The page uses Server-Sent Events, so
  the server pushes the events and the page does not poll.

Try it: post a task to `demo-alpha` (for example "Change login flow"). Watch the nodes
light up in order, and the run appear in the table.

## How it works

| Piece | Where | What it does |
| --- | --- | --- |
| Event log | `factory/events.py` | Holds the last 500 events in memory, with sequence numbers. |
| Intake runs | `factory/intake.py`, `intake_task` | Streams the graph with `stream_mode="updates"` and logs each node. |
| Graph view | `GET /graphs/intake` | Nodes and edges, read from the compiled graph. |
| Event list | `GET /events?after=N` | Events after a sequence number. Useful when SSE is blocked. |
| Event stream | `GET /events/stream?after=N` | Server-Sent Events. Sends a keep-alive comment every 15 seconds. |
| Page | `GET /control-room`, `factory/static/control_room.html` | One HTML file with plain JavaScript and SVG. |

## What to look at in the code

- `factory/intake.py`, `intake_task`: `stream(..., stream_mode="updates")` gives one
  event per node, which is how the page knows what ran.
- `factory/events.py`: a lock and a condition variable. `wait_for` blocks until a new
  event arrives, so the stream sends events without polling.
- `factory/api.py`, `_event_stream`: a generator. FastAPI sends each yielded line to the
  browser as it is produced.

## Decisions made in this stage

- **Plain HTML and SVG, not Next.js and React Flow.** The plan names Next.js and React
  Flow. Those need a Node build step before anything shows. A single HTML file works
  with no build, and the graph view is the same data. The move to the full control room
  is a later stage.
- **Events are in memory.** A restart clears them. Storing runs in Postgres comes with
  checkpoints, when a run must survive a restart.
- **Read-only.** Nothing in the page can change a task, start a run, or approve anything.
  Approvals come in stage 3, and they need their own careful design.

## Tests

Run `python -m pytest -q`. Forty tests should pass. The control room tests check the
graph matches the code, a run emits its nodes in order, the event list filters by
sequence, the stream sends a new event, and the page is served.

## Next

Stage 3 adds the analyst and architect, clarifying questions, and the first human gate.
That is where the graph first pauses and waits for a person. Tell me what to try here
first, or say go.
