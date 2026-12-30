"""The navigation cheat sheet names only things the code knows, and its copy is current."""

import importlib.util
import pathlib
import re

from bagel_mcp.agent.capabilities import list_capabilities
from bagel_mcp.nav import read, scores

PAGE = pathlib.Path("plugin/references/navigation.md")
SKILL = pathlib.Path("plugin/skills/triaging-robot-logs/SKILL.md")


SCORE_LIKE = r"(goal|goals|time|path|freeze|collision|recovery|loc|min)_[a-z_0-9]+"


def _text() -> str:
    return PAGE.read_text(encoding="utf-8")


def _tokens() -> set[str]:
    return set(re.findall(r"`([^`\n]+)`", _text()))


def test_every_score_name_on_the_page_exists_and_none_is_missing() -> None:
    claimed = {token for token in _tokens() if re.fullmatch(SCORE_LIKE, token)}
    claimed -= {"collision_stop", "loc_jump"}  # event kinds, not scores
    assert claimed == set(scores.SCORE_NAMES)


def test_every_default_topic_on_the_page_is_a_real_default() -> None:
    known = {role.topic for role in read.ROLES.values()} | set(read._OTHER_TOPICS)
    # Topics the page mentions that the scorer does not read, on purpose.
    advice_only = {"/clock", "/robot1", "/robot1/cmd_vel", "/ground_truth/odom", "/rtabmap/info"}
    named = set(re.findall(r"(?<![\w.])(/[a-z_0-9]+(?:/[a-z_0-9]+)*)", _text()))
    unknown = {
        name
        for name in named - advice_only
        if name not in known and not any(k.startswith(name + "/") for k in known)
    }
    assert not unknown, f"page names topics the scorer does not read: {sorted(unknown)}"
    assert {"/tf", "/odom", "/plan", "/cmd_vel", "/scan"} <= named


def test_default_thresholds_on_the_page_match_the_config() -> None:
    cfg = scores.NavConfig()
    text = _text()
    assert f"{cfg.jump_m:.2f} m" in text
    assert f"{cfg.jump_deg:.0f} degrees" in text
    assert f"{cfg.freeze_s:.0f} s below" in text and f"{cfg.freeze_speed} m/s" in text
    assert f"{cfg.goal_tolerance} m" in text


def test_skill_points_at_the_page_and_the_page_exists() -> None:
    assert "references/navigation.md" in SKILL.read_text(encoding="utf-8")
    assert PAGE.exists()


def test_capability_is_discovered_and_matches_the_page() -> None:
    names = {capability["name"] for capability in list_capabilities()}
    assert "triage/navigation" in names
    spec = importlib.util.spec_from_file_location(
        "nav_poml", "scripts/build_nav_cheatsheet_poml.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stored = pathlib.Path("bagel_mcp/agent/triage/navigation.poml").read_text(encoding="utf-8")
    assert stored == module.render(), "run scripts/build_nav_cheatsheet_poml.py"


def test_capability_renders() -> None:
    from poml import poml

    rendered = poml("./bagel_mcp/agent/triage/navigation.poml")
    joined = " ".join(str(message.get("content", "")) for message in rendered)
    assert "score_navigation" in joined
    assert "collision monitor stop" in joined
