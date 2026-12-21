"""Fail when main's version has been ahead of what is published for too long.

Compares the version in ``pyproject.toml`` with the newest version on PyPI, the latest
entry in the MCP registry, and the newest GitHub Release. If any lags, and the newest
commit that changed the version is older than the grace period, exit 1. Within the grace
period it passes with a warning. A lookup that fails is reported as "could not check"
(exit 2): it is neither drift nor a pass.

Read-only: it publishes and tags nothing.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO = "Extelligence-ai/bagel"
SERVER_NAME = "io.github.Extelligence-ai/bagel"
PYPI_URL = "https://pypi.org/pypi/bagel-mcp/json"
REGISTRY_URL = f"https://registry.modelcontextprotocol.io/v0.1/servers?search={SERVER_NAME}"
RELEASE_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_URL = f"https://api.github.com/repos/{REPO}/releases?per_page=100"
DEFAULT_GRACE_DAYS = 3

FIXES = {
    "PyPI": (
        "Push an annotated tag v{v} (`git tag -a v{v} <commit> -m ...`, "
        "`git push origin v{v}`); that runs pypi-publish.yaml."
    ),
    "MCP registry": (
        "Run the mcp-registry-publish.yaml workflow on main "
        "(after the images for {v} are published)."
    ),
    "GitHub Release": "Create the GitHub Release: `gh release create v{v} --notes-file ...`.",
}


class LookupFailedError(Exception):
    """A published version could not be determined."""


_VERSION = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:[-.]?(?P<stage>alpha|beta|a|b|rc)[.]?(?P<seq>\d*))?$"
)
_STAGES = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "rc": 2}
_FINAL = 3


def parse_version(text: str) -> tuple[int, int, int, int, int]:
    """Ordering key: a prerelease sorts below its final release, and betas by sequence."""
    match = _VERSION.match(text.strip())
    if not match:
        raise ValueError(f"not a version: {text!r}")
    major, minor, patch = (int(match.group(i)) for i in (1, 2, 3))
    stage = match.group("stage")
    if stage is None:
        return (major, minor, patch, _FINAL, 0)
    return (major, minor, patch, _STAGES[stage], int(match.group("seq") or 0))


def _clean(text: str, source: str) -> str:
    try:
        parse_version(text)
    except ValueError as error:
        raise LookupFailedError(f"{source} returned an unreadable version: {text!r}") from error
    return text.lstrip("v")


def _newest(versions: list[str], source: str) -> str:
    """Highest of ``versions`` (all must parse); none at all is a failed lookup."""
    parsed = [_clean(v, source) for v in versions]
    if not parsed:
        raise LookupFailedError(f"{source} lists no versions")
    return max(parsed, key=parse_version)


def pypi_latest(fetch_json: Callable[[str], Any], *, include_prereleases: bool = False) -> str:
    """Newest PyPI version; prereleases only count when main itself is on one."""
    payload = fetch_json(PYPI_URL)
    if include_prereleases:
        files = payload.get("releases", {})
        return _newest(
            [v for v, f in files.items() if f and not all(x.get("yanked") for x in f)], "PyPI"
        )
    version = payload.get("info", {}).get("version")
    if not version:
        raise LookupFailedError("PyPI response has no version")
    return _clean(version, "PyPI")


def _registry_entries(fetch_json: Callable[[str], Any], max_pages: int = 50) -> list[dict]:
    """Every search result, following ``metadata.nextCursor`` (pages are not ordered by recency)."""
    entries: list[dict] = []
    url = REGISTRY_URL
    for _ in range(max_pages):
        page = fetch_json(url)
        entries.extend(page.get("servers", []))
        cursor = page.get("metadata", {}).get("nextCursor")
        if not cursor:
            return entries
        url = f"{REGISTRY_URL}&cursor={urllib.parse.quote(cursor, safe='')}"
    raise LookupFailedError(f"MCP registry still paging after {max_pages} pages")


def registry_latest(
    fetch_json: Callable[[str], Any],
    name: str = SERVER_NAME,
    *,
    include_prereleases: bool = False,
) -> str:
    """Version the MCP registry marks isLatest; with prereleases, the highest listed."""
    entries = [e for e in _registry_entries(fetch_json) if e["server"]["name"] == name]
    if include_prereleases:
        return _newest([e["server"]["version"] for e in entries], "MCP registry")
    latest = [
        e["server"]["version"]
        for e in entries
        if e.get("_meta", {}).get("io.modelcontextprotocol.registry/official", {}).get("isLatest")
    ]
    if not latest:
        raise LookupFailedError("MCP registry has no latest entry for this server")
    return _clean(latest[0], "MCP registry")


def release_latest(fetch_json: Callable[[str], Any], *, include_prereleases: bool = False) -> str:
    """Newest GitHub Release; the Latest pointer excludes prereleases, the list does not."""
    if include_prereleases:
        releases = fetch_json(RELEASES_URL)
        return _newest(
            [r["tag_name"] for r in releases if not r.get("draft") and r.get("tag_name")],
            "GitHub Release",
        )
    tag = fetch_json(RELEASE_URL).get("tag_name")
    if not tag:
        raise LookupFailedError("GitHub has no latest release")
    return _clean(tag, "GitHub Release")


def fetch_json(url: str) -> Any:  # noqa: ANN401 -- JSON document or array
    """GET a JSON document; any failure is a LookupFailedError."""
    headers = {"User-Agent": "BagelReleaseDrift/1.0", "Accept": "application/json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)  # noqa: S310 -- fixed HTTPS URLs
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return json.loads(response.read())
    except (OSError, urllib.error.URLError, ValueError) as error:
        raise LookupFailedError(f"{url}: {error}") from error


def version_history(pyproject: Path = Path("pyproject.toml")) -> list[tuple[str, datetime]]:
    """Each distinct version with the date of the commit that set it, newest first."""
    log = subprocess.run(  # noqa: S603
        ["git", "log", "--format=%H %cI", '-G^version = "', "--", str(pyproject)],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    history: list[tuple[str, datetime]] = []
    for line in log:
        sha, when = line.split(" ", 1)
        blob = subprocess.run(  # noqa: S603
            ["git", "show", f"{sha}:{pyproject}"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        found = re.search(r'^version = "([^"]+)"', blob, re.MULTILINE)
        if found and found.group(1) not in {v for v, _ in history}:
            history.append((found.group(1), datetime.fromisoformat(when)))
    return history


@dataclass
class Result:
    """Outcome: exit code 0 pass, 1 drift, 2 could not check."""

    exit_code: int
    local: str
    lines: list[str] = field(default_factory=list)


def check(
    local: str,
    history: list[tuple[str, datetime]],
    published: dict[str, Callable[[], str]],
    *,
    now: datetime,
    grace_days: float = DEFAULT_GRACE_DAYS,
) -> Result:
    """``history`` is newest first; ``published`` maps a surface to its lookup."""
    result = Result(0, local)
    behind = overdue = unknown = 0
    for surface, lookup in published.items():
        try:
            have = lookup()
        except LookupFailedError as error:
            unknown += 1
            result.lines.append(f"COULD NOT CHECK {surface}: {error}")
            continue
        if parse_version(have) >= parse_version(local):
            result.lines.append(f"ok: {surface} is at {have}")
            continue
        # Grace runs from the oldest bump this surface is missing, not the newest: with a
        # bump every few days the newest one is always fresh and drift would never fail.
        missing = [(v, when) for v, when in history if parse_version(v) > parse_version(have)]
        count = len(missing) or 1
        since = min((when for _, when in missing), default=history[0][1] if history else now)
        in_grace = now - since <= timedelta(days=grace_days)
        noun = "version" if count == 1 else "versions"
        behind += 1
        overdue += not in_grace
        level = "WARNING" if in_grace else "DRIFT"
        result.lines.append(
            f"{level}: {surface} is at {have} but main is at {local}: {count} {noun} behind "
            f"(unpublished since {since.date()}, grace period {grace_days:g} days). "
            f"Fix: {FIXES[surface].format(v=local)}"
        )
    if overdue:
        result.exit_code = 1
    elif unknown:
        result.exit_code = 2
    if not behind and not unknown:
        result.lines.append(f"Published versions are in step with main ({local}).")
    return result


def render(result: Result) -> str:
    """Plain-text report."""
    return "\n".join(result.lines)


def main() -> None:
    """Run the check against the live services."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--grace-days", type=float, default=DEFAULT_GRACE_DAYS)
    args = parser.parse_args()
    history = version_history()
    local = re.search(r'^version = "([^"]+)"', Path("pyproject.toml").read_text(), re.MULTILINE)
    if not local:
        sys.exit("could not read the version from pyproject.toml")
    pre = parse_version(local.group(1))[3] != _FINAL
    published = {
        "PyPI": lambda: pypi_latest(fetch_json, include_prereleases=pre),
        "MCP registry": lambda: registry_latest(fetch_json, include_prereleases=pre),
        "GitHub Release": lambda: release_latest(fetch_json, include_prereleases=pre),
    }
    result = check(
        local.group(1),
        history,
        published,
        now=datetime.now(timezone.utc),
        grace_days=args.grace_days,
    )
    print(render(result))  # noqa: T201 -- CLI report
    sys.exit(result.exit_code)


if __name__ == "__main__":
    main()
