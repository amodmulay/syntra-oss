# Stage 5: Review, pull requests and merge

Version `v0.0.6`. Goal: committed code becomes a reviewed pull request, and a merge lands
it on `main`. This stage runs against a **local bare remote** only. Nothing is pushed to a
real host, and the code refuses any remote that points outside the data folder.

Also in this version: the model routing switch (`get_model()`, the stage 0 gap). The
factory can now say which model a tier would use. Nothing calls a model yet.

## The flow

```
committed task --open_pr--> push branch to local remote, record PR, review
                               |
                 review re-checks the branch:
                   size limit (10 files, 500 lines)
                   paths allowed (same rules as stage 4)
                   tests pass again, in the sandbox
                               |
           failed ------------> changes_requested   (a new change is needed)
           passed, low risk -> approved
           passed, high risk -> awaiting_approval --decide--> approved | rejected
                                                         |
                                                 merge (only approved, only the reviewed commit)
                                                         |
                                  merge into main, push main  -> merged
                                  (a conflict is aborted      -> conflict)
```

## Try it

1. Create a task on `demo-alpha` with a full sentence of body, plan it, and send the
   two files `polite.py` and `test_polite.py` as code. See `docs/stage-4.md`.
2. Open a PR: `POST /projects/demo-alpha/tasks/{id}/pr`. The status is `approved`, and
   `review.checks` lists size, paths and tests.
3. Merge: `POST /projects/demo-alpha/prs/{number}/merge`. The status is `merged`, and
   `data\repos\demo-alpha` has `polite.py` on `main`.
4. Look at the remote: `data\remotes\demo-alpha.git` is a bare repository with the same `main`.
5. Try a high-risk task, such as one titled "Change login flow". Its PR waits in
   `awaiting_approval`. Merge is refused with 409 until `POST .../decision` with `approve`.
6. Check the model routing: `GET /llm`. With no provider set, every tier reports `none`.

Run `python -m pytest -q`. Ninety-two tests should pass.

## What to look at in the code

- `factory/review.py`, `ensure_remote`: creates the bare remote, and refuses an `origin` that
  points anywhere else.
- `factory/review.py`, `review`: the three checks, and the status they lead to.
- `factory/review.py`, `merge`: merges only the commit that was reviewed. If the branch
  moved after review, the merge is refused. A conflict is aborted and recorded.
- `factory/llm.py`, `get_model`: the one config switch. Keys are checked for presence only.
- `tests/test_review.py`, `tests/test_llm.py`: the rules above, each with a test.

## Decisions made in this stage

- **A local bare remote, not GitHub.** A real remote needs credentials and a person's
  approval, and the coordinator asked for no real pushes. The code path to GitHub is the
  same `git push`, so it can be pointed at a real remote later, by a person.
- **Review is a state machine, not a LangGraph graph.** The state lives in SQLite
  (`pull_requests`), so it survives a restart. The plan's review subgraph, with LLM
  reviewers, comes when models are wired in.
- **The merge checks the reviewed commit.** A branch that moved after review cannot merge.
- **Keys come from the environment only.** `GET /llm` reports whether a key is present.
  The test suite checks the key value never appears in a response.
- **Ollama is checked over HTTP, with a 0.5 second timeout.** If it is not running, the
  route says so, rather than failing later.

## Not in this stage

- No real remote, no GitHub pull requests, no CI on the PR.
- No LLM reviewer. The review is deterministic.
- No model is called. `get_model()` only chooses.
- Changes requested by review are not re-coded automatically. A person starts a new change.

## Next

Stage 6 is build and deploy: build the merged code, deploy it to a local environment,
and roll back if a smoke check fails. Tell me what to try here first, or say go.
