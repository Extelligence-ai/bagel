"""The release-drift check: offline, with every lookup injected."""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import pytest

from scripts.check_release_drift import (
    LookupFailedError,
    check,
    parse_version,
    pypi_latest,
    registry_latest,
    release_latest,
    render,
)

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
HISTORY = [  # newest first, like `git log`
    ("2.5.21", NOW - timedelta(days=5)),
    ("2.5.20", NOW - timedelta(days=6)),
    ("2.5.19", NOW - timedelta(days=7)),
    ("2.5.6", NOW - timedelta(days=30)),
]


def published(
    pypi: str | Exception = "2.5.21",
    registry: str | Exception = "2.5.21",
    release: str | Exception = "2.5.21",
) -> dict[str, Callable[[], str]]:
    def lookup(value: str | Exception) -> Callable[[], str]:
        def fn() -> str:
            if isinstance(value, Exception):
                raise value
            return value

        return fn

    return {
        "PyPI": lookup(pypi),
        "MCP registry": lookup(registry),
        "GitHub Release": lookup(release),
    }


def test_everything_in_step_passes() -> None:
    result = check("2.5.21", HISTORY, published(), now=NOW, grace_days=3)
    assert result.exit_code == 0
    assert "in step" in render(result)


def test_behind_past_grace_fails_and_says_what_and_how() -> None:
    result = check("2.5.21", HISTORY, published(pypi="2.5.6"), now=NOW, grace_days=3)
    assert result.exit_code == 1
    text = render(result)
    assert "PyPI is at 2.5.6" in text
    assert "3 versions behind" in text  # 2.5.19, 2.5.20, 2.5.21
    assert "annotated tag v2.5.21" in text
    assert "DRIFT: MCP registry" not in text  # only the lagging surface is flagged


def test_each_surface_names_its_own_fix() -> None:
    reg = render(check("2.5.21", HISTORY, published(registry="2.4.1"), now=NOW, grace_days=3))
    assert "mcp-registry-publish.yaml" in reg
    rel = render(check("2.5.21", HISTORY, published(release="2.5.2"), now=NOW, grace_days=3))
    assert "GitHub Release" in rel and "gh release create v2.5.21" in rel


def test_behind_within_grace_passes_with_warning() -> None:
    result = check("2.5.21", HISTORY, published(pypi="2.5.20"), now=NOW, grace_days=7)
    assert result.exit_code == 0
    assert "warning" in render(result).lower()
    assert "1 version behind" in render(result)


def test_grace_boundary_is_inclusive_of_the_grace_period() -> None:
    history = [("2.5.21", NOW - timedelta(days=3))]
    assert check("2.5.21", history, published(pypi="2.5.20"), now=NOW, grace_days=3).exit_code == 0
    history = [("2.5.21", NOW - timedelta(days=3, seconds=1))]
    assert check("2.5.21", history, published(pypi="2.5.20"), now=NOW, grace_days=3).exit_code == 1


def test_lookup_failure_is_neither_drift_nor_a_pass() -> None:
    result = check(
        "2.5.21", HISTORY, published(pypi=LookupFailedError("timeout")), now=NOW, grace_days=3
    )
    assert result.exit_code == 2
    text = render(result)
    assert "could not check" in text.lower()
    assert "timeout" in text
    assert "in step" not in text


def test_drift_outranks_could_not_check() -> None:
    result = check(
        "2.5.21",
        HISTORY,
        published(pypi=LookupFailedError("x"), registry="2.4.1"),
        now=NOW,
        grace_days=3,
    )
    assert result.exit_code == 1


def test_published_ahead_of_main_is_not_drift() -> None:
    assert check("2.5.21", HISTORY, published(pypi="2.6.0"), now=NOW, grace_days=3).exit_code == 0


def test_versions_compare_numerically_not_as_text() -> None:
    assert parse_version("2.5.10") > parse_version("2.5.9")
    assert parse_version("2.5.0") > parse_version("2.5.0b1")
    assert parse_version("2.5.0-beta.1") < parse_version("2.5.0")
    assert parse_version("2.6.0-beta.2") > parse_version("2.6.0-beta.1")
    assert parse_version("2.6.0-beta.10") > parse_version("2.6.0-beta.2")
    assert parse_version("2.6.0-rc.1") > parse_version("2.6.0-beta.9")
    assert parse_version("2.6.0-rc.1") < parse_version("2.6.0")
    with pytest.raises(ValueError):
        parse_version("not-a-version")


def test_a_newer_beta_on_main_is_drift_against_an_older_published_beta() -> None:
    history = [("2.6.0-beta.2", NOW - timedelta(days=5)), ("2.6.0-beta.1", NOW - timedelta(days=9))]
    result = check(
        "2.6.0-beta.2", history, published(registry="2.6.0-beta.1"), now=NOW, grace_days=3
    )
    assert result.exit_code == 1
    assert "1 version behind" in render(result)


def test_response_parsers() -> None:
    assert pypi_latest(lambda url: {"info": {"version": "2.5.6"}}) == "2.5.6"
    assert release_latest(lambda url: {"tag_name": "v2.5.2"}) == "2.5.2"
    payload = {
        "servers": [
            {
                "server": {"name": "io.github.Extelligence-ai/bagel", "version": "2.10.0"},
                "_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": True}},
            },
            {"server": {"name": "io.github.Extelligence-ai/bagel", "version": "2.9.0"}},
            {
                "server": {"name": "io.github.other/bagel", "version": "9.9.9"},
                "_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": True}},
            },
        ]
    }
    assert registry_latest(lambda url: payload, "io.github.Extelligence-ai/bagel") == "2.10.0"


