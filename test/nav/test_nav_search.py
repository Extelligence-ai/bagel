"""Search strategies: a pure function of the space, the seed and what has been tried."""

import pytest

from bagel_mcp.nav import search
from bagel_mcp.nav import space as nav_space


def small() -> nav_space.Space:
    return nav_space.parse(
        {
            "schema": "bagel.nav.space.v1",
            "params_file": "p.yaml",
            "knobs": {
                "a": {"path": "x.a", "type": "float", "range": [0.1, 0.3], "step": 0.1},
                "b": {"path": "x.b", "type": "bool"},
            },
        }
    )


def wide() -> nav_space.Space:
    return nav_space.parse(
        {
            "schema": "bagel.nav.space.v1",
            "params_file": "p.yaml",
            "knobs": {"a": {"path": "x.a", "type": "float", "range": [0.1, 5.0]}},
        }
    )


def test_grid_proposes_every_point_once_then_nothing() -> None:
    strategy = search.make(small(), max_candidates=10)
    assert strategy.name == "grid"
    seen: list = []
    while batch := strategy.propose(seen):
        seen += batch
    assert [c.candidate_id for c in seen] == [f"c{i:04d}" for i in range(1, 7)]
    assert strategy.propose(seen) == []


def test_propose_skips_what_was_tried_so_a_resumed_study_continues_the_list() -> None:
    strategy = search.make(small(), max_candidates=10)
    everything = strategy.propose([], limit=100)
    assert strategy.propose(everything[:2], limit=100) == everything[2:]


def test_a_grid_that_does_not_fit_falls_back_to_seeded_random() -> None:
    strategy = search.make(small(), max_candidates=3, seed=4)
    assert strategy.name == "random"
    first = strategy.propose([], limit=100)
    assert len(first) == 3
    assert first == search.make(small(), max_candidates=3, seed=4).propose([], limit=100)


def test_a_space_with_no_step_uses_random() -> None:
    strategy = search.make(wide(), max_candidates=5, seed=1)
    assert strategy.name == "random"
    assert len(strategy.propose([], limit=100)) == 5


def test_explicit_strategy_is_honoured_or_refused() -> None:
    assert search.make(small(), max_candidates=10, strategy="random").name == "random"
    with pytest.raises(ValueError, match="grid"):
        search.make(wide(), max_candidates=10, strategy="grid")
    with pytest.raises(ValueError):
        search.make(small(), max_candidates=10, strategy="annealing")


def test_candidates_are_the_spaces_own_ids_and_values() -> None:
    strategy = search.make(small(), max_candidates=10)
    assert strategy.propose([], limit=1)[0] == small().grid(10)[0]
