from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_factorial_conditions_and_controls():
    protocol = (ROOT / "docs/plans/E0.3-FACTORIAL-BENCHMARK-PROTOCOL.md").read_text()
    for condition in ("| A | One agent | None | None |", "| B | One agent | Relevant approved skills | None |",
                      "| C | Multiple agents | None | Sequential, justified |",
                      "| D | Multiple agents | Relevant approved skills | Sequential, justified |"):
        assert condition in protocol
    assert "same demand, acceptance requirements, mandatory governance" in protocol
    assert "initial repository revision" in protocol
    assert "measured`, `reported`, `estimated`, or `unavailable" in protocol
    assert "D36 comparison" in protocol
    assert "No experiment has been executed" in protocol
    assert "do not claim a causal result" in protocol
