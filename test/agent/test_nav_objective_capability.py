"""The compose/nav_objective capability teaches the plain-English to objective.yaml step."""

import pathlib
import re

import yaml

from bagel_mcp.agent.capabilities import list_capabilities
from bagel_mcp.nav import objective as nav_objective
from bagel_mcp.nav.scores import SCORE_NAMES

PATH = pathlib.Path("bagel_mcp/agent/compose/nav_objective.poml")


def _text() -> str:
    return PATH.read_text(encoding="utf-8")


def test_the_capability_is_discovered_with_a_summary() -> None:
    by_name = {c["name"]: c for c in list_capabilities()}
    assert by_name["compose/nav_objective"]["summary"].startswith("Turn")


def test_it_names_every_score_scoring_produces() -> None:
    text = _text()
    missing = [name for name in SCORE_NAMES if f"`{name}`" not in text]
    assert not missing, missing


def test_the_example_objective_loads() -> None:
    block = re.search(r"```yaml\n(.*?)```", _text(), re.S)
    assert block, "the capability shows an objective"
    body = "\n".join(line.removeprefix(" " * 12) for line in block.group(1).splitlines())
    objective = nav_objective.parse(yaml.safe_load(body))
    assert objective.score_names() <= set(SCORE_NAMES)


def test_it_stops_for_the_users_ok_and_never_invents_numbers() -> None:
    text = _text()
    assert "stop" in text and "OK" in text
    assert "never" in text and "come from the scores" in text
    assert "degraded" in text and "map` to `odom" in text  # the localisation-error caveat
