"""Tiny FastAPI app for stage 0.

Routes:
  GET  /health                       -> is the factory up?
  GET  /projects                     -> every project loaded from projects/
  GET  /projects/{id}                -> one project's config
  POST /projects/{id}/hello          -> run the hello graph for that project
"""

from __future__ import annotations

import json

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse

from typing import Literal

from typing import Annotated

from pydantic import BaseModel, Field, ValidationError

from factory import __version__, adapters, github_issues, store
from factory.config import GITHUB_LABEL_PATTERN, GITHUB_REPO_PATTERN, ProjectConfig, ProjectExists, create_project, load_projects
from factory.graph import run_hello
from factory import agent as agent_mod
from factory import chat, code_phase, coder, deploy, llm, localllm, observe, pipeline, playbook, review, telemetry, usage, workspace
from factory import plan as plan_mod
from factory.events import log
from factory.intake import MAX_BODY_CHARS, intake_graph, intake_task
from factory.specs import load_agents

Source = Literal["rest", "github", "slack", "email", "linear", "jira"]


class TaskIn(BaseModel):
    """What a source sends. Only these fields are accepted; everything else is ignored."""

    source: Source = "rest"
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=MAX_BODY_CHARS)

app = FastAPI(title="Syntra OSS", version=__version__)


def _projects() -> dict[str, ProjectConfig]:
    # Re-read on every call so editing a project.yaml shows up without restart.
    return load_projects()


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.get("/projects")
def list_projects() -> list[dict]:
    return [p.model_dump() for p in _projects().values()]


class ProjectIn(BaseModel):
    """What a person sends to create a project. Only these fields are accepted."""

    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,39}$")
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    default_tier: Literal["low", "medium", "high", "critical"] = "low"
    human_approval_from: Literal["low", "medium", "high", "critical"] = "high"
    token_budget_per_task: int = Field(default=100_000, gt=0, le=10_000_000)
    github_repo: str | None = Field(default=None, pattern=GITHUB_REPO_PATTERN)
    github_labels: list[Annotated[str, Field(min_length=1, max_length=50, pattern=GITHUB_LABEL_PATTERN)]] | None = Field(default=None, min_length=1, max_length=20)


@app.post("/projects", status_code=201)
def new_project(payload: ProjectIn) -> dict:
    """Create a project: its folder and project.yaml. Its data files appear on first use."""
    fields = {
        "id": payload.id, "name": payload.name, "description": payload.description,
        "risk_policy": {"default_tier": payload.default_tier,
                        "human_approval_from": payload.human_approval_from},
        "token_budget_per_task": payload.token_budget_per_task,
    }
    if payload.github_repo:
        fields["github"] = {"repo": payload.github_repo, "labels": payload.github_labels or ["factory"]}
    elif payload.github_labels:
        raise HTTPException(status_code=422, detail="github_labels needs github_repo")
    try:
        project = create_project(fields)
    except ProjectExists as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc.errors()[0]["msg"])) from exc
    playbook.init_project(project.id)  # its own copy of the default playbook
    log.add(project.id, project.id, "project_created", status="created")
    return project.model_dump()


@app.get("/projects/{project_id}")
def get_project(project_id: str) -> dict:
    project = _projects().get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"unknown project '{project_id}'")
    return project.model_dump()


@app.post("/projects/{project_id}/hello")
def hello(project_id: str) -> dict:
    project = _projects().get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"unknown project '{project_id}'")
    result = run_hello(project)
    return {"project": project_id, "message": result["message"]}


def _require_project(project_id: str) -> ProjectConfig:
    project = _projects().get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"unknown project '{project_id}'")
    return project


@app.post("/projects/{project_id}/tasks", status_code=201)
def create_task(project_id: str, payload: TaskIn) -> dict:
    """Intake: normalise, screen, score risk, dedupe and store one task."""
    project = _require_project(project_id)
    return intake_task(project, payload.source, payload.title, payload.body)


@app.get("/projects/{project_id}/tasks")
def list_tasks(project_id: str) -> list[dict]:
    _require_project(project_id)
    return store.list_tasks(project_id)


@app.get("/projects/{project_id}/tasks/{task_id}")
def get_task(project_id: str, task_id: str) -> dict:
    _require_project(project_id)
    task = store.get_task(project_id, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"unknown task '{task_id}'")
    return task


def _secret_or_503(project_id: str) -> str:
    secret = adapters.secret_for(project_id)
    if secret is None:
        raise HTTPException(status_code=503, detail="webhook secret not set for this project")
    return secret


