"""The agent runtime: a bounded loop that lets a model act through tools.

Each turn the model replies with one JSON object, either a tool call or a final answer:

  {"tool": "read_file", "args": {"path": "greeting.py"}}
  {"final": {...}}

The runtime, not the model, decides what happens:
- a tool that is not in the agent's allowlist (spec.tools) is refused. The model is told,
  and the attempt still counts as a step.
- the run stops after spec.max_steps steps, or once spec.max_tokens tokens are used, with
  status "budget_exhausted". It never runs on past its budget.
- a reply that is not JSON of either shape is retried up to MAX_INVALID times, then the
  run stops with status "invalid_output".
- every step is recorded in the trace. `on_step` receives each step as it happens, so
  tracing can observe the run without changing it. The run itself is an OpenTelemetry span
  (factory/telemetry.py); each model call inside it is a child span with its tokens and cost.

Tools act only inside the context they are given (a task worktree), and every path is
checked with the stage 4 path rules.
"""

from __future__ import annotations

import contextvars
import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from factory import llm, sandbox, telemetry, workspace
from factory.specs import AgentSpec
from factory.workspace import WorkspaceError

MAX_INVALID = 2
MAX_READ_CHARS = 8000
MAX_LIST = 200


class AgentError(Exception):
    pass


@dataclass
class ToolContext:
    worktree: Path | None = None


@dataclass
class AgentRun:
    agent: str
    status: str  # final | budget_exhausted | invalid_output
    final: dict | None
    steps: list[dict] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    model: str | None = None

    def summary(self) -> dict:
        return {
            "agent": self.agent,
            "status": self.status,
            "steps": len(self.steps),
            "tokens": self.tokens_in + self.tokens_out,
            "model": self.model,
        }


ModelFn = Callable[[list[dict]], llm.ChatResult]

# A playbook step can choose the model tier its agents run on (Step.model_tier). The pipeline
# sets that choice around the step's handler; every agent run inside it uses the tier, and
# nothing else changes. Only a tier from llm.TIERS can be chosen, never a model ID.
_tier_override: contextvars.ContextVar[str | None] = contextvars.ContextVar("agent_tier_override", default=None)


@contextmanager
def tier_override(tier: str | None) -> Iterator[None]:
    """Run the block with every agent on `tier`. None leaves each agent on its own spec tier."""
    if tier is not None and tier not in llm.TIERS:
        raise ValueError(f"tier must be one of {', '.join(llm.TIERS)}, not '{tier}'")
    token = _tier_override.set(tier)
    try:
        yield
    finally:
        _tier_override.reset(token)


def active_tier() -> str | None:
    """The tier a playbook step has chosen for the agents it runs, or None for the agent's own."""
    return _tier_override.get()


# --- tools ------------------------------------------------------------------------------

def _root(ctx: ToolContext) -> Path:
    if ctx.worktree is None:
        raise AgentError("this tool needs a worktree")
    return ctx.worktree


def _list_files(ctx: ToolContext, args: dict) -> str:
    root = _root(ctx)
    files = sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(root).parts
    )
    return "\n".join(files[:MAX_LIST]) or "(no files)"


def _read_file(ctx: ToolContext, args: dict) -> str:
    path = str(args.get("path", ""))
    workspace.check_relative(path)
    target = workspace.safe_target(_root(ctx), path)
    if not target.is_file():
        return f"error: no such file: {path}"
    return target.read_text(encoding="utf-8", errors="replace")[:MAX_READ_CHARS]


def _write_file(ctx: ToolContext, args: dict) -> str:
    content = str(args.get("content", ""))
    path = str(args.get("path", ""))
    if len(content) > workspace.MAX_FILE_CHARS:
        return "error: file too large"
    written = workspace.write_change(_root(ctx), {"path": path, "content": content})
    return f"wrote {written}"


def _run_tests(ctx: ToolContext, args: dict) -> str:
    passed, output = sandbox.run_tests(_root(ctx))
    return ("passed\n" if passed else "failed\n") + output[-1500:]


