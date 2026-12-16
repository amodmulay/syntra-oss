# Stage 6: Build and deploy, with rollback

Version `v0.0.7`. Goal: the code on `main` becomes a release, the release goes to a
local staging environment, and it is checked before it counts as live. A failed check
puts the previous release back.

Everything stays on this machine. The environment is a folder, not a server, and
production is not defined yet, so it is refused with 400.

## The flow

```
main head --build_release--> data/releases/<project>/<sha12>/   (git archive, compiled, manifest.json)
                                |
deploy:  point staging at the release  ->  smoke check (the release's tests, in the sandbox)
            passed  -> deployed          (previous = what was live before)
            failed  -> pointer restored  -> rolled_back (or failed, if nothing was live)
rollback:  point staging back at the previous release  -> manual_rollback
```

| Status | Meaning |
| --- | --- |
| `deployed` | The new release is live, and its smoke check passed. |
| `rolled_back` | The smoke check failed. The previous release is live again. |
| `failed` | The smoke check failed on the first deploy, so nothing is live. |
| `unchanged` | `main` has the same head as what is live. Nothing was recorded. |
| `manual_rollback` | A person pointed staging back at the previous release. |

A build that does not compile returns 422, and nothing changes.

## Try it

1. Deploy `demo-alpha`: `POST /projects/demo-alpha/deployments`. The status is `deployed`.
2. Look at it: `GET /projects/demo-alpha/environments/staging`. The `current` release is
   the first 12 characters of `main`. The release is in `data\releases\demo-alpha\<sha12>\`,
   with a `manifest.json` that lists a SHA-256 for every file.
3. Break `main`. For example, change `greeting.py` to say "Hi" and commit it in
   `data\repos\demo-alpha`. Then deploy again. The status is `rolled_back`, and
   `current` is still the good release.
4. Roll back by hand: `POST /projects/demo-alpha/environments/staging/rollback`.
5. `GET /projects/demo-alpha/deployments` lists every attempt, in order.

Run `python -m pytest -q`. One hundred and one tests should pass.

## What to look at in the code

- `factory/deploy.py`, `deploy`: the pointer moves first, then the smoke check runs on the
  live release. If the check fails, the pointer is written back. Nothing else is needed,
  because the state is one small file.
- `factory/deploy.py`, `build_release`: the export, the compile check, and the manifest.
  A build that fails is deleted, so a half-built release can never be deployed.
- `factory/deploy.py`, `_write_state`: the state is written to a temporary file and then
  renamed, so a crash cannot leave a half-written pointer.

## Decisions made in this stage

- **Smoke check = the release's own tests**, run in the stage 4 sandbox. A project that
  has tests gets a smoke check for free. A stronger check, such as a live HTTP probe,
  needs a running service, and that comes with a real deploy target.
- **The pointer moves before the check, not after.** The smoke check then tests the
  release that is really live. If it fails, the rollback is the same write in reverse.
- **Staging only.** A production environment needs a real target and an approval step.
  Both are later decisions for a person.
- **Bad releases are kept.** A person can compare a failed release with the good one.

## Not in this stage

- No real server, container or cloud target. "Deployed" means the pointer moved.
- No production environment and no deploy approval gate.
- No health or uptime monitoring after deploy. That comes with observe (stage 7).

## Next

Stage 7 is observe and feedback: record what happens after a deploy, and turn
reports into new tasks.
