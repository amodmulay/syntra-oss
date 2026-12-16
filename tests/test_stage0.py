"""Stage 0 smoke tests: config loads, projects are isolated, the graph runs, the API answers."""

from fastapi.testclient import TestClient

from factory.api import app
from factory.config import load_projects
from factory.graph import run_hello

client = TestClient(app)


def test_two_demo_projects_load():
    projects = load_projects()
    assert {"demo-alpha", "demo-beta"} <= set(projects)


def test_hello_graph_runs_per_project():
    alpha = load_projects()["demo-alpha"]
    result = run_hello(alpha)
    assert "Demo Alpha" in result["message"]


def test_health_endpoint():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_projects_endpoint_lists_both():
    ids = {p["id"] for p in client.get("/projects").json()}
    assert {"demo-alpha", "demo-beta"} <= ids


def test_unknown_project_is_404():
    assert client.get("/projects/nope").status_code == 404
    assert client.post("/projects/nope/hello").status_code == 404


def test_hello_endpoint_is_per_project():
    alpha = client.post("/projects/demo-alpha/hello").json()["message"]
    beta = client.post("/projects/demo-beta/hello").json()["message"]
    assert "Demo Alpha" in alpha
    assert "Demo Beta" in beta
