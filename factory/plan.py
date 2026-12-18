"""Stage 3: Requirements and design, with the first human gates.

A plan is a LangGraph run for one task. It moves through four nodes:

  analyse -> ask -> requirements -> design -> gate

  ask:   when the task is too thin to act on, the graph PAUSES with interrupt()
         and asks clarifying questions. It resumes when a person answers.
  gate:  when the re-scored risk needs a human, the graph PAUSES again for an
         approve or reject decision. A high-risk task never moves on without one.

interrupt() needs a checkpointer, so the graph saves its state after every step.
Checkpoints live in SQLite (data/checkpoints.sqlite3), so a restart keeps paused plans.

The analyst and architect here are deterministic rules. The plan's version uses
LLM agents behind the same node interface. Swapping them in does not change the
graph, the gates, or the API.
"""

from __future__ import annotations

import re
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from factory import agent, checkpoints, coder, llm, telemetry
from factory.intake import RISK_RULES, TIERS, _squash

MIN_WORDS_TO_ACT = 8  # below this, the analyst asks questions first
QUESTIONS = [
    "In one or two sentences, what should happen when this is done?",
    "How will we check that it works? Name one example that must pass.",
]


class PlanState(TypedDict, total=False):
    project_id: str
    task_id: str
    title: str
    body: str
    risk_tier: str
    approval_from: str
    questions: list[str]
    answers: list[str]
    requirements: list[str]
    design: dict
    decision: str


def rescore(current: str, text: str) -> str:
    """The policy engine's second look. It can raise the tier, never lower it."""
    tier = current
    for pattern, raised_to in RISK_RULES:
        if re.search(pattern, _squash(text)) and TIERS.index(raised_to) > TIERS.index(tier):
            tier = raised_to
    return tier


def analyse(state: PlanState) -> dict:
    if len(state.get("body", "").split()) < MIN_WORDS_TO_ACT:
        return {"questions": list(QUESTIONS)}
    return {"questions": []}


def ask(state: PlanState) -> dict:
    if not state.get("questions"):
        return {}
    # Pauses here. The value passed to Command(resume=...) becomes `answers`.
    answers = interrupt({"kind": "questions", "questions": state["questions"]})
    return {"answers": [str(a) for a in answers]}


def requirements(state: PlanState) -> dict:
    lines = [f"Task: {state['title']}"]
    lines += [f"Acceptance: {a}" for a in state.get("answers", [])]
    if len(lines) == 1:
        lines.append("Acceptance: the description above, as written.")
    return {"requirements": lines}


def _architect_tier() -> str:
    """The architect's own tier from its spec. If the spec is missing, the design step stays off ("local")."""
    try:
        return coder._spec("architect").model_tier
    except coder.CoderError:
        return "local"


def design(state: PlanState) -> dict:
    text = " ".join([state["title"], state.get("body", ""), *state["requirements"]])
    tier = rescore(state["risk_tier"], text)
    note = {
        "summary": f"Change the code behind: {state['title']}",
        "files": [],  # the code phase fills this in (stage 4)
        "test_plan": ["Write a test that fails before the change and passes after it."],
        "risk_tier": tier,
        "risk_raised_by_design": tier != state["risk_tier"],
        "designed_by": "rules",
    }
    # A playbook step may choose the tier; otherwise the architect's own tier decides readiness.
    if coder.model_ready(agent.active_tier() or _architect_tier()):
        try:
            drafted, run = coder.draft_design({"title": state["title"]}, state["requirements"])
            note["architect"] = drafted
            note["designed_by"] = "architect"
            note["agent_run"] = run
        except (coder.CoderError, llm.ModelUnavailable) as exc:
            note["architect_error"] = str(exc)[:300]
    return {"design": note, "risk_tier": tier}


def gate(state: PlanState) -> dict:
    needs_human = TIERS.index(state["risk_tier"]) >= TIERS.index(state["approval_from"])
    if not needs_human:
        return {"decision": "auto"}
    # Pauses here until a person sends approve or reject.
    decision = interrupt({"kind": "approval", "design": state["design"]})
    return {"decision": "approve" if decision == "approve" else "reject"}


def _build(checkpointer):
    builder = StateGraph(PlanState)
    for name, fn in [
        ("analyse", analyse),
        ("ask", ask),
        ("requirements", requirements),
        ("design", design),
        ("gate", gate),
    ]:
        builder.add_node(name, fn)
    builder.add_edge(START, "analyse")
    builder.add_edge("analyse", "ask")
    builder.add_edge("ask", "requirements")
    builder.add_edge("requirements", "design")
    builder.add_edge("design", "gate")
    builder.add_edge("gate", END)
    return builder.compile(checkpointer=checkpointer)


def _plan_graph():
    return checkpoints.compiled("plan", _build)


def _config(project_id: str, task_id: str) -> dict:
    # Thread ids carry the project id, so two projects never share a checkpoint.
    return {"configurable": {"thread_id": f"{project_id}:plan:{task_id}"}}


def start_plan(project_id: str, task: dict, approval_from: str) -> dict:
    """Start the plan for a task. If it already started, return where it is."""
    config = _config(project_id, task["id"])
    if _plan_graph().get_state(config).values:
        return plan_view(project_id, task["id"])
    state = {
        "project_id": project_id,
        "task_id": task["id"],
        "title": task["title"],
        "body": task["body"],
        "risk_tier": task["risk_tier"],
        "approval_from": approval_from,
    }
    with telemetry.attribution(project_id, task["id"], "plan"):
        _plan_graph().invoke(state, config=config)
    return plan_view(project_id, task["id"])


def resume_plan(project_id: str, task_id: str, value: Any) -> dict:
    """Send a person's answer or decision back into the paused graph."""
    config = _config(project_id, task_id)
    snapshot = _plan_graph().get_state(config)
    if not snapshot.next:
        raise ValueError("this plan is not waiting for anything")
    with telemetry.attribution(project_id, task_id, "plan"):
        _plan_graph().invoke(Command(resume=value), config=config)
    return plan_view(project_id, task_id)


def plan_view(project_id: str, task_id: str) -> dict:
    """What a person needs to see: status, what is pending, and the plan so far."""
    snapshot = _plan_graph().get_state(_config(project_id, task_id))
    values = snapshot.values or {}
    pending = None
    if snapshot.tasks and snapshot.tasks[0].interrupts:
        pending = snapshot.tasks[0].interrupts[0].value

    if not values:
        status = "not_started"
    elif pending and pending.get("kind") == "questions":
        status = "needs_answers"
    elif pending and pending.get("kind") == "approval":
        status = "needs_approval"
    elif values.get("decision") == "reject":
        status = "rejected"
    elif values.get("decision") == "approve":
        status = "approved"
    elif values.get("decision") == "auto":
        status = "ready"
    else:
        status = "in_progress"

    return {
        "task_id": task_id,
        "status": status,
        "pending": pending,
        "requirements": values.get("requirements", []),
        "design": values.get("design"),
        "risk_tier": values.get("risk_tier"),
    }
