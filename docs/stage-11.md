# Stage 11: Docker sandbox

Version `v0.0.12`. Goal: code that the factory runs (the tests, and later the
model-written code) runs in a container with no network, a read-only filesystem, no
root, and no host secrets. The process sandbox from `v0.0.5.1` is still available, but it
must be chosen on purpose.

## What runs where

```
worktree --copy (no .git)--> data/sandbox/<id>/work
                                 |
             docker run --rm --network none --read-only --cap-drop ALL
                 --security-opt no-new-privileges --memory 512m --cpus 1 --pids-limit 128
                 -v <copy>:/work:ro  -w /work  syntra-oss-sandbox:1  python -m pytest
                                 |
             pass / fail / timeout (container killed) -> copy deleted
```

The image is `docker/sandbox/Dockerfile`: `python:3.12-slim` with pytest pinned to 8.3.5,
running as `nobody` (uid 65534). Build it once:

```powershell
docker build -t syntra-oss-sandbox:1 docker\sandbox
```

## Modes

| `FACTORY_SANDBOX` | What it is | When it is used |
| --- | --- | --- |
| `docker` (default) | The container above | Always, unless you choose otherwise |
| `process` | `python -I` on a copy, a clean environment, a time limit. **Not a security boundary.** | Only when you decide Docker is not available |

If Docker is not running, a `docker` run is **refused**. The factory never quietly falls
back to the weaker mode. A refused run leaves its task waiting.

## Try it

1. Docker Desktop running, and the image built as above.
2. `python -m pytest -q`: 132 tests pass, all of them running through the container.
3. Look for yourself: the tests in `tests/test_docker_sandbox.py` check that the code runs
   as uid 65534, that there is no network, that the root filesystem and the mounted code
   are read-only, and that host secrets are not passed in.
4. Stop Docker Desktop and run `python -m pytest -q tests/test_docker_sandbox.py`. The
   Docker tests are skipped, and the one that checks the refusal still passes.

## Decisions made in this stage

- **Mount the copy, read-only.** The worktree is copied first, so the container never sees
  `.git` and never writes to the task's branch.
- **No host environment.** `docker run` gets no `-e` flags and no host variables, so
  `ANTHROPIC_API_KEY` and the webhook secrets cannot reach submitted code.
- **Refuse, do not downgrade.** If Docker is down, the factory waits. A process run is never
  used as a silent fallback.
- **Time limit kills the container.** `docker kill` stops a hung test, so a timeout cannot
  leave a container running.
- **Pinned pytest.** The same test run gives the same result on any machine.

## Not in this stage

- No network access for the model. Model calls happen outside the sandbox, in the agent
  runtime (stage 12). The sandbox only runs tests.
- No GPU, no per-project images. One image is enough for the demo projects.
- Image vulnerability scanning is not done.

## Next

Stage 12 is the agent runtime: a LangGraph loop that calls the model through the router,
calls tools (files, git, tests in this sandbox), and stops when a step or token budget is
reached.