@app.post("/webhooks/github/{project_id}")
async def github_webhook(project_id: str, request: Request) -> dict:
    """GitHub Issues. Verifies the signature, then runs intake for issue events."""
    project = _require_project(project_id)
    secret = _secret_or_503(project_id)
    body = await request.body()
    if not adapters.verify_github(secret, body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=401, detail="bad signature")
    try:
        fields = adapters.github_issue_to_task(
            request.headers.get("X-GitHub-Event", ""), json.loads(body or b"{}")
        )
    except (adapters.AdapterError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if fields is None:
        return {"ignored": True}
    return intake_task(project, fields["source"], fields["title"], fields["body"])


@app.post("/webhooks/slack/{project_id}")
async def slack_webhook(project_id: str, request: Request) -> dict:
    """Slack Events API. Answers the URL check, then runs intake for message events."""
    project = _require_project(project_id)
    secret = _secret_or_503(project_id)
    body = await request.body()
    if not adapters.verify_slack(
        secret,
        body,
        request.headers.get("X-Slack-Request-Timestamp"),
        request.headers.get("X-Slack-Signature"),
    ):
        raise HTTPException(status_code=401, detail="bad signature")
    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="body is not JSON") from exc
    if payload.get("type") == "url_verification":
        return {"challenge": payload.get("challenge")}
    fields = adapters.slack_event_to_task(payload)
    if fields is None:
        return {"ignored": True}
    return intake_task(project, fields["source"], fields["title"], fields["body"])


@app.get("/agents")
def list_agents() -> list[dict]:
    """Every agent spec in agents/. Read-only for now."""
    return [spec.model_dump() for spec in load_agents().values()]


# --- Stage 3: requirements and design, with human gates ---


class AnswersIn(BaseModel):
    answers: list[str] = Field(min_length=1, max_length=10)


class DecisionIn(BaseModel):
    decision: Literal["approve", "reject"]


def _ev(project_id: str, kind: str, result: dict, run_id: str | None = None) -> dict:
    """Publish a state change to the control room's event log, then return the result unchanged."""
    if run_id is None and kind == "review" and result.get("number") is not None:
        run_id = f"pr-{result['number']}"
    if run_id is None:
        if result.get("task_id"):
            run_id = result["task_id"]
        elif result.get("number") is not None:
            run_id = f"pr-{result['number']}"
        elif result.get("release_id"):
            run_id = f"deploy-{result['release_id']}"
        else:
            run_id = kind
    summary = {k: result[k] for k in ("status", "number", "release_id", "task_id") if k in result}
    log.add(project_id, run_id, kind, **summary)
    return result


def _require_task(project_id: str, task_id: str) -> dict:
    _require_project(project_id)
    task = store.get_task(project_id, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"unknown task '{task_id}'")
    return task


def _action_tier(project_id: str, action: str) -> str | None:
    """The model tier the project's playbook gives this action's steps, so API calls match the pipeline."""
    try:
        return playbook.tier_for_action(project_id, action)
    except playbook.PlaybookError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/projects/{project_id}/tasks/{task_id}/plan", status_code=201)
def start_task_plan(project_id: str, task_id: str) -> dict:
    project = _require_project(project_id)
    task = _require_task(project_id, task_id)
    with agent_mod.tier_override(_action_tier(project_id, "plan")):
        view = plan_mod.start_plan(project_id, task, project.risk_policy.human_approval_from)
    return _ev(project_id, "plan", view)


@app.get("/projects/{project_id}/tasks/{task_id}/plan")
def get_task_plan(project_id: str, task_id: str) -> dict:
    _require_task(project_id, task_id)
    return plan_mod.plan_view(project_id, task_id)


@app.post("/projects/{project_id}/tasks/{task_id}/plan/answers")
def answer_questions(project_id: str, task_id: str, payload: AnswersIn) -> dict:
    _require_task(project_id, task_id)
    tier = _action_tier(project_id, "plan")  # the answers resume the design step, which calls the architect
    try:
        with agent_mod.tier_override(tier):
            view = plan_mod.resume_plan(project_id, task_id, payload.answers)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _ev(project_id, "plan", view)


@app.post("/projects/{project_id}/tasks/{task_id}/plan/decision")
def decide(project_id: str, task_id: str, payload: DecisionIn) -> dict:
    _require_task(project_id, task_id)
    try:
        return _ev(project_id, "plan", plan_mod.resume_plan(project_id, task_id, payload.decision))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# --- Stage 4: code, tests and fixes in a worktree ---


