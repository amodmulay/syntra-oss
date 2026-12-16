"""Stage 0 hello graph: the smallest LangGraph that shows the shape of the factory.

A graph is a set of nodes (functions) joined by edges. Each node reads the shared
state and returns only the fields it changes. LangGraph merges those changes and
passes the new state to the next node. Stage 1 and later replace this toy with
real phases (intake, requirements, design, code, ...).
"""

from __future__ import annotations

from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from factory.config import ProjectConfig


class HelloState(TypedDict, total=False):
    project_id: str
    project_name: str
    message: str


def greet(state: HelloState) -> dict:
    """One node: turn the project id into a greeting."""
    name = state.get("project_name", state["project_id"])
    return {"message": f"Hello from the factory, project '{name}'."}


def build_hello_graph():
    builder = StateGraph(HelloState)
    builder.add_node("greet", greet)
    builder.add_edge(START, "greet")
    builder.add_edge("greet", END)
    return builder.compile()


hello_graph = build_hello_graph()


def run_hello(project: ProjectConfig) -> dict:
    """Run the graph for one project.

    The thread_id is prefixed with the project id so that a later stage's
    checkpoints can never mix two projects. Stage 0 has no checkpointer yet, but
    the naming rule is set now, as the plan requires.
    """
    thread_id = f"{project.id}:hello"
    return hello_graph.invoke(
        {"project_id": project.id, "project_name": project.name},
        config={"configurable": {"thread_id": thread_id}},
    )
