"""Load every project from projects/<name>/project.yaml.

Each project is a plain YAML file. The factory reads them all at start-up and
validates them against one schema, so a typo fails loudly instead of silently.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, Field

RiskTier = Literal["low", "medium", "high", "critical"]
# owner/name. Each segment may hold letters, digits, _ . and -, but must hold at least one character other than
# '.', so '.' and '..' (and '../user', 'owner/..') are refused. No lookaround: pydantic uses the Rust regex engine.
GITHUB_REPO_PATTERN = (
    r"^[A-Za-z0-9_.-]*[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]*[A-Za-z0-9_-][A-Za-z0-9_.-]*$"
)
GITHUB_LABEL_PATTERN = r"^[^,]+$"  # GitHub's labels filter is comma separated, so a label cannot hold a comma

# Repo root is two levels up from this file: factory/config.py -> repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent
PROJECTS_DIR = REPO_ROOT / "projects"


def projects_dir() -> Path:
    """Where project folders live. FACTORY_PROJECTS_DIR overrides it (the tests use this)."""
    return Path(os.environ.get("FACTORY_PROJECTS_DIR") or PROJECTS_DIR)


class RiskPolicy(BaseModel):
    default_tier: RiskTier = "low"
    human_approval_from: RiskTier = "high"


class GithubConfig(BaseModel):
    """Pull open issues from one GitHub repo (factory/github_issues.py). Read-only.

    Only issues carrying ALL of `labels` are ingested (GitHub's AND semantics, matched without regard to
    case): anyone can open an issue on a public repo, so the labels are the gate. A label cannot contain a
    comma. The token is never stored here; it comes from the environment.
    """

    repo: str = Field(pattern=GITHUB_REPO_PATTERN)
    labels: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=50, pattern=GITHUB_LABEL_PATTERN)]],
        Field(min_length=1),
    ] = ["factory"]


class ProjectConfig(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,39}$")
    name: str
    description: str = ""
    risk_policy: RiskPolicy = RiskPolicy()
    token_budget_per_task: int = Field(default=100_000, gt=0)
    github: GithubConfig | None = None


def load_project(path: Path) -> ProjectConfig:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    project = ProjectConfig.model_validate(data)
    if project.id != path.parent.name:
        raise ValueError(
            f"{path}: id '{project.id}' must match its folder name '{path.parent.name}'"
        )
    return project


def load_projects(folder: Path | None = None) -> dict[str, ProjectConfig]:
    """Return every project keyed by id. Folders starting with '_' are skipped."""
    projects: dict[str, ProjectConfig] = {}
    folder = folder or projects_dir()
    if not folder.exists():
        return projects
    for path in sorted(folder.glob("*/project.yaml")):
        if path.parent.name.startswith("_"):
            continue
        project = load_project(path)
        if project.id in projects:
            raise ValueError(f"duplicate project id: {project.id}")
        projects[project.id] = project
    return projects


class ProjectExists(Exception):
    pass


def create_project(fields: dict, folder: Path | None = None) -> ProjectConfig:
    """Validate and write projects/<id>/project.yaml. Refuses an id that is already taken.

    Only ProjectConfig's own fields are accepted, so the file can hold nothing else. Each project
    gets its own folder, its own SQLite file, and its own graph thread ids (prefixed by the id).
    """
    project = ProjectConfig.model_validate(fields)
    folder = folder or projects_dir()
    target = folder / project.id
    if target.exists():
        raise ProjectExists(f"project '{project.id}' already exists")
    try:
        target.mkdir(parents=True)
    except FileExistsError as exc:
        raise ProjectExists(f"project '{project.id}' already exists") from exc
    data = project.model_dump(exclude_none=True)  # a project without a connector gets no `github:` key
    (target / "project.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return project