def test_unparseable_or_empty_responses_are_could_not_check() -> None:
    with pytest.raises(LookupFailedError):
        pypi_latest(lambda url: {})
    with pytest.raises(LookupFailedError):
        registry_latest(lambda url: {"servers": []}, "io.github.Extelligence-ai/bagel")
    with pytest.raises(LookupFailedError):
        release_latest(lambda url: {"tag_name": "nightly"})


def test_prerelease_main_counts_published_prereleases() -> None:
    # GitHub's Latest pointer, PyPI's info.version and the registry's isLatest all stay on
    # stable during a beta wave, so a prerelease on main must look at the full lists.
    pypi = {
        "info": {"version": "2.5.21"},
        "releases": {"2.5.21": [{}], "2.6.0b1": [{}], "2.6.0b2": [{"yanked": True}]},
    }
    assert pypi_latest(lambda url: pypi) == "2.5.21"
    assert pypi_latest(lambda url: pypi, include_prereleases=True) == "2.6.0b1"
    releases = [
        {"tag_name": "v2.6.0-beta.1"},
        {"tag_name": "v2.6.0-beta.2", "draft": True},
        {"tag_name": "v2.5.21"},
    ]
    assert release_latest(lambda url: releases, include_prereleases=True) == "2.6.0-beta.1"
    name = "io.github.Extelligence-ai/bagel"
    registry = {
        "servers": [{"server": {"name": name, "version": v}} for v in ("2.5.21", "2.6.0-beta.1")]
    }
    assert registry_latest(lambda url: registry, name, include_prereleases=True) == "2.6.0-beta.1"
    with pytest.raises(LookupFailedError):
        registry_latest(lambda url: registry, name)  # no isLatest entry


def test_registry_lookup_follows_pagination() -> None:
    name = "io.github.Extelligence-ai/bagel"

    def page(version: str, latest: bool = False, cursor: str | None = None) -> dict:
        entry: dict = {"server": {"name": name, "version": version}}
        if latest:
            entry["_meta"] = {"io.modelcontextprotocol.registry/official": {"isLatest": True}}
        return {"servers": [entry], "metadata": {"nextCursor": cursor} if cursor else {}}

    pages = {
        "first": page("2.1.0", cursor=f"{name}:2.1.0"),
        "cursor": page("2.5.21", latest=True),
    }
    seen: list[str] = []

    def fetch(url: str) -> dict:
        seen.append(url)
        return pages["cursor" if "cursor=" in url else "first"]

    assert registry_latest(fetch, name) == "2.5.21"
    assert "cursor=io.github.Extelligence-ai%2Fbagel%3A2.1.0" in seen[1]
    assert registry_latest(fetch, name, include_prereleases=True) == "2.5.21"


def test_endless_registry_paging_is_could_not_check() -> None:
    loop = {"servers": [], "metadata": {"nextCursor": "again"}}
    with pytest.raises(LookupFailedError):
        registry_latest(lambda url: loop)


STEADY = [  # one bump a few days apart: the newest is only 1 day old
    ("2.5.25", NOW - timedelta(days=1)),
    ("2.5.24", NOW - timedelta(days=3)),
    ("2.5.23", NOW - timedelta(days=5)),
    ("2.5.22", NOW - timedelta(days=12)),
]


def test_steady_drift_fails_even_though_the_newest_bump_is_fresh() -> None:
    # Grace runs from the oldest unpublished bump (12 days ago), not the newest (1 day ago).
    result = check("2.5.25", STEADY, published(pypi="2.5.21"), now=NOW, grace_days=3)
    assert result.exit_code == 1
    text = render(result)
    assert "4 versions behind" in text
    assert "2026-12-09" in text  # the oldest unpublished bump, 12 days before NOW


def test_grace_is_measured_per_target() -> None:
    # PyPI is only missing the newest bump (1 day old): warning. The registry is missing
    # the 12-day-old one: drift.
    result = check(
        "2.5.25",
        STEADY,
        published(pypi="2.5.24", registry="2.5.21", release="2.5.25"),
        now=NOW,
        grace_days=3,
    )
    assert result.exit_code == 1
    lines = result.lines
    assert lines[0].startswith("WARNING: PyPI")
    assert lines[1].startswith("DRIFT: MCP registry")


def test_published_version_missing_from_history_still_counts_from_oldest_newer_bump() -> None:
    # 2.5.21 was never recorded as a bump in history (e.g. squashed or older than the log).
    result = check("2.5.25", STEADY, published(pypi="2.5.21"), now=NOW, grace_days=3)
    assert result.exit_code == 1
    # Published 2.5.6, history holds only newer bumps: oldest newer one is 12 days old.
    result = check("2.5.25", STEADY, published(pypi="2.5.6"), now=NOW, grace_days=3)
    assert result.exit_code == 1
    # Published newer than anything in history is not drift at all.
    ahead = published(pypi="2.5.30", registry="2.5.30", release="2.5.30")
    assert check("2.5.25", STEADY, ahead, now=NOW, grace_days=3).exit_code == 0
