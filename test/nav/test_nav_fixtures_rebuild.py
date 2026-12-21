from pathlib import Path

import pytest

from scripts import build_nav_fixtures as fixtures


def test_the_committed_fixtures_are_exactly_the_scripted_runs() -> None:
    assert {p.stem for p in fixtures.FIXTURES.glob("*.mcap")} == set(fixtures.RUNS)


@pytest.mark.parametrize("name", sorted(fixtures.RUNS))
def test_fixtures_rebuild_byte_identically(name: str, tmp_path: Path) -> None:
    """On the locked dependencies: the ``mcap`` and ``zstandard`` versions shape the bytes."""
    built = fixtures.build(fixtures.RUNS[name], tmp_path / f"{name}.mcap")
    assert built.read_bytes() == (fixtures.FIXTURES / f"{name}.mcap").read_bytes(), (
        f"{name}: rebuild with scripts/build_nav_fixtures.py"
    )
