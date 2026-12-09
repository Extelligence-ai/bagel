"""The codex-gate script, run under bash against canned GitHub API responses.

Regression: `body_names_head` looped over `stamp` without `local`, overwriting
`body_findings`' own `stamp` (the review's timestamp) with the commit sha. Every
review of one head then carried the same "timestamp", the tie rule let the finding
win, and a later clean review of the same head could never clear an earlier one.
"""

import json
import os
import pathlib
import shutil
import subprocess

import pytest
import yaml

HEAD = "26e4968c5a6176886ba60804af189d960fe99d37"
FINDING = (
    "### Codex Review\nHere are some automated review suggestions.\n"
    f"**Reviewed commit:** `{HEAD[:10]}`"
)
CLEAN = f"Codex Review: Didn't find any major issues.\n\n**Reviewed commit:** `{HEAD[:10]}`"
CODEX = "chatgpt-codex-connector[bot]"

# Stand-in for `gh`: answers `gh api <path> ... --jq <expr>` by applying the same jq
# expression to the canned JSON for that endpoint, as `gh --jq` would.
FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
expr=""; path=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  case "${args[i]}" in
    --jq) expr="${args[i+1]}" ;;
    graphql) path=graphql ;;
    repos/*/reviews) path=reviews ;;
    repos/*/comments) path=comments ;;
    -X) exit 0 ;;
  esac
done
jq -r "$expr" "$FIXTURES/$path.json"
"""


def _gate_script() -> str:
    workflow = yaml.safe_load(pathlib.Path(".github/workflows/codex-gate.yaml").read_text())
    for step in workflow["jobs"]["codex-review-gate"]["steps"]:
        if step.get("name", "").startswith("Require a Codex review"):
            return step["run"]
    raise AssertionError("gate step not found")


def _run_gate(tmp_path: pathlib.Path, reviews: list, comments: list) -> subprocess.CompletedProcess:
    bash = shutil.which("bash")
    if not bash or not shutil.which("jq"):
        pytest.skip("needs bash and jq")
    (tmp_path / "bin").mkdir()
    gh = tmp_path / "bin" / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    (tmp_path / "reviews.json").write_text(json.dumps(reviews))
    (tmp_path / "comments.json").write_text(json.dumps(comments))
    threads = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}
    graphql = {"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}}
    (tmp_path / "graphql.json").write_text(json.dumps(graphql))
    script = tmp_path / "gate.sh"
    script.write_text(_gate_script())
    env = {
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "FIXTURES": str(tmp_path),
        "REPO": "owner/repo",
        "PR": "1",
        "HEAD_SHA": HEAD,
        "GITHUB_EVENT_NAME": "pull_request_review",
        "ACTION": "submitted",
        "GH_TOKEN": "unused",
    }
    return subprocess.run(  # noqa: S603 -- the repo's own workflow script, run against fixtures
        [bash, str(script)], env=env, capture_output=True, text=True, check=False
    )


def _review(at: str, body: str) -> dict:
    return {"user": {"login": CODEX}, "submitted_at": at, "body": body}


def _comment(at: str, body: str) -> dict:
    return {"user": {"login": CODEX}, "created_at": at, "body": body}


def test_later_clean_review_of_same_head_clears_earlier_finding(tmp_path: pathlib.Path) -> None:
    result = _run_gate(
        tmp_path,
        [_review("2026-12-09T13:15:11Z", FINDING), _review("2026-12-09T13:48:01Z", CLEAN)],
        [],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "with no unresolved findings" in result.stdout


def test_later_clean_codex_comment_clears_earlier_finding_review(tmp_path: pathlib.Path) -> None:
    # The shape seen on #350: findings arrive as a review, the clean re-review as a comment.
    result = _run_gate(
        tmp_path,
        [_review("2026-12-09T13:15:11Z", FINDING)],
        [_comment("2026-12-09T13:48:01Z", CLEAN)],
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_later_finding_after_clean_review_still_fails(tmp_path: pathlib.Path) -> None:
    result = _run_gate(
        tmp_path,
        [_review("2026-12-09T13:15:11Z", CLEAN), _review("2026-12-09T13:48:01Z", FINDING)],
        [],
    )
    assert result.returncode == 1
    assert "1 body-reported" in result.stdout


def test_finding_and_clean_in_the_same_second_still_fails_closed(tmp_path: pathlib.Path) -> None:
    result = _run_gate(
        tmp_path,
        [_review("2026-12-09T13:15:11Z", CLEAN), _review("2026-12-09T13:15:11Z", FINDING)],
        [],
    )
    assert result.returncode == 1
    assert "1 body-reported" in result.stdout
