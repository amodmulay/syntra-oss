# Stage 0: skeleton and hello graph

Version `v0.0.1`. Goal: a working, tested shape that every later stage grows from.
Nothing here calls an LLM yet, so it costs nothing to run.

## What was built, and why

### 1. Git repository at `D:\repo`, project in `D:\repo\ai-factory`
Git records every change, so each stage can be a tag you can return to. The
project lives in its own folder, `ai-factory`, inside the repo, so other things can sit
beside it later. The other folders in `D:\repo` were **not** added. Only the files this
stage creates are committed.

### 2. Python project (`pyproject.toml`)
One file describes the project: its name, its version, its dependencies and the
`factory` command. The Python version is pinned to 3.12 or later. LangGraph is
pinned to the exact version the plan chose (`1.3.3`) so that results don't drift.

### 3. Multi-project config (`projects/`)
Every project is one folder with one `project.yaml`. The loader in
`factory/config.py` reads them all and checks them against a schema
(a pydantic model). A typo such as a wrong risk tier fails at start-up, not in the middle
of a run. Two demo projects exist so that isolation is tested from day one.

### 4. Hello LangGraph graph (`factory/graph.py`)
LangGraph models work as a graph:

- **State**: a typed dictionary shared by all nodes (`HelloState`).
- **Node**: a plain function that reads state and returns only the fields it changes.
- **Edges**: which node runs next (`START` to `greet` to `END`).

Stage 0 has one node. Later stages turn each phase of the lifecycle into a subgraph
of this same shape. The `thread_id` is prefixed with the project id now, so a later
checkpoint can never mix two projects.

### 5. FastAPI app (`factory/api.py`)
FastAPI turns Python functions into web routes and creates the interactive `/docs`
page for you. It is the front door the later intake webhooks and the control room
will use.

### 6. One-command start (`factory/cli.py`)
`factory` starts the server with `uvicorn`. Nothing needs to be memorised.

## How to explore it

1. Start it:
   ```powershell
   cd D:\repo\ai-factory
   .\.venv\Scripts\Activate.ps1
   factory
   ```
2. Open http://127.0.0.1:8000/docs.
3. Try `GET /projects`. You should see `demo-alpha` and `demo-beta`.
4. Try `POST /projects/demo-alpha/hello`. The response names only Demo Alpha.
5. Open `projects/demo-beta/project.yaml`, change its `name`, and call `GET /projects` again
   without restarting. The change appears, because the config is re-read on each call.
6. Run `python -m pytest -q`. Six tests should pass.

## What to look at in the code

- `factory/graph.py`, function `build_hello_graph`: the whole graph in about ten lines.
- `factory/config.py`, function `load_project`: how a YAML file becomes a checked object.
- `tests/test_stage0.py`: each test states one promise the code makes.

## Deliberately left out

- No LLM calls, so no API keys are needed yet (`.env.example` lists the names for later).
- No database or checkpoints. Stage 1 adds Postgres state.
- No CI pipeline. Tests run by hand for now.

## Tooling note

The plan asks for `uv`. On this machine `uv` 0.13 could not create its cache
(`failed to open file ... CACHEDIR.TAG`), even with the sandbox turned off. Stage 0 therefore
uses a standard venv with pip (`.venv`). `pyproject.toml` is already in uv's format,
so `uv` can be switched back on later once that issue is fixed.

## Next: stage 1

Stage 1 adds the first real phase, Intake: a task arrives through the API and is
stored, normalised and risk-scored. Your feedback on this stage decides how it starts.
