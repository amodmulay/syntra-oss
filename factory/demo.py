"""A live demo run, started from the control room.

One run creates a new task on the demo project, plans it, and codes it. Each graph step
adds events to the live feed while it runs, so a person watching the control room sees the
factory work. A run never merges or deploys anything: its branch stays a branch.

Only one run can be active at a time. The result of each step is recorded, including
failures, so the page shows what happened rather than a fake success.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

PROJECT = "demo-alpha"
BODY = (
    "When a user greets someone, the greeting must include their name and end with an "
    "exclamation mark, so it reads naturally on screen."
)

_lock = threading.Lock()
_state: dict = {"running": False, "runs": []}


class DemoBusy(Exception):
    pass


def status() -> dict:
    with _lock:
        return {"running": _state["running"], "runs": list(_state["runs"][-10:])}


def _record(run: dict, step: str, ok: bool, detail: str) -> None:
    run["steps"].append({"step": step, "ok": ok, "detail": detail, "ts": _now()})


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _changes(stamp: int) -> list[dict]:
    module = f"greet_{stamp}"
    return [
        {"path": f"{module}.py",
         "content": f'def greet(name):\n    return f"Good day, {{name}}, run {stamp}!"\n'},
        {"path": f"test_{module}.py",
         "content": (f"from {module} import greet\n\n\ndef test_greet():\n"
                     f'    assert greet("Ada").startswith("Good day, Ada")\n')},
    ]


def _execute(run: dict, stamp: int) -> None:
    # Imported here: the API imports this module, so a top-level import would be circular.
    from factory import api

    try:
        task = api.create_task(PROJECT, api.TaskIn(
            source="rest", title=f"Add greeting variant {stamp}", body=BODY))
        run["task_id"] = task["id"]
        _record(run, "intake", True, f"task {task['id']}, risk {task['risk_tier']}")

        plan = api.start_task_plan(PROJECT, task["id"])
        plan_ok = plan.get("status") == "ready"
        _record(run, "plan", plan_ok, f"plan status {plan.get('status')}")
        if not plan_ok:
            return

        code = api.start_task_code(PROJECT, task["id"], api.CodeIn(
            changes=[api.FileChange(**c) for c in _changes(stamp)]))
        code_ok = code.get("status") == "committed"
        _record(run, "code", code_ok, f"code status {code.get('status')}")
        run["outcome"] = "coded" if code_ok else "stopped"
    except Exception as exc:  # the page shows the failure; nothing is hidden
        _record(run, "error", False, f"{type(exc).__name__}: {str(exc)[:300]}")
        run["outcome"] = "failed"


def start() -> dict:
    """Start one run in the background. Raises DemoBusy if one is already running."""
    with _lock:
        if _state["running"]:
            raise DemoBusy("a demo run is already running")
        stamp = int(time.time())
        run = {"id": f"demo-{stamp}", "started": _now(), "steps": [], "outcome": "running", "task_id": None}
        _state["running"] = True
        _state["runs"].append(run)

    def worker() -> None:
        try:
            _execute(run, stamp)
        finally:
            run["finished"] = _now()
            with _lock:
                _state["running"] = False

    threading.Thread(target=worker, name=run["id"], daemon=True).start()
    return run