class FileChange(BaseModel):
    path: str = Field(min_length=1, max_length=200)
    content: str = Field(max_length=50_000)


class CodeIn(BaseModel):
    changes: list[FileChange] = Field(min_length=1, max_length=20)


def _require_approved_plan(project_id: str, task_id: str) -> None:
    status = plan_mod.plan_view(project_id, task_id)["status"]
    if status not in ("ready", "approved"):
        raise HTTPException(status_code=409, detail=f"plan is '{status}'; it must be ready or approved")


def _checked_changes(payload: CodeIn) -> list[dict]:
    """Reject bad paths before the graph runs, so the graph never sees them."""
    changes = [c.model_dump() for c in payload.changes]
    try:
        for change in changes:
            workspace.check_relative(change["path"])
    except workspace.WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return changes


@app.post("/projects/{project_id}/tasks/{task_id}/code", status_code=201)
def start_task_code(project_id: str, task_id: str, payload: CodeIn) -> dict:
    _require_task(project_id, task_id)
    _require_approved_plan(project_id, task_id)
    return _ev(project_id, "code", code_phase.start_code(project_id, task_id, _checked_changes(payload)))


@app.get("/projects/{project_id}/tasks/{task_id}/code")
def get_task_code(project_id: str, task_id: str) -> dict:
    _require_task(project_id, task_id)
    return code_phase.code_view(project_id, task_id)


@app.post("/projects/{project_id}/tasks/{task_id}/code/generate", status_code=201)
def generate_task_code(project_id: str, task_id: str) -> dict:
    """The coder agent writes the change for an approved plan. Tests run as for any change."""
    task = _require_task(project_id, task_id)
    _require_approved_plan(project_id, task_id)
    requirements = plan_mod.plan_view(project_id, task_id)["requirements"]
    try:
        with agent_mod.tier_override(_action_tier(project_id, "code")):
            changes, run = coder.propose_changes(project_id, task, requirements)
    except llm.ModelUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"no model is ready: {exc}") from exc
    except coder.CoderError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    view = _ev(project_id, "code", code_phase.start_code(project_id, task_id, changes))
    return {**view, "agent": run}


@app.post("/projects/{project_id}/tasks/{task_id}/code/fix")
def fix_task_code(project_id: str, task_id: str, payload: CodeIn) -> dict:
    _require_task(project_id, task_id)
    changes = _checked_changes(payload)
    try:
        return _ev(project_id, "code", code_phase.resume_code(project_id, task_id, changes))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# --- Stage 5: review, pull requests and merge (local bare remote only) ---


class PRDecisionIn(BaseModel):
    decision: Literal["approve", "reject"]


def _review_call(fn, *args):
    try:
        return fn(*args)
    except review.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@app.post("/projects/{project_id}/tasks/{task_id}/pr", status_code=201)
def open_task_pr(project_id: str, task_id: str) -> dict:
    _require_task(project_id, task_id)
    if code_phase.code_view(project_id, task_id)["status"] != "committed":
        raise HTTPException(status_code=409, detail="the task's code is not committed yet")
    return _ev(project_id, "review", _review_call(review.open_pr, project_id, task_id))


@app.get("/projects/{project_id}/prs")
def list_task_prs(project_id: str) -> list[dict]:
    _require_project(project_id)
    return review.list_prs(project_id)


@app.get("/projects/{project_id}/prs/{number}")
def get_task_pr(project_id: str, number: int) -> dict:
    _require_project(project_id)
    return _review_call(review.get_pr, project_id, number)


@app.post("/projects/{project_id}/prs/{number}/review")
def rereview_pr(project_id: str, number: int) -> dict:
    _require_project(project_id)
    return _ev(project_id, "review", _review_call(review.review, project_id, number))


@app.post("/projects/{project_id}/prs/{number}/decision")
def decide_pr(project_id: str, number: int, payload: PRDecisionIn) -> dict:
    _require_project(project_id)
    return _ev(project_id, "review", _review_call(review.decide, project_id, number, payload.decision))


@app.post("/projects/{project_id}/prs/{number}/merge")
def merge_pr(project_id: str, number: int) -> dict:
    _require_project(project_id)
    return _ev(project_id, "review", _review_call(review.merge, project_id, number))


