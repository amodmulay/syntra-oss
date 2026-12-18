"""The control room's How it works view: the architecture diagram, the walkthrough controls, and docs/architecture.md."""

import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from factory.api import app
from factory.config import REPO_ROOT

client = TestClient(app)
DOC = REPO_ROOT / "docs" / "architecture.md"
DOC_PATH = re.compile(r"`((?:factory|config)/[^`\s]+)`")


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))


def test_the_how_it_works_view_has_the_architecture_svg_and_the_walkthrough_controls():
    html = client.get("/control-room").text
    assert 'id="view-how"' in html
    for needle in ('id="how-arch-svg"', 'id="hw-svg"', 'id="hw-token"', 'id="hw-play"', 'id="hw-restart"',
                   'id="hw-prev"', 'id="hw-next"', 'id="hw-speed"', 'id="hw-approve"', "prefers-reduced-motion"):
        assert needle in html, needle


def test_the_how_it_works_view_loads_nothing_from_the_network():
    html = client.get("/control-room").text
    assert not re.search(r'(src|href)="https?://', html)
    assert "@import" not in html
    assert "url(http" not in html


def test_the_walkthrough_script_is_valid_javascript(tmp_path):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    html = client.get("/control-room").text
    script = re.findall(r"<script>(.*?)</script>", html, re.S)[-1]
    path = tmp_path / "control_room.js"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_the_architecture_doc_exists_and_every_file_it_names_is_in_the_repo():
    assert DOC.is_file()
    text = DOC.read_text(encoding="utf-8")
    assert text.count("```mermaid") == 2
    assert "## Not built yet" in text
    paths = sorted(set(DOC_PATH.findall(text)))
    assert paths, "the doc should name the files it describes"
    missing = [p for p in paths if not (REPO_ROOT / p).exists()]
    assert not missing, f"docs/architecture.md names files that do not exist: {missing}"
