"""Load every project from projects/<name>/project.yaml.

Each project is a plain YAML file. The factory reads them all at start-up and
validates them against one schema, so a typo fails loudly instead of silently.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

RiskTier = Literal["low", "medium", "high", "critical"]

# Repo root is two levels up from this file: factory/config.py -> repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent
PROJECTS_DIR = REPO_ROOT / "projects"


class RiskPolicy(BaseModel):
    default_tier: RiskTier = "low"
    human_approval_from: RiskTier = "high"


class ProjectConfig(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,39}$")
    name: str
    description: str = ""
    risk_policy: RiskPolicy = RiskPolicy()
    token_budget_per_task: int = Field(default=100_000, gt=0)


def load_project(path: Path) -> ProjectConfig:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    project = ProjectConfig.model_validate(data)
    if project.id != path.parent.name:
        raise ValueError(
            f"{path}: id '{project.id}' must match its folder name '{path.parent.name}'"
        )
    return project


def load_projects(projects_dir: Path = PROJECTS_DIR) -> dict[str, ProjectConfig]:
    """Return every project keyed by id. Folders starting with '_' are skipped."""
    projects: dict[str, ProjectConfig] = {}
    if not projects_dir.exists():
        return projects
    for path in sorted(projects_dir.glob("*/project.yaml")):
        if path.parent.name.startswith("_"):
            continue
        project = load_project(path)
        if project.id in projects:
            raise ValueError(f"duplicate project id: {project.id}")
        projects[project.id] = project
    return projects
