"""Stage 4: Code. Apply changes in parallel, test them, fix them, commit once they pass.

The code graph:

  prepare -> (fan-out) coder x N -> test -> commit            tests pass
                                       \\-> fixer -> (fan-out) ...   tests fail, attempts left
                                        \\-> escalate               three attempts used

* prepare: makes the task's worktree and branch.
* fan-out: one `coder` run per file change, in parallel, using LangGraph's Send.
* test: runs pytest in the worktree.
* fixer: PAUSES with interrupt() and waits for a corrected set of changes.
* escalate: after MAX_ATTEMPTS failed test runs, the task goes to a human.

The coder is not a model yet. The changes come from whoever calls the API: a person,
a script, or later the LLM coder. The graph, the loop limit and the commit rule do not
change when the LLM arrives.
"""

from __future__ import annotations

import operator
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, Send, interrupt

from factory import checkpoints, sandbox, workspace

MAX_ATTEMPTS = 3


class CodeState(TypedDict, total=False):
    project_id: str
    task_id: str
    changes: list[dict]
    worktree: str
    attempts: int
    test_passed: bool
    test_output: str
    written: Annotated[list[str], operator.add]
    commit: str
    status: str


def prepare(state: CodeState) -> dict:
    path = workspace.create_worktree(state["project_id"], state["task_id"])
    return {"worktree": str(path), "attempts": 0}


def fan_out(state: CodeState) -> list[Send]:
    """One parallel coder run per change. Each run gets only its own change."""
    return [Send("coder", {"worktree": state["worktree"], "change": c}) for c in state["changes"]]


def coder(arg: dict[str, Any]) -> dict:
    written = workspace.write_change(Path(arg["worktree"]), arg["change"])
    return {"written": [written]}


def test(state: CodeState) -> dict:
    passed, output = sandbox.run_tests(Path(state["worktree"]))
    return {"test_passed": passed, "test_output": output, "attempts": state.get("attempts", 0) + 1}


def after_test(state: CodeState) -> str:
    if state["test_passed"]:
        return "commit"
    if state["attempts"] >= MAX_ATTEMPTS:
        return "escalate"
    return "fixer"


def fixer(state: CodeState) -> dict:
    # Pauses here. The resume value is a new list of changes from the person or coder.
    changes = interrupt(
        {"kind": "fix", "attempt": state["attempts"], "test_output": state["test_output"]}
    )
    return {"changes": [dict(c) for c in changes]}


def commit(state: CodeState) -> dict:
    sha = workspace.commit_all(
        Path(state["worktree"]), f"Task {state['task_id']}: change passes tests"
    )
    return {"commit": sha, "status": "committed"}


def escalate(state: CodeState) -> dict:
    return {"status": "escalated"}


def _build(checkpointer):
    builder = StateGraph(CodeState)
    for name, fn in [
        ("prepare", prepare),
        ("coder", coder),
        ("test", test),
        ("fixer", fixer),
        ("commit", commit),
        ("escalate", escalate),
    ]:
        builder.add_node(name, fn)
    builder.add_edge(START, "prepare")
    builder.add_conditional_edges("prepare", fan_out, ["coder"])
    builder.add_conditional_edges("fixer", fan_out, ["coder"])
    builder.add_edge("coder", "test")
    builder.add_conditional_edges("test", after_test, ["commit", "fixer", "escalate"])
    builder.add_edge("commit", END)
    builder.add_edge("escalate", END)
    return builder.compile(checkpointer=checkpointer)


def _code_graph():
    return checkpoints.compiled("code", _build)


def _config(project_id: str, task_id: str) -> dict:
    return {"configurable": {"thread_id": f"{project_id}:code:{task_id}"}}


def start_code(project_id: str, task_id: str, changes: list[dict]) -> dict:
    config = _config(project_id, task_id)
    if _code_graph().get_state(config).values:
        return code_view(project_id, task_id)
    _code_graph().invoke({"project_id": project_id, "task_id": task_id, "changes": changes}, config)
    return code_view(project_id, task_id)


def resume_code(project_id: str, task_id: str, changes: list[dict]) -> dict:
    config = _config(project_id, task_id)
    if not _code_graph().get_state(config).next:
        raise ValueError("this task is not waiting for a fix")
    _code_graph().invoke(Command(resume=changes), config)
    return code_view(project_id, task_id)


def code_view(project_id: str, task_id: str) -> dict:
    snapshot = _code_graph().get_state(_config(project_id, task_id))
    values = snapshot.values or {}
    pending = None
    if snapshot.tasks and snapshot.tasks[0].interrupts:
        pending = snapshot.tasks[0].interrupts[0].value

    if not values:
        status = "not_started"
    elif pending:
        status = "needs_fix"
    else:
        status = values.get("status", "in_progress")

    return {
        "task_id": task_id,
        "status": status,
        "pending": pending,
        "attempts": values.get("attempts", 0),
        "branch": f"factory/{task_id}" if values else None,
        "commit": values.get("commit"),
        "written": sorted(set(values.get("written", []))),
    }
