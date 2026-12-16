"""Stage 10: the showcase runs end to end, and it exits 0 only when every step gives the expected result."""

from factory import showcase


def test_the_showcase_walks_the_whole_factory(monkeypatch, capsys):
    monkeypatch.setenv("FACTORY_DATA_DIR", "unused")  # restored after the test
    assert showcase.main() == 0
    out = capsys.readouterr().out
    assert "showcase ok" in out
    for step in ("Intake", "Plan", "Code", "Review", "Merge", "Deploy", "Observe", "Feedback"):
        assert step in out
