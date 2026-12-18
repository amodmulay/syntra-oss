"""Chat: a person tells the factory, in plain words, what to build.

The message becomes an ordinary task (source "chat") that goes through intake, so it gets the same
screening, risk scoring and de-duplication as a ticket. The task then follows the project's
playbook like any other. The reply is built here from the task and the playbook, not by a model,
so what the factory says about itself is always what it will do. The message is data: it can
raise a risk flag at intake, but it cannot approve, skip a step or change a tier.
"""

from __future__ import annotations

import re
import threading

from factory import pipeline
from factory import playbook as playbook_mod
from factory.config import ProjectConfig
from factory.events import log
from factory.intake import MAX_BODY_CHARS, intake_task

TITLE_CHARS = 100


class ChatError(ValueError):
    pass


def _title(message: str) -> str:
    first = re.split(r"(?<=[.!?])\s|\n", message.strip(), maxsplit=1)[0].strip()
    first = re.sub(r"\s+", " ", first)
    return first if len(first) <= TITLE_CHARS else first[: TITLE_CHARS - 1].rstrip() + "…"


def _run(project_id: str, task_id: str) -> None:
    try:
        pipeline.run_once(project_id, task_id)
    except pipeline.PipelineBusy:
        pass  # a pass is running; the next one (or autorun) picks the task up
    except Exception as exc:
        log.add(project_id, task_id, "pipeline_error", error=f"{type(exc).__name__}: {str(exc)[:200]}")


def send(project: ProjectConfig, message: str, run: bool = True) -> dict:
    """Open a task from a chat message and, if `run`, start walking it in the background."""
    message = (message or "").strip()
    if not message:
        raise ChatError("say what you want built")
    if len(message) > MAX_BODY_CHARS:
        raise ChatError(f"keep the message under {MAX_BODY_CHARS} characters")
    try:
        book, origin = playbook_mod.load_for(project.id)
    except playbook_mod.PlaybookError as exc:
        raise ChatError(f"the project's playbook is invalid: {exc}") from exc
    task = intake_task(project, "chat", _title(message), message)
    path = " -> ".join(book.step_ids())
    if task.get("duplicate"):
        reply = f"That matches task {task['duplicate_of']}, which is already open, so I did not start a new one."
        started = False
    else:
        started = bool(run)
        reply = (f"Opened task {task['id']} (risk {task['risk_tier']}). It follows the {book.name} playbook: {path}. "
                 + ("I am starting it now; it will stop and ask when a step needs a person."
                    if started else "It will run on the next pipeline pass."))
        if task.get("needs_human"):
            reply += " It was flagged, so a person has to look at it before it goes far."
    log.add(project.id, task["id"], "chat", status="opened", task_id=task["id"])
    if started:
        threading.Thread(target=_run, args=(project.id, task["id"]), name="factory-chat-run", daemon=True).start()
    return {"task": task, "reply": reply, "started": started, "playbook": book.name, "playbook_source": origin}
