# AI Factory

An open-source system that runs the software lifecycle on its own: it takes a task,
works out requirements, design and code, reviews it, opens a pull request, merges,
builds and deploys. People step in only for decisions that matter.

This repo is being built **one stage at a time**. Each stage is a version tag
(`v0.0.1`, `v0.0.2`, ...) with a doc in `docs/` that explains what was built and why.

**Current version: 0.0.2 (stage 1, Intake).** See [docs/stage-1.md](docs/stage-1.md).
Earlier stages: [docs/stage-0.md](docs/stage-0.md) (v0.0.1).

## Quick start (Windows PowerShell)

```powershell
cd D:\repo\ai-factory
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"   # first time only
factory                              # starts the API on http://127.0.0.1:8000
```

Then open http://127.0.0.1:8000/docs in a browser. That page lists every route and
lets you press **Try it out**.

Run the tests with:

```powershell
python -m pytest -q
```

## What is here

| Path | What it is |
| --- | --- |
| `projects/<name>/project.yaml` | One file per project. Two demo projects ship in stage 0. |
| `factory/config.py` | Loads and validates every project file. |
| `factory/graph.py` | A hello LangGraph graph: the smallest possible "phase". |
| `factory/api.py` | A FastAPI app that lists projects and runs the graph. |
| `factory/cli.py` | The `factory` command that starts the API. |
| `factory/intake.py` | Stage 1: the intake graph (normalise, screen, risk, dedupe, store). |
| `factory/store.py` | Stage 1: one SQLite file per project under `data/`. |
| `tests/` | Smoke tests for all of the above. |
| `docs/` | One doc per stage. |

## Rules that hold from stage 0

- Secrets never go in git. Use `.env`, which is ignored. `.env.example` lists the names.
- Each project is isolated: its own config, and graph thread ids prefixed with its id.
- Every stage ships with a doc, a runnable demo and a tag.
