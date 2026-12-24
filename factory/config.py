"""Load every project from projects/<name>/project.yaml.

Each project is a plain YAML file. The factory reads them all at start-up and
validates them against one schema, so a typo fails loudly instead of silently.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

_log = logging.getLogger(__name__)

RiskTier = Literal["low", "medium", "high", "critical"]
GITHUB_LABEL_PATTERN = r"^[^,]+$"  # GitHub's labels filter is comma separated, so a label cannot hold a comma

GITHUB_REPO_ERROR = "repository must be a github.com owner/name; no credentials, other hosts or '..'"
MAX_GITHUB_REPO_CHARS = 300  # longer input is refused with the fixed message too, never echoed by a length check
_GITHUB_PREFIX = "https://github.com/"
_GITHUB_OWNER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,38})$")  # strict: create and PATCH. '_' is allowed (EMU accounts)
_LEGACY_OWNER = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")  # lenient: what an older project.yaml may hold, read on load only
_GITHUB_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")  # no lookaround: pydantic uses the Rust regex engine
_FORBIDDEN_IN_REPO = ":@%?#\\"  # credentials, ports, percent-encoding, query, fragment, backslashes
# Validation context for reading an existing project.yaml: the lenient repo rule applies there, never on create or PATCH.
LOAD_CONTEXT = {"legacy": True}


def normalize_github_repo(value: object, *, legacy: bool = False) -> str:
    """Return 'owner/name' from 'owner/name' or 'https://github.com/owner/name' (optional .git and trailing /).

    Anything else is refused with one fixed message: other schemes (http, file, ssh, git@, ext::), other hosts,
    credentials, ports, percent-encoding, query strings, fragments, extra path segments, whitespace or control
    characters, and the dot segments '.' and '..'. Nothing from the input is echoed back.

    `legacy=True` is the rule for loading an existing file: the owner may hold '.' and '_' and up to 100 characters.
    Credentials, hosts, dot segments and control characters are refused under both rules.
    """
    if not isinstance(value, str) or not value or len(value) > MAX_GITHUB_REPO_CHARS:
        raise ValueError(GITHUB_REPO_ERROR)
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(GITHUB_REPO_ERROR)
    rest = value
    if value[: len(_GITHUB_PREFIX)].lower() == _GITHUB_PREFIX:
        rest = value[len(_GITHUB_PREFIX):]
    if any(ch in rest for ch in _FORBIDDEN_IN_REPO):
        raise ValueError(GITHUB_REPO_ERROR)
    if rest.endswith("/"):
        rest = rest[:-1]
    parts = rest.split("/")
    if len(parts) != 2:
        raise ValueError(GITHUB_REPO_ERROR)
    owner, name = parts
    if name.endswith(".git"):
        name = name[:-4]
    if legacy:
        owner_ok = bool(_LEGACY_OWNER.match(owner)) and bool(owner.strip("."))  # an all-dot owner is refused
    else:
        owner_ok = bool(_GITHUB_OWNER.match(owner))
    if not owner_ok or not _GITHUB_NAME.match(name) or not name.strip("."):  # '.', '..', '...' are refused
        raise ValueError(GITHUB_REPO_ERROR)
    return f"{owner}/{name}"

# Repo root is two levels up from this file: factory/config.py -> repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent
PROJECTS_DIR = REPO_ROOT / "projects"


def projects_dir() -> Path:
    """Where project folders live. FACTORY_PROJECTS_DIR overrides it (the tests use this)."""
    return Path(os.environ.get("FACTORY_PROJECTS_DIR") or PROJECTS_DIR)


class RiskPolicy(BaseModel):
    default_tier: RiskTier = "low"
    human_approval_from: RiskTier = "high"


class CiConfig(BaseModel):
    """CI settings for the GitHub Actions file the factory will write (a later phase). Enums only, never free text."""

    enabled: bool = False
    template: Literal["python-pytest"] = "python-pytest"
    python_version: Literal["3.11", "3.12", "3.13"] = "3.12"
    test_command: Literal["pytest"] = "pytest"


DEFAULT_PROTECTED_PATHS = [
    ".github/*", ".env*", "*/.env*", "*secret*", "*credential*", "*auth*", "*.pem", "*.key",
    "Dockerfile", "docker/*", "vercel.json", "pyproject.toml",
]


class AutopilotConfig(BaseModel):
    """Run issues through the whole factory without a person approving each one (factory/github_autopilot.py).

    Off by default. An issue starts a run only when it carries `ready_label` and the person who applied that label
    is in `allowed_labelers` (an empty list means nobody, so nothing starts). It never approves a plan, a pull
    request or a deploy that is waiting for a person. `protected_paths` are patterns ('*' matches across folders) that
    always send the task to a person, and so does a change of more than `max_files` files.
    """

    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    ready_label: Annotated[str, Field(min_length=1, max_length=50, pattern=GITHUB_LABEL_PATTERN)] = "factory:ready"
    allowed_labelers: list[Annotated[str, Field(min_length=1, max_length=39, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*$")]] = []
    protected_paths: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=lambda: list(DEFAULT_PROTECTED_PATHS))
    max_files: int = Field(default=20, ge=1, le=500)
    max_open_tasks: int = Field(default=3, ge=1, le=50)
    write_back: bool = True


class GithubConfig(BaseModel):
    """One GitHub repo for a project (factory/github_issues.py, and the git settings).

    `mode` 'issues' pulls labelled open issues into the approval inbox (read-only). `labels` gate that pull: only
    issues carrying ALL of them are ingested (GitHub's AND semantics, matched without regard to case), and a label
    cannot contain a comma. `mode` 'git_only' turns the issue pull off. `push` and `open_prs` are write settings;
    open_prs needs push. The tokens are never stored here; they come from the environment.
    """

    repo: str
    labels: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=50, pattern=GITHUB_LABEL_PATTERN)]],
        Field(min_length=1),
    ] = ["factory"]
    mode: Literal["issues", "git_only"] = "issues"
    push: bool = False
    open_prs: bool = False
    ci: CiConfig = Field(default_factory=CiConfig)
    autopilot: AutopilotConfig = Field(default_factory=AutopilotConfig)

    @field_validator("repo", mode="before")
    @classmethod
    def _repo_is_owner_name(cls, value: object, info: ValidationInfo) -> str:
        legacy = bool((info.context or {}).get("legacy"))  # set only when an existing project.yaml is read
        return normalize_github_repo(value, legacy=legacy)

    @model_validator(mode="after")
    def _open_prs_needs_push(self) -> "GithubConfig":
        if self.open_prs and not self.push:
            raise ValueError("open_prs needs push")
        return self


class ProjectConfig(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,39}$")
    name: str
    description: str = ""
    risk_policy: RiskPolicy = RiskPolicy()
    token_budget_per_task: int = Field(default=100_000, gt=0)
    github: GithubConfig | None = None


# One lock per project. It serialises every read and write of that project's project.yaml, and a PATCH holds it
# across its whole read-validate-write. It is reentrant, so a writer that already holds it can call write_project.
_locks_guard = threading.Lock()  # guards the dict only
_project_locks: dict[str, threading.RLock] = {}


def project_lock(project_id: str) -> threading.RLock:
    with _locks_guard:
        return _project_locks.setdefault(project_id, threading.RLock())


def load_project(path: Path) -> ProjectConfig:
    with project_lock(path.parent.name):
        text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    project = ProjectConfig.model_validate(data, context=LOAD_CONTEXT)
    if project.id != path.parent.name:
        raise ValueError(
            f"{path}: id '{project.id}' must match its folder name '{path.parent.name}'"
        )
    return project


def load_projects(folder: Path | None = None) -> dict[str, ProjectConfig]:
    """Return every project keyed by id. Folders starting with '_' are skipped.

    A project whose project.yaml cannot be read or checked is SKIPPED and logged by its id alone, so one broken
    file never stops the others (or GET /projects). A duplicate id is still a hard error.
    """
    projects: dict[str, ProjectConfig] = {}
    folder = folder or projects_dir()
    if not folder.exists():
        return projects
    for path in sorted(folder.glob("*/project.yaml")):
        if path.parent.name.startswith("_"):
            continue
        try:
            project = load_project(path)
        except (OSError, ValueError, yaml.YAMLError):  # a pydantic ValidationError is a ValueError
            _log.warning("project '%s' was skipped: its project.yaml could not be loaded", path.parent.name)
            continue
        if project.id in projects:
            raise ValueError(f"duplicate project id: {project.id}")
        projects[project.id] = project
    return projects


class ProjectExists(Exception):
    pass


# Project ids the factory uses for its own routes and folders. A project can never take one of these.
RESERVED_IDS = frozenset({
    "auth", "accounts", "checkpoints", "inbox", "releases", "envs", "remotes", "repos", "run", "sandbox",
    "ollama", "telemetry",
})


class ReservedProjectId(ValueError):
    """The project id is reserved for the factory itself."""


def create_project(fields: dict, folder: Path | None = None) -> ProjectConfig:
    """Validate and write projects/<id>/project.yaml. Refuses an id that is already taken.

    Only ProjectConfig's own fields are accepted, so the file can hold nothing else. Each project
    gets its own folder, its own SQLite file, and its own graph thread ids (prefixed by the id).
    """
    project = ProjectConfig.model_validate(fields)
    if project.id in RESERVED_IDS:
        raise ReservedProjectId(f"project id '{project.id}' is reserved for the factory")
    folder = folder or projects_dir()
    target = folder / project.id
    if target.exists():
        raise ProjectExists(f"project '{project.id}' already exists")
    try:
        target.mkdir(parents=True)
    except FileExistsError as exc:
        raise ProjectExists(f"project '{project.id}' already exists") from exc
    write_project(project, folder)
    return project


def write_project(project: ProjectConfig, folder: Path | None = None) -> None:
    """Write folder/<id>/project.yaml from a validated ProjectConfig. The one writer for project.yaml.

    The file is written whole to a temporary file in the same folder and then moved over the old one, so a reader
    sees the old file or the new one, never a part. YAML comments and keys this model does not know are dropped
    on every rewrite (see docs/stage-15-git.md).
    """
    target = (folder or projects_dir()) / project.id
    data = project.model_dump(exclude_none=True)  # a project without a connector gets no `github:` key
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    with project_lock(project.id):
        _atomic_write(target / "project.yaml", text)


def _atomic_write(target: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".project-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass  # already moved, or never created
        raise


def _replace(src: str, dst: Path) -> None:
    """os.replace, retried a few times: on Windows a reader that has the old file open can block the move for a moment."""
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))
