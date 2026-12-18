# Stage 15: Git for each project

Each project has one GitHub repository. Stage 15 makes that repository required and gives each project
settings that say how the factory may use it. The work is split into phases.

## Phase A: required repository and settings (built)

This phase is configuration, validation and the factory room form. **It does not clone, push, open pull
requests or write CI files.** Nothing in this phase writes to GitHub. Those come in phases B and C.

What it does:

- **A repository is required for a new project.** `POST /projects` without `github_repo` answers `422` with
  "a Git repository is required (github.com owner/name)". The repo is `owner/name` or
  `https://github.com/owner/name`. Anything else is refused with one fixed message. Creating a project makes
  no network call. See `factory/config.py` (`normalize_github_repo`) and `docs/connector-github.md`.
- **Settings on the project** (`github:` in `project.yaml`):
  - `mode`: `issues` (pull labelled issues into the approval inbox) or `git_only` (no issue pull). The
    new-project default is `git_only`. A file with no `mode` is read as `issues`, so existing files are unchanged.
  - `push` and `open_prs` (default off). `open_prs` needs `push`. Stored and checked only, not acted on yet.
  - `ci`: `enabled`, `template` (`python-pytest`), `python_version` (`3.11`, `3.12`, `3.13`), `test_command`
    (`pytest`). Enums only, so no free text can reach a file. Stored only, not acted on yet.
- **Tokens, by name only.** `GITHUB_TOKEN_<PROJECT>` (or the shared `GITHUB_TOKEN`) is the read token. The write
  token is `GITHUB_WRITE_TOKEN_<PROJECT>`, with no shared fallback. The API and the factory room report only
  whether each is present. No token value is returned, logged, stored or written to a file.
- **The pipeline and the sync.** A project in `git_only` mode is never polled. `POST .../connectors/github/sync`
  answers `422` for it.
- **API.** `PATCH /projects/<id>/github` changes only the fields sent (`repo` on a project that has none, `mode`,
  `labels`, `push`, `open_prs`, `ci`). It validates the whole block before writing `project.yaml`, answers `422`
  on a bad value or an unknown field, `404` for an unknown project, and logs a `github_settings` event with field
  names only.
- **Factory room.** The create form asks for the repository, the mode, and the push, pull request and CI
  choices. Each push, pull request and CI choice says it is **saved** and takes effect in a later phase, and a
  notice says nothing is pushed to GitHub yet and no CI files are generated yet. The Project settings panel shows
  the repository, the mode, the settings and the token presence, and saves them with the PATCH.

## Writing and loading project.yaml (version 0.0.19)

- **Atomic writes.** Every write goes to a temporary file in the project's folder, is flushed, and is then moved
  over `project.yaml` with `os.replace`. A reader sees the old file or the new one, never a part of either.
- **One lock per project.** `config.project_lock` covers every write. A `PATCH .../github` holds it across its
  whole read, check and write, so two PATCHes that change different fields both survive.
- **Comments and unknown keys are dropped on rewrite.** A save rewrites `project.yaml` from the validated model.
  The first save loses any YAML comment and any key the model does not know. Keep notes in the docs, not in the YAML.
- **A broken file is skipped, not fatal.** A `project.yaml` that cannot be read or checked is left out of the
  project list, and the factory logs a warning with the project id only (never the file's contents). The other
  projects still load, and `GET /projects` still answers. Fix the file and the project comes back.

## Upgrades: the repo rule for existing files

Creating a project, and changing its repo with PATCH, use the **strict** rule. The owner is letters, digits, `-`
or `_`, starting with a letter or digit, at most 39 characters. The name is letters, digits, `.`, `_` and `-`.

Loading an existing `project.yaml` uses the **lenient** rule. The owner may also hold `.`, and may run to 100
characters, so a file saved under an older rule keeps loading. Both rules refuse credentials, other hosts, `..`
and `.` segments, ports, query strings, and control characters.

A PATCH that sends `repo` is checked under the strict rule, even when it repeats the stored value. So a legacy
owner that the strict rule refuses cannot be sent again. To change the settings of such a project, send only the
other fields.

A `422` lists the field, its location and the message. It never repeats the value that was sent, so a token sent
by mistake is not echoed back.

Tests: `tests/test_repo_config.py` (validation, the required repo, legacy files, PATCH, token presence, no token
value in any response, event or file, the git-only skip, the form ids and the notice, and a 422 that does not echo
the value), `tests/test_repo_upgrade.py` (the strict and lenient rules), and `tests/test_config_write.py` (a broken
file is skipped, the atomic write, and two concurrent PATCHes). Plus the existing connector tests.

### Not built yet

- **Phase B, clone and push.** The factory clones the repository and pushes `factory/*` task branches. It never
  pushes to or force-pushes the default branch. Not built.
- **Phase C, pull requests and CI.** Opening a pull request per task, and generating and applying the GitHub
  Actions workflow from the `ci` settings (preview first). Not built. The `Set up GitHub Actions CI` choice has
  no effect yet.
- Merging stays with a person in every phase.
