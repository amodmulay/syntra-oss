"""Playbooks: the workflow a project follows, as data.

A playbook is a YAML file with a fixed list of steps. Each step names an action, optionally the
agent that does the work, and the step to hand off to. The execution engine (factory/pipeline.py)
reads the playbook and invokes the actions in that order, so the sequence and the handoffs are
defined here and not in code. This is a prompt-chaining workflow in the sense of Anthropic's
"Building effective agents": a fixed path, with gates between steps, and with agents doing the
open-ended work inside each step. A `next` that routes on the risk tier is the routing pattern.

What a playbook cannot do:
- add an action. `ACTIONS` is code the factory ships; a playbook only orders it.
- approve anything. Plan approval, pull-request approval, the test gate, merge and the
  staging-only deploy are checks inside the actions, so every playbook stops at them.
- skip a required step (merge needs review, code needs plan, ...) on any path, or loop.
- carry agent text: the file is read with yaml.safe_load and validated, and agent output never
  edits it.

Where it lives: projects/<id>/playbook.yaml, else config/playbooks/default.yaml.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from factory import llm
from factory.config import REPO_ROOT, projects_dir
from factory.specs import load_agents

END = "end"
MAX_STEPS = 20
TIERS = ("low", "medium", "high", "critical")
DEFAULT_FILE = REPO_ROOT / "config" / "playbooks" / "default.yaml"

# action -> the actions that must have run earlier on every path to it.
ACTIONS: dict[str, tuple[str, ...]] = {
    "intake": (),
    "plan": ("intake",),
    "code": ("plan",),
    "review": ("code",),
    "merge": ("review",),
    "deploy": ("merge",),
    "observe": ("deploy",),
}


class PlaybookError(ValueError):
    pass


class Step(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,39}$")
    action: str
    agent: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,39}$")
    description: str = Field(default="", max_length=300)
    next: str | dict | None = None
    # The model tier this step's agents run on. None = each agent's own tier. A tier, never a model ID.
    model_tier: str | None = None

    @field_validator("action")
    @classmethod
    def _known_action(cls, value: str) -> str:
        if value not in ACTIONS:
            raise ValueError(f"unknown action '{value}'; the actions are {', '.join(ACTIONS)}")
        return value

    @field_validator("model_tier")
    @classmethod
    def _known_tier(cls, value: str | None) -> str | None:
        if value is not None and value not in llm.TIERS:
            raise ValueError(f"unknown model_tier '{value}'; the model tiers are {', '.join(llm.TIERS)}")
        return value

    @field_validator("next")
    @classmethod
    def _next_shape(cls, value):
        if isinstance(value, dict):
            if value.get("by") != "risk_tier":
                raise ValueError("a routing next must have by: risk_tier")
            if not isinstance(value.get("default"), str):
                raise ValueError("a routing next needs a default target")
            for key, target in value.items():
                if key != "by" and (key != "default" and key not in TIERS or not isinstance(target, str)):
                    raise ValueError(f"routing key '{key}' must be a risk tier or 'default', with a step id as its value")
        return value


class Playbook(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,39}$")
    description: str = Field(default="", max_length=300)
    version: int = Field(default=1, ge=1)
    steps: list[Step] = Field(min_length=1, max_length=MAX_STEPS)

    def step(self, step_id: str) -> Step:
        return next(s for s in self.steps if s.id == step_id)

    def step_ids(self) -> list[str]:
        return [s.id for s in self.steps]

    def targets(self, step: Step) -> list[str]:
        """Every step this one can hand off to."""
        if step.next is None:
            ids = self.step_ids()
            i = ids.index(step.id)
            return [ids[i + 1] if i + 1 < len(ids) else END]
        if isinstance(step.next, str):
            return [step.next]
        return sorted({t for k, t in step.next.items() if k != "by"})

    def next_step(self, step: Step, risk_tier: str) -> str:
        """The step a task with this risk tier is handed to after `step`."""
        if isinstance(step.next, dict):
            return step.next.get(risk_tier, step.next["default"])
        return self.targets(step)[0]

    def path_for(self, risk_tier: str) -> list[str]:
        """The step ids a task of this risk tier visits, in order."""
        path, step_id = [], self.steps[0].id
        while step_id != END:
            path.append(step_id)
            step_id = self.next_step(self.step(step_id), risk_tier)
        return path

    def view(self) -> dict:
        return {"name": self.name, "description": self.description, "version": self.version,
                "steps": [{"id": s.id, "action": s.action, "agent": s.agent, "description": s.description,
                           "next": s.next if s.next is not None else self.targets(s)[0],
                           "model_tier": s.model_tier} for s in self.steps]}


def validate(playbook: Playbook) -> Playbook:
    ids = playbook.step_ids()
    if len(set(ids)) != len(ids):
        raise PlaybookError("step ids must be unique")
    actions = [s.action for s in playbook.steps]
    if len(set(actions)) != len(actions):
        raise PlaybookError("each action can appear in a playbook only once")
    if playbook.steps[0].action != "intake":
        raise PlaybookError("a playbook starts with an intake step")
    known = set(load_agents())
    for step in playbook.steps:
        if step.agent and step.agent not in known:
            raise PlaybookError(f"step '{step.id}' names the agent '{step.agent}', which is not in agents/")
        for target in playbook.targets(step):
            if target != END and target not in ids:
                raise PlaybookError(f"step '{step.id}' hands off to '{target}', which is not a step")
    reached: set[str] = set()

    def visit(step_id: str, before: frozenset[str], stack: tuple[str, ...]) -> None:
        if step_id in stack:
            raise PlaybookError(f"the playbook loops: {' -> '.join(stack + (step_id,))}")
        step = playbook.step(step_id)
        missing = [a for a in ACTIONS[step.action] if a not in before]
        if missing:
            raise PlaybookError(f"step '{step.id}' ({step.action}) needs {', '.join(missing)} before it on every path")
        reached.add(step_id)
        for target in playbook.targets(step):
            if target != END:
                visit(target, before | {step.action}, stack + (step_id,))

    visit(playbook.steps[0].id, frozenset(), ())
    unreachable = [i for i in ids if i not in reached]
    if unreachable:
        raise PlaybookError(f"steps that no handoff reaches: {', '.join(unreachable)}")
    return playbook


def parse(text: str) -> Playbook:
    """Parse and check playbook YAML. Raises PlaybookError with a readable reason."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PlaybookError(f"not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise PlaybookError("a playbook is a mapping with name and steps")
    try:
        playbook = Playbook.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise PlaybookError(f"{where}: {first['msg']}") from exc
    return validate(playbook)