# --- Stage 6: build a release from main, deploy to staging, roll back on a failed smoke check ---


class EnvIn(BaseModel):
    env: str = "staging"


def _deploy_call(fn, *args):
    try:
        return fn(*args)
    except deploy.DeployError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@app.post("/projects/{project_id}/deployments", status_code=201)
def create_deployment(project_id: str, payload: EnvIn | None = None) -> dict:
    _require_project(project_id)
    env = payload.env if payload else "staging"
    return _ev(project_id, "deploy", _deploy_call(deploy.deploy, project_id, env))


@app.get("/projects/{project_id}/deployments")
def list_project_deployments(project_id: str) -> list[dict]:
    _require_project(project_id)
    return deploy.list_deployments(project_id)


@app.get("/projects/{project_id}/environments/{env}")
def get_environment(project_id: str, env: str) -> dict:
    _require_project(project_id)
    return _deploy_call(deploy.environment, project_id, env)


@app.post("/projects/{project_id}/environments/{env}/rollback")
def rollback_environment(project_id: str, env: str) -> dict:
    _require_project(project_id)
    return _ev(project_id, "deploy", _deploy_call(deploy.rollback, project_id, env))


# --- Stage 7: observe the live release, and turn reports into tasks ---


class FeedbackIn(BaseModel):
    env: str = "staging"
    text: str = Field(min_length=1, max_length=5000)


def _observe_call(fn, *args):
    try:
        return fn(*args)
    except (deploy.DeployError, observe.ObserveError) as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@app.post("/projects/{project_id}/environments/{env}/probe")
def probe_environment(project_id: str, env: str) -> dict:
    _require_project(project_id)
    return _ev(project_id, "observe", _observe_call(observe.probe, project_id, env))


@app.post("/projects/{project_id}/feedback", status_code=201)
def post_feedback(project_id: str, payload: FeedbackIn) -> dict:
    _require_project(project_id)
    return _ev(project_id, "observe", _observe_call(observe.feedback, project_id, payload.env, payload.text))


@app.get("/projects/{project_id}/observations")
def list_project_observations(project_id: str) -> list[dict]:
    _require_project(project_id)
    return observe.list_observations(project_id)


# --- Model routing: which backend each tier would use (no model is called yet) ---


@app.post("/demo/run", status_code=202)
def start_demo_run() -> dict:
    """Start one live demo run on the demo project. Only one runs at a time."""
    from factory import demo

    try:
        return demo.start()
    except demo.DemoBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/demo/status")
def demo_status() -> dict:
    from factory import demo

    return demo.status()

@app.get("/llm")
def llm_routes() -> dict:
    try:
        return llm.routes()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


class ProviderIn(BaseModel):
    provider: Literal["ollama", "anthropic", "none"]


@app.post("/llm/provider")
def switch_provider(payload: ProviderIn) -> dict:
    """Switch the backend for this server process (local ollama, the API, or none). Not saved."""
    llm.set_provider(payload.provider)
    return llm.routes()


def _local_call(fn):
    try:
        return fn()
    except localllm.LocalLLMError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@app.get("/llm/local")
def local_llm_status() -> dict:
    return localllm.status()


@app.post("/llm/local/start")
def local_llm_start() -> dict:
    return _local_call(localllm.start)


@app.post("/llm/local/stop")
def local_llm_stop() -> dict:
    return _local_call(localllm.stop)


@app.post("/llm/local/pull", status_code=202)
def local_llm_pull() -> dict:
    return _local_call(localllm.pull)


# --- Pipeline: every task through the whole lifecycle, automatically ---


class RunIn(BaseModel):
    project_id: str | None = None
    task_id: str | None = None


class AutorunIn(BaseModel):
    enabled: bool
    interval_seconds: float = Field(default=pipeline.DEFAULT_INTERVAL, ge=1, le=3600)


@app.get("/pipeline")
def pipeline_status() -> dict:
    return {**pipeline.worker_status(), "stages": list(pipeline.STAGES)}


@app.post("/pipeline/run", status_code=202)
def pipeline_run(payload: RunIn | None = None) -> dict:
    """Run one pass in the background: ingest inboxes, then advance every unfinished task."""
    payload = payload or RunIn()
    if payload.project_id:
        _require_project(payload.project_id)
    if pipeline.running():
        raise HTTPException(status_code=409, detail="a pipeline pass is already running")

    def work() -> None:
        try:
            pipeline.run_once(payload.project_id, payload.task_id)
        except pipeline.PipelineBusy:
            pass
        except Exception as exc:
            log.add(payload.project_id or "-", "pipeline", "pipeline_error", error=f"{type(exc).__name__}: {str(exc)[:200]}")

    import threading

    threading.Thread(target=work, name="factory-pipeline-pass", daemon=True).start()
    return {"started": True}


