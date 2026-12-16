"""Agent specs: an agent is a Markdown file with YAML front matter, not Python code.

The front matter says who the agent is (name, phase, role, model tier, tools, skills)
and the body is its prompt. Changing an agent means editing a file, which git tracks.
Stage 1 only loads and checks specs. Stage 3 builds the graphs from them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from factory.config import REPO_ROOT

Phase = Literal[
    "intake", "requirements", "design", "code", "review", "pr_merge", "build_deploy", "observe"
]
Role = Literal["worker", "reviewer", "gate"]
ModelTier = Literal["local", "standard", "premium", "frontier"]


class AgentSpec(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,39}$")
    phase: Phase
    role: Role
    model_tier: ModelTier
    tools: list[str] = []
    skills: list[str] = []
    # Budgets: the runtime stops an agent that uses more steps or tokens than this.
    max_steps: int = Field(default=6, ge=1, le=20)
    max_tokens: int = Field(default=4000, ge=100, le=200000)
    prompt: str = ""


def parse_spec(text: str) -> AgentSpec:
    """Split '---' front matter from the prompt body and validate both."""
    if not text.startswith("---\n"):
        raise ValueError("spec must start with a '---' front matter block")
    parts = text.split("---\n", 2)
    if len(parts) != 3:
        raise ValueError("front matter is not closed with a second '---' line")
    _, front, body = parts
    data = yaml.safe_load(front) or {}
    if not isinstance(data, dict):
        raise ValueError("front matter must be a mapping")
    data["prompt"] = body.strip()
    return AgentSpec.model_validate(data)


def load_agents(folder: Path | None = None) -> dict[str, AgentSpec]:
    folder = folder or REPO_ROOT / "agents"
    agents: dict[str, AgentSpec] = {}
    if not folder.exists():
        return agents
    for path in sorted(folder.glob("*.md")):
        spec = parse_spec(path.read_text(encoding="utf-8"))
        if spec.name in agents:
            raise ValueError(f"duplicate agent name: {spec.name}")
        agents[spec.name] = spec
    return agents
