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
HEAD_PUSHED = "2026-12-09T13:00:00Z"

# Stand-in for `gh`: answers `gh api <path> ... --jq <expr>` by applying the same jq
# expression to the canned JSON for that endpoint, as `gh --jq` would.
# Every call is logged, so a test can assert the gate never posts anything.
FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$FIXTURES/calls.log"
expr=""; path=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  case "${args[i]}" in
    --jq) expr="${args[i+1]}" ;;
    graphql) path=graphql ;;
    repos/*/reviews) path=reviews ;;
    repos/*/comments) path=comments ;;
    repos/*/labels) path=labels ;;
    repos/*/commits/*) path=commit ;;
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


def _run_gate(
    tmp_path: pathlib.Path,
    reviews: list,
    comments: list,
    labels: tuple = (),
    event: tuple = ("pull_request_review", "submitted"),
) -> subprocess.CompletedProcess:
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
    (tmp_path / "labels.json").write_text(json.dumps([{"name": n} for n in labels]))
    commit = {"commit": {"committer": {"date": HEAD_PUSHED}}}
    (tmp_path / "commit.json").write_text(json.dumps(commit))
    script = tmp_path / "gate.sh"
    script.write_text(_gate_script())
    env = {
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "FIXTURES": str(tmp_path),
        "REPO": "owner/repo",
        "PR": "1",
        "HEAD_SHA": HEAD,
        "GITHUB_EVENT_NAME": event[0],
        "ACTION": event[1],
        "GH_TOKEN": "unused",
    }
    return subprocess.run(  # noqa: S603 -- the repo's own workflow script, run against fixtures
        [bash, str(script)], env=env, capture_output=True, text=True, check=False
    )


def _review(at: str, body: str) -> dict:
    return {"user": {"login": CODEX}, "submitted_at": at, "body": body}


def _comment(at: str, body: str, login: str = CODEX, kind: str = "Bot") -> dict:
    return {"id": 1, "user": {"login": login, "type": kind}, "created_at": at, "body": body}


def _posted(tmp_path: pathlib.Path) -> list[str]:
    calls = (tmp_path / "calls.log").read_text().splitlines()
    return [c for c in calls if "-X" in c.split() or "POST" in c.split()]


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


# Deciding round (owner decision 2026-12-10): Codex reviews only the head the
# author marks final. The gate must never request a review, on any event, and an
# unreviewed head must still fail -- a passing required check would let it merge.


PR_ACTIONS = ["opened", "reopened", "synchronize", "ready_for_review", "labeled"]


@pytest.mark.parametrize("action", PR_ACTIONS)
def test_unmarked_head_fails_as_awaiting_and_requests_nothing(
    tmp_path: pathlib.Path, action: str
) -> None:
    result = _run_gate(tmp_path, [], [], event=("pull_request", action))
    assert result.returncode == 1
    assert "Awaiting deciding round" in result.stdout
    assert "Do NOT request Codex" in result.stdout
    assert _posted(tmp_path) == []


def test_deciding_label_marks_the_round(tmp_path: pathlib.Path) -> None:
    labeled = ("pull_request", "labeled")
    result = _run_gate(tmp_path, [], [], labels=("codex-deciding",), event=labeled)
    assert result.returncode == 1
    assert "Deciding round open" in result.stdout
    assert _posted(tmp_path) == []


def test_authors_codex_review_comment_on_this_head_marks_the_round(tmp_path: pathlib.Path) -> None:
    ask = _comment("2026-12-09T13:05:00Z", "@codex review", login="someone", kind="User")
    result = _run_gate(tmp_path, [], [ask], event=("pull_request", "synchronize"))
    assert "Deciding round open" in result.stdout
    assert result.returncode == 1


def test_codex_review_comment_before_this_head_does_not_mark_it(tmp_path: pathlib.Path) -> None:
    ask = _comment("2026-12-09T12:00:00Z", "@codex review", login="someone", kind="User")
    result = _run_gate(tmp_path, [], [ask], event=("pull_request", "synchronize"))
    assert "Awaiting deciding round" in result.stdout


def test_bot_codex_review_comment_does_not_mark_the_round(tmp_path: pathlib.Path) -> None:
    ask = _comment("2026-12-09T13:05:00Z", "@codex review", login="github-actions[bot]")
    result = _run_gate(tmp_path, [], [ask], event=("pull_request", "synchronize"))
    assert "Awaiting deciding round" in result.stdout


def test_clean_receipt_for_head_passes_without_any_marker(tmp_path: pathlib.Path) -> None:
    receipt = _comment("2026-12-09T13:48:01Z", CLEAN)
    result = _run_gate(tmp_path, [], [receipt], event=("pull_request", "labeled"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _posted(tmp_path) == []


def _workflow(name: str) -> dict:
    return yaml.safe_load(pathlib.Path(f".github/workflows/{name}").read_text())


def test_gate_is_read_only_and_never_posts_a_request() -> None:
    workflow = _workflow("codex-gate.yaml")
    assert set(workflow["permissions"].values()) == {"read"}
    assert "POST" not in _gate_script()


def test_gate_runs_on_labeled_and_on_findings_reviews() -> None:
    triggers = _workflow("codex-gate.yaml")[True]  # PyYAML reads the `on:` key as True
    assert "labeled" in triggers["pull_request"]["types"]
    assert triggers["pull_request_review"]["types"] == ["submitted"]


def test_refresh_reruns_the_gate_only_for_codex_receipt_comments() -> None:
    workflow = _workflow("codex-gate-refresh.yaml")
    assert workflow[True] == {"issue_comment": {"types": ["created"]}}
    job = workflow["jobs"]["rerun-gate"]
    assert "chatgpt-codex-connector[bot]" in job["if"]
    run = job["steps"][0]["run"]
    assert "codex-gate.yaml/runs?head_sha=" in run
    assert "rerun-failed-jobs" in run
    # A gate run still in flight after polling fails the job visibly, not a warning.
    assert "::warning::" not in run
    assert "exit 1" in run
    assert "@codex" not in run