@app.post("/pipeline/autorun")
def pipeline_autorun(payload: AutorunIn) -> dict:
    """Turn the background pipeline on or off. Off by default; it never starts by itself."""
    if payload.enabled:
        return pipeline.start_worker(payload.interval_seconds)
    return pipeline.stop_worker()


@app.get("/projects/{project_id}/pipeline")
def project_pipeline(project_id: str) -> list[dict]:
    """Every task of the project with the state of each stage."""
    _require_project(project_id)
    return pipeline.project_view(project_id)


@app.get("/projects/{project_id}/connectors")
def project_connectors(project_id: str) -> dict:
    """Status of each connector for this project. Never shows a token, only whether one is set."""
    project = _require_project(project_id)
    return {"github": github_issues.status(project)}


@app.post("/projects/{project_id}/connectors/github/sync")
def sync_github(project_id: str) -> dict:
    """Read open, labelled GitHub issues now into the approval inbox. Creates no tasks; read-only toward GitHub."""
    project = _require_project(project_id)
    if pipeline.running():
        raise HTTPException(status_code=409, detail="a pipeline pass is already running")
    if project.github is None:
        raise HTTPException(status_code=422, detail="GitHub is not configured for this project (set github_repo)")
    try:
        return github_issues.sync(project)
    except github_issues.ConnectorError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


class InboxDecisionIn(BaseModel):
    comment: str = Field(default="", max_length=2000)


def _inbox_call(fn, *args):
    try:
        return fn(*args)
    except github_issues.InboxError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@app.get("/projects/{project_id}/connectors/github/inbox")
def github_inbox(project_id: str, status: Literal["pending", "approved", "rejected", "all"] = "pending") -> list[dict]:
    """Issues waiting for a decision (default), or decided ones. Read-only."""
    _require_project(project_id)
    return store.inbox_list(project_id, None if status == "all" else status)


@app.post("/projects/{project_id}/connectors/github/inbox/{item_id}/approve")
def approve_github_item(project_id: str, item_id: int, payload: InboxDecisionIn | None = None) -> dict:
    """Approve a pending issue: it becomes one task through intake, with the optional comment as a reviewer note."""
    project = _require_project(project_id)
    return _inbox_call(github_issues.approve, project, item_id, (payload or InboxDecisionIn()).comment)


@app.post("/projects/{project_id}/connectors/github/inbox/{item_id}/reject")
def reject_github_item(project_id: str, item_id: int, payload: InboxDecisionIn | None = None) -> dict:
    """Reject a pending issue. No task is created."""
    project = _require_project(project_id)
    return _inbox_call(github_issues.reject, project, item_id, (payload or InboxDecisionIn()).comment)


@app.post("/projects/{project_id}/tasks/{task_id}/step")
def step_task(project_id: str, task_id: str) -> dict:
    """Run exactly one not-yet-done playbook step for this task. Reads the playbook as saved right now."""
    _require_task(project_id, task_id)
    try:
        return pipeline.step_task(project_id, task_id)
    except pipeline.PipelineBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except playbook.PlaybookError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# --- Usage and telemetry: which task used which model, and what it cost ---


@app.get("/usage")
def usage_all(recent: int = 25) -> dict:
    return usage.summary(None, max(1, min(recent, 200)))


@app.get("/projects/{project_id}/usage")
def usage_project(project_id: str, recent: int = 25) -> dict:
    _require_project(project_id)
    return usage.summary(project_id, max(1, min(recent, 200)))


@app.get("/telemetry")
def telemetry_status() -> dict:
    return telemetry.status()


# --- Control room v1: a read-only view of the graph and its live events ---


@app.get("/graphs/intake")
def intake_graph_view() -> dict:
    """The intake graph's nodes and edges, generated from the real compiled graph."""
    graph = intake_graph.get_graph()
    return {
        "nodes": list(graph.nodes),
        "edges": [{"source": e.source, "target": e.target} for e in graph.edges],
    }


@app.get("/events")
def events_list(after: int = 0) -> list[dict]:
    """Events with seq greater than `after`. Poll this if SSE is not available."""
    return log.since(after)


