"""Stage 9 gate: the deterministic evals must meet their threshold, and the cases must be well formed."""

import pytest
import yaml

from factory import evals


@pytest.fixture(autouse=True)
def _private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DATA_DIR", str(tmp_path))


def test_the_evals_meet_the_gate():
    result = evals.run()
    failures = {name: suite["failures"] for name, suite in result["suites"].items() if suite["failures"]}
    assert result["gate_ok"], failures


def test_every_intake_case_has_a_known_project_and_tier():
    for case in evals._load("intake"):
        assert case["project"] in ("demo-alpha", "demo-beta"), case["id"]
        assert case["expect"]["risk_tier"] in ("low", "medium", "high", "critical"), case["id"]


def test_case_ids_are_unique():
    ids = [c["id"] for c in evals._load("intake")]
    assert len(ids) == len(set(ids))


def test_each_path_case_says_whether_it_is_allowed():
    for case in evals._load("paths"):
        assert isinstance(case["allowed"], bool)


def test_the_cases_files_parse_as_yaml():
    for name in ("intake", "paths"):
        yaml.safe_load((evals.EVALS / f"{name}.yaml").read_text(encoding="utf-8"))