TOOLS: dict[str, tuple[str, Callable[[ToolContext, dict], str]]] = {
    "list_files": ("list the project's files, one per line; args: {}", _list_files),
    "read_file": ("read a file; args: {\"path\": \"relative/path\"}", _read_file),
    "write_file": ("write a file; args: {\"path\": \"relative/path\", \"content\": \"...\"}", _write_file),
    "run_tests": ("run the tests in the sandbox; args: {}", _run_tests),
}


def known_tools() -> list[str]:
    return sorted(TOOLS)


# --- the loop ---------------------------------------------------------------------------

def _parse_reply(text: str) -> dict | None:
    """The first JSON object in the reply, or None. Models sometimes add words around it."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            obj, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        return obj if isinstance(obj, dict) else None
    return None


def _system_prompt(spec: AgentSpec) -> str:
    lines = [spec.prompt, "", "You may use these tools, and only these:"]
    if spec.tools:
        for name in spec.tools:
            lines.append(f"- {name}: {TOOLS[name][0]}")
    else:
        lines.append("- none. Answer directly with a final result.")
    lines.append('Reply with JSON only: {"tool": ..., "args": {...}} or {"final": {...}}.')
    return "\n".join(lines)


def run_agent(
    spec: AgentSpec,
    task_text: str,
    ctx: ToolContext,
    model: ModelFn | None = None,
    on_step: Callable[[dict], None] | None = None,
    schema: dict | None = None,
) -> AgentRun:
    """Run one agent on one task, inside its budgets. `model` defaults to the router's tier."""
    tier = active_tier() or spec.model_tier
    with telemetry.attribution(agent=spec.name), telemetry.agent_span(spec.name, tier) as span:
        run = _run_agent(spec, task_text, ctx, model, on_step, schema, tier)
        span.set_attribute("factory.agent.status", run.status)
        span.set_attribute("factory.agent.steps", len(run.steps))
        return run


def _run_agent(
    spec: AgentSpec,
    task_text: str,
    ctx: ToolContext,
    model: ModelFn | None,
    on_step: Callable[[dict], None] | None,
    schema: dict | None,
    tier: str,
) -> AgentRun:
    unknown = [t for t in spec.tools if t not in TOOLS]
    if unknown:
        raise AgentError(f"agent '{spec.name}' lists unknown tools: {', '.join(unknown)}")
    call = model or (lambda messages: llm.chat(tier, messages, schema=schema))
    messages: list[dict] = [
        {"role": "system", "content": _system_prompt(spec)},
        {"role": "user", "content": task_text},
    ]
    run = AgentRun(agent=spec.name, status="budget_exhausted", final=None)
    invalid = 0

    def record(step: dict) -> None:
        run.steps.append(step)
        if on_step:
            on_step(step)

    while len(run.steps) < spec.max_steps and run.tokens_in + run.tokens_out < spec.max_tokens:
        reply = call(messages)
        run.tokens_in += reply.tokens_in
        run.tokens_out += reply.tokens_out
        run.model = reply.model
        obj = _parse_reply(reply.text)

        if obj is not None and isinstance(obj.get("final"), dict):
            record({"kind": "final", "keys": sorted(obj["final"])})
            run.status, run.final = "final", obj["final"]
            return run

        if obj is None or not isinstance(obj.get("tool"), str):
            invalid += 1
            record({"kind": "invalid", "reply_chars": len(reply.text)})
            if invalid > MAX_INVALID:
                run.status = "invalid_output"
                return run
            messages += [
                {"role": "assistant", "content": reply.text},
                {"role": "user", "content": 'That was not valid. Reply with JSON only: {"tool": ..., "args": {...}} or {"final": {...}}.'},
            ]
            continue

        invalid = 0
        name = obj["tool"]
        args = obj.get("args") if isinstance(obj.get("args"), dict) else {}
        if name not in spec.tools:
            result = f"error: tool '{name}' is not allowed for this agent"
            record({"kind": "refused", "tool": name})
        else:
            try:
                result = TOOLS[name][1](ctx, args)
            except (WorkspaceError, AgentError, OSError, UnicodeError) as exc:
                result = f"error: {exc}"
            record({"kind": "tool", "tool": name, "ok": not result.startswith("error:")})
        messages += [
            {"role": "assistant", "content": reply.text},
            {"role": "user", "content": f"Tool result for {name}:\n{result[:MAX_READ_CHARS]}"},
        ]

    return run
