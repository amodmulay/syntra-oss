"""Tiny FastAPI app for stage 0.

Routes:
  GET  /health                       -> is the factory up?
  GET  /projects                     -> every project loaded from projects/
  GET  /projects/{id}                -> one project's config
  POST /projects/{id}/hello          -> run the hello graph for that project
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException

from factory import __version__
from factory.config import ProjectConfig, load_projects
from factory.graph import run_hello

app = FastAPI(title="AI Factory", version=__version__)


def _projects() -> dict[str, ProjectConfig]:
    # Re-read on every call so editing a project.yaml shows up without restart.
    return load_projects()


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.get("/projects")
def list_projects() -> list[dict]:
    return [p.model_dump() for p in _projects().values()]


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
