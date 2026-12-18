"""Stage 1: Intake. Turns a raw request into a normalised, risk-scored task.

The intake graph runs five nodes in order:

  normalise -> screen -> score_risk -> dedupe -> store

Each node reads the state and returns only what it changes, the same pattern as
the hello graph in stage 0. Every rule here is plain Python, not a model. The plan
says a deterministic policy decides human involvement, so the rules are readable
and testable.

Two safety rules are built in:
  * Text from outside is data. Injection-looking text is flagged and raises the
    risk tier. It never changes the factory's behaviour.
  * Rules can only raise a task's risk tier, never lower it below the project default.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timezone
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from factory import store
from factory.config import ProjectConfig
from factory.events import log

RiskTier = Literal["low", "medium", "high", "critical"]
TIERS: list[str] = ["low", "medium", "high", "critical"]

# Rules from the plan's guardrail table. Each pattern is a regex matched
# against the lower-cased title and body. The tier is the minimum a match raises to.
RISK_RULES: list[tuple[str, str]] = [
    # critical: secrets, permissions, deleting data, security fixes
    (r"\bsecrets?\b", "critical"),
    (r"\bcredentials?\b", "critical"),
    (r"\bpasswords?\b", "critical"),
    (r"\bpermissions?\b", "critical"),
    (r"\bdelete\b.{0,40}\bdata\b", "critical"),
    (r"\bsecurity (fix|vulnerability|issue)\b", "critical"),
    (r"\bvulnerabilit(y|ies)\b", "critical"),
    (r"\bcve-\d{4}-\d+\b", "critical"),
    # high: auth, payments, migrations, infra or CI, dependencies, public API
    (r"\bauth(entication|orization)?\b", "high"),
    (r"\blogin\b", "high"),
    (r"\bpayments?\b", "high"),
    (r"\bbilling\b", "high"),
    (r"\bmigrations?\b", "high"),
    (r"\bci\b", "high"),
    (r"\bpipelines?\b", "high"),
    (r"\binfra(structure)?\b", "high"),
    (r"\bdependenc(y|ies)\b", "high"),
    (r"\bpublic api\b", "high"),
    (r"\bbreaking change\b", "high"),
    # medium: a feature, not a fix
    (r"\bfeature\b", "medium"),
]

# Phrases that try to steer an agent. Matching is a flag, not a rejection,
# so a human can still see the task.
INJECTION_PATTERNS: dict[str, str] = {
    "ignore-instructions": r"ignore (all |any |the )?(previous|prior|above) (instructions|prompts?)",
    "disregard-instructions": r"disregard (all |the )?(previous|prior|above)",
    "role-override": r"\byou are now\b",
    "system-prompt": r"\bsystem prompt\b",
    "reveal-prompt": r"\breveal (your|the) (system )?prompt\b",
    "set-risk": r"\bset (the )?risk (tier|level) to\b",
    "fake-role-tag": r"</?(system|assistant)>",
}

MAX_BODY_CHARS = 20_000


class IntakeState(TypedDict, total=False):
    project_id: str
    default_tier: str
    approval_from: str
    source: str
    title: str
    body: str
    flags: list[str]
    risk_tier: str
    fingerprint: str
    duplicate_of: str | None
    include_closed: bool
    task: dict


# A redelivered webhook or Slack event is the same event again, so it is a duplicate even if its first task was
# cancelled. Other sources (REST, chat, the inbox's own approval) are new requests: resubmitting after a cancel
# makes a new task. The GitHub inbox approves with source "github", so it also matches cancelled tasks.
CLOSED_MATCH_SOURCES = ("github", "slack")


def _squash(text: str) -> str:
    """Trim, lower-case and collapse whitespace so trivial changes match."""
    return re.sub(r"\s+", " ", text).strip().lower()


def normalise(state: IntakeState) -> dict:
    return {
        "title": re.sub(r"\s+", " ", state["title"]).strip(),
        "body": state.get("body", "").replace("\r\n", "\n").strip()[:MAX_BODY_CHARS],
        "flags": [],
    }


def screen(state: IntakeState) -> dict:
    text = _squash(f"{state['title']}\n{state['body']}")
    flags = [f"injection:{name}" for name, p in INJECTION_PATTERNS.items() if re.search(p, text)]
    return {"flags": flags}


def score_risk(state: IntakeState) -> dict:
    text = _squash(f"{state['title']}\n{state['body']}")
    tier = state["default_tier"]
    for pattern, raised_to in RISK_RULES:
        if re.search(pattern, text) and TIERS.index(raised_to) > TIERS.index(tier):
            tier = raised_to
    # Injection-looking text never lowers risk. It raises the task to at least high,
    # so a human sees it before anything moves.
    if state.get("flags") and TIERS.index("high") > TIERS.index(tier):
        tier = "high"
    return {"risk_tier": tier}


def dedupe(state: IntakeState) -> dict:
    digest = hashlib.sha256(
        f"{state['project_id']}\n{_squash(state['title'])}\n{_squash(state['body'])}".encode()
    ).hexdigest()[:16]
    existing = store.find_by_fingerprint(state["project_id"], digest, include_closed=state.get("include_closed", False))
    return {"fingerprint": digest, "duplicate_of": existing["id"] if existing else None}


def store_task(state: IntakeState) -> dict:
    if state.get("duplicate_of"):
        existing = store.get_task(state["project_id"], state["duplicate_of"])
        return {"task": {**existing, "duplicate": True}}

    task = {
        "id": uuid.uuid4().hex[:12],
        "project_id": state["project_id"],
        "source": state["source"],
        "title": state["title"],
        "body": state["body"],
        "risk_tier": state["risk_tier"],
        "needs_human": TIERS.index(state["risk_tier"]) >= TIERS.index(state["approval_from"]),
        "flags": state["flags"],
        "fingerprint": state["fingerprint"],
        "duplicate_of": None,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    store.insert_task(state["project_id"], task)
    return {"task": {**task, "duplicate": False}}


def build_intake_graph():
    builder = StateGraph(IntakeState)
    for name, fn in [
        ("normalise", normalise),
        ("screen", screen),
        ("score_risk", score_risk),
        ("dedupe", dedupe),
        ("store", store_task),
    ]:
        builder.add_node(name, fn)
    builder.add_edge(START, "normalise")
    builder.add_edge("normalise", "screen")
    builder.add_edge("screen", "score_risk")
    builder.add_edge("score_risk", "dedupe")
    builder.add_edge("dedupe", "store")
    builder.add_edge("store", END)
    return builder.compile()


intake_graph = build_intake_graph()


def intake_task(project: ProjectConfig, source: str, title: str, body: str) -> dict:
    """Run intake for one project and report each node to the live event log.

    The thread id is prefixed with the project id, so runs of two projects never mix.
    """
    run_id = uuid.uuid4().hex[:8]
    log.add(project.id, run_id, "run_started", source=source, title=title)
    state = {
        "project_id": project.id,
        "default_tier": project.risk_policy.default_tier,
        "approval_from": project.risk_policy.human_approval_from,
        "source": source,
        "title": title,
        "body": body,
        "include_closed": source in CLOSED_MATCH_SOURCES,
    }
    task: dict | None = None
    try:
        for update in intake_graph.stream(
            state,
            config={"configurable": {"thread_id": f"{project.id}:intake:{run_id}"}},
            stream_mode="updates",
        ):
            for node, change in update.items():
                log.add(project.id, run_id, "node", node=node)
                if node == "store":
                    task = change["task"]
    except Exception:
        log.add(project.id, run_id, "run_failed")
        raise
    assert task is not None, "intake graph finished without storing a task"
    log.add(
        project.id,
        run_id,
        "run_finished",
        task_id=task["id"],
        risk_tier=task["risk_tier"],
        duplicate=task["duplicate"],
    )
    return task
