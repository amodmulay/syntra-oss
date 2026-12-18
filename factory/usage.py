"""Who used which model, how many tokens, and what it cost, from the usage ledger.

Each project keeps its own ledger (table llm_usage in its own SQLite file). This module reads
one project or all of them and adds the rows up. A call to a model with no price has cost None;
it is counted as a call and its tokens are counted, but it adds nothing to the dollar total, and
`unpriced_calls` says how many there were, so a total is never presented as complete when it is not.
"""

from __future__ import annotations

from factory import store
from factory.config import load_projects


def _add(bucket: dict, row: dict) -> None:
    bucket["calls"] += 1
    bucket["tokens_in"] += row["tokens_in"]
    bucket["tokens_out"] += row["tokens_out"]
    if row["cost_usd"] is None:
        bucket["unpriced_calls"] += 1
    else:
        bucket["cost_usd"] = round(bucket["cost_usd"] + row["cost_usd"], 8)


def _empty(**keys) -> dict:
    return {**keys, "calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "unpriced_calls": 0}


def summary(project_id: str | None = None, recent: int = 25) -> dict:
    projects = load_projects()
    if project_id is not None and project_id not in projects:
        raise KeyError(project_id)
    ids = [project_id] if project_id else sorted(projects)

    total = _empty()
    by_project: dict[str, dict] = {}
    by_model: dict[tuple, dict] = {}
    by_task: dict[tuple, dict] = {}
    by_stage: dict[str, dict] = {}
    by_agent: dict[str, dict] = {}
    rows: list[dict] = []

    for pid in ids:
        titles = {t["id"]: t["title"] for t in store.list_tasks(pid)}
        budget = projects[pid].token_budget_per_task
        for row in store.list_usage(pid):
            row = {**row, "project_id": pid}
            rows.append(row)
            _add(total, row)
            _add(by_project.setdefault(pid, _empty(project_id=pid)), row)
            _add(by_model.setdefault((row["model"], row["mode"]), _empty(model=row["model"], mode=row["mode"])), row)
            _add(by_stage.setdefault(row["stage"] or "unattributed", _empty(stage=row["stage"] or "unattributed")), row)
            _add(by_agent.setdefault(row["agent"] or "unattributed", _empty(agent=row["agent"] or "unattributed")), row)
            task_key = (pid, row["task_id"] or "unattributed")
            bucket = by_task.setdefault(task_key, _empty(
                project_id=pid, task_id=task_key[1], title=titles.get(task_key[1], ""),
                budget_tokens=budget, models=set()))
            _add(bucket, row)
            bucket["models"].add(row["model"])

    tasks = sorted(by_task.values(), key=lambda b: (b["cost_usd"], b["tokens_in"] + b["tokens_out"]), reverse=True)
    for t in tasks:
        t["models"] = sorted(t["models"])
        t["over_budget"] = (t["tokens_in"] + t["tokens_out"]) > t["budget_tokens"]
    rows.sort(key=lambda r: (r["ts"], r["id"]), reverse=True)
    return {
        "project_id": project_id,
        "total": total,
        "by_project": sorted(by_project.values(), key=lambda b: b["cost_usd"], reverse=True),
        "by_model": sorted(by_model.values(), key=lambda b: b["cost_usd"], reverse=True),
        "by_task": tasks,
        "by_stage": sorted(by_stage.values(), key=lambda b: b["cost_usd"], reverse=True),
        "by_agent": sorted(by_agent.values(), key=lambda b: b["cost_usd"], reverse=True),
        "recent": rows[:recent],
    }