def _event_stream(after: int):
    seq = after
    while True:
        events = log.wait_for(seq, timeout=15)
        if not events:
            yield ": keep-alive\n\n"  # comment line; keeps proxies from closing the stream
            continue
        for event in events:
            seq = event["seq"]
            yield f"data: {json.dumps(event)}\n\n"


@app.get("/events/stream")
def events_stream(after: int = 0) -> StreamingResponse:
    """Server-Sent Events: each new event is pushed as it happens."""
    return StreamingResponse(
        _event_stream(after),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/control-room")
def control_room() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "control_room.html")


@app.get("/factory-room")
def factory_room() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "factory_room.html")


# --- Playbooks and chat ---


class PlaybookIn(BaseModel):
    yaml: str = Field(min_length=1, max_length=20_000)


class PlaybookModelsIn(BaseModel):
    # step id -> model tier (local, standard, premium, frontier), or null for the agent's own tier
    steps: dict[str, str | None] = Field(default_factory=dict, max_length=playbook.MAX_STEPS)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=20_000)
    run: bool = True


def _playbook_payload(project_id: str | None) -> dict:
    try:
        if project_id is None:
            book, origin, path = playbook.load_default(), "default", playbook.DEFAULT_FILE
        else:
            book, origin = playbook.load_for(project_id)
            path = playbook.project_file(project_id) if origin == "project" else playbook.DEFAULT_FILE
    except playbook.PlaybookError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"source": origin, "playbook": book.view(), "yaml": path.read_text(encoding="utf-8"),
            "actions": list(playbook.ACTIONS)}


@app.get("/playbook")
def default_playbook() -> dict:
    """The factory-wide default playbook."""
    return _playbook_payload(None)


@app.get("/projects/{project_id}/playbook")
def project_playbook(project_id: str) -> dict:
    _require_project(project_id)
    return _playbook_payload(project_id)


@app.put("/projects/{project_id}/playbook")
def save_project_playbook(project_id: str, payload: PlaybookIn) -> dict:
    """Replace a project's playbook. It is checked first; an invalid one is refused and nothing is saved."""
    _require_project(project_id)
    try:
        book = playbook.write_for(project_id, payload.yaml)
    except playbook.PlaybookError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    log.add(project_id, project_id, "playbook_saved", status="saved", steps=book.step_ids())
    return _playbook_payload(project_id)


@app.post("/projects/{project_id}/playbook/check")
def check_project_playbook(project_id: str, payload: PlaybookIn) -> dict:
    """Check a playbook without saving it: its steps, and the path each risk tier would take."""
    _require_project(project_id)
    try:
        book = playbook.parse(payload.yaml)
    except playbook.PlaybookError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "playbook": book.view(),
            "paths": {tier: book.path_for(tier) for tier in playbook.TIERS}}


@app.get("/projects/{project_id}/playbook/models")
def project_playbook_models(project_id: str) -> dict:
    """Each step's agent tier, its chosen model tier, the tier that runs, and that tier's route. No key values."""
    _require_project(project_id)
    try:
        return playbook.models_view(project_id)
    except playbook.PlaybookError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.put("/projects/{project_id}/playbook/models")
def save_project_playbook_models(project_id: str, payload: PlaybookModelsIn) -> dict:
    """Set the model tier of some steps. Only model_tier changes; the playbook is checked as a whole first."""
    _require_project(project_id)
    try:
        book = playbook.set_step_tiers(project_id, payload.steps)
    except playbook.StepNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except playbook.PlaybookError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    log.add(project_id, project_id, "playbook_saved", status="models", steps=book.step_ids(),
            model_tiers={sid: tier for sid, tier in payload.steps.items()})
    return playbook.models_view(project_id)


@app.delete("/projects/{project_id}/playbook")
def reset_project_playbook(project_id: str) -> dict:
    """Replace a project's playbook with a fresh copy of the default. Takes effect on the next step."""
    _require_project(project_id)
    playbook.reset_for(project_id)
    log.add(project_id, project_id, "playbook_saved", status="reset")
    return _playbook_payload(project_id)


@app.post("/projects/{project_id}/chat", status_code=201)
def project_chat(project_id: str, payload: ChatIn) -> dict:
    """Tell the factory what to build. The message becomes a task that follows the project's playbook."""
    project = _require_project(project_id)
    try:
        return chat.send(project, payload.message, payload.run)
    except chat.ChatError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