def project_file(project_id: str) -> Path:
    return projects_dir() / project_id / "playbook.yaml"


def load_default() -> Playbook:
    return parse(DEFAULT_FILE.read_text(encoding="utf-8"))


def load_for(project_id: str) -> tuple[Playbook, str]:
    """The project's playbook and where it came from: 'project' or 'default'."""
    path = project_file(project_id)
    if path.is_file():
        try:
            return parse(path.read_text(encoding="utf-8")), "project"
        except PlaybookError as exc:
            raise PlaybookError(f"{project_id}/playbook.yaml: {exc}") from exc
    return load_default(), "default"


def tier_for_action(project_id: str, action: str) -> str | None:
    """The model_tier of the project's first step with this action, or None (each agent keeps its own tier).

    Raises PlaybookError if the project's playbook cannot be read; callers decide how to answer that.
    """
    book = load_for(project_id)[0]
    for step in book.steps:
        if step.action == action:
            return step.model_tier
    return None


def write_for(project_id: str, text: str) -> Playbook:
    """Validate, then save, a project's playbook. Nothing is written if it is invalid."""
    playbook = parse(text)
    path = project_file(project_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    return playbook


def reset_for(project_id: str) -> Playbook:
    """Replace a project's playbook with a fresh copy of the default."""
    return write_for(project_id, DEFAULT_FILE.read_text(encoding="utf-8"))


def init_project(project_id: str) -> None:
    """Give a new project its own copy of the default playbook, so it can change it alone."""
    if not project_file(project_id).exists():
        write_for(project_id, DEFAULT_FILE.read_text(encoding="utf-8"))


def dump(playbook: Playbook) -> str:
    """The playbook as YAML. Written from its checked form, so comments in a hand-written file are not kept."""
    return yaml.safe_dump(playbook.model_dump(exclude_none=True), sort_keys=False, allow_unicode=True)


# --- models per stage --------------------------------------------------------------------

ROUTE_KEYS = ("provider", "model", "mode", "ready", "reason")


class StepNotFound(LookupError):
    pass


def _route_for(catalog: dict, tier: str | None) -> dict | None:
    if tier is None:
        return None
    route = catalog["tiers"][tier]
    return {key: route[key] for key in ROUTE_KEYS}


def models_view(project_id: str) -> dict:
    """Each step's agent tier, the tier a playbook step chose (or null), the tier that really runs, and its route.

    Holds no key values: a route reports whether a key is set, never what it is (see factory/llm.py).
    """
    book, origin = load_for(project_id)
    agents = load_agents()
    catalog = llm.routes()
    steps = []
    for step in book.steps:
        agent_tier = agents[step.agent].model_tier if step.agent else None
        effective = step.model_tier or agent_tier
        steps.append({"step_id": step.id, "action": step.action, "agent": step.agent,
                      "agent_tier": agent_tier, "model_tier": step.model_tier,
                      "effective_tier": effective, "route": _route_for(catalog, effective)})
    return {"source": origin, "steps": steps, "tiers": list(llm.TIERS), "routes": catalog}


def set_step_tiers(project_id: str, tiers: dict[str, str | None]) -> Playbook:
    """Set only the model_tier of the named steps, then save the whole playbook after the same checks as write_for.

    Nothing else in the playbook changes: steps, actions, agents, handoffs and descriptions are kept as they are.
    An unknown step raises StepNotFound; an unknown tier raises PlaybookError and nothing is written.
    """
    book, _ = load_for(project_id)
    known = set(book.step_ids())
    unknown = [sid for sid in tiers if sid not in known]
    if unknown:
        raise StepNotFound(f"no step named {', '.join(repr(s) for s in unknown)}")
    steps = [s.model_copy(update={"model_tier": tiers[s.id]}) if s.id in tiers else s for s in book.steps]
    return write_for(project_id, dump(book.model_copy(update={"steps": steps})))
