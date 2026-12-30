"""Search strategies: which candidate to try next.

A strategy is a pure function of the space, the seed and the candidates already
tried, so a study that stops and resumes proposes the same list. It sees candidates
only, never results, so nothing it proposes can depend on held-out scenarios.
"""

from __future__ import annotations

from collections.abc import Sequence

from bagel_mcp.nav.space import Candidate, Space

STRATEGIES = ("auto", "grid", "random")


class Strategy:
    """A fixed, ordered list of candidates, handed out in order."""

    def __init__(self, name: str, candidates: list[Candidate]) -> None:
        """Remember the whole list."""
        self.name = name
        self._candidates = candidates

    def propose(self, tried: Sequence[Candidate], limit: int = 1) -> list[Candidate]:
        """Return up to ``limit`` candidates not yet in ``tried``, in list order."""
        done = {c.candidate_id for c in tried}
        return [c for c in self._candidates if c.candidate_id not in done][:limit]


def make(space: Space, max_candidates: int, seed: int = 0, strategy: str = "auto") -> Strategy:
    """Return the strategy: the grid when it fits the budget, else seeded random."""
    if strategy not in STRATEGIES:
        raise ValueError(f"strategy is one of {', '.join(STRATEGIES)}.")
    if strategy != "random":
        try:
            return Strategy("grid", space.grid(max_candidates))
        except ValueError:
            if strategy == "grid":
                raise
    return Strategy("random", space.random(seed, max_candidates))
