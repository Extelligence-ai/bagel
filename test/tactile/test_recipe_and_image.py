"""The NL recipe, the pipeline capability listing and the opt-in tactile image."""

import os
import pathlib
import stat
import subprocess

import yaml

from bagel_mcp.agent.capabilities import list_capabilities

RECIPE = pathlib.Path("bagel_mcp/agent/compose/tactile_reduce.poml")
SERVICE = "ros2-jazzy-tactile"


def test_recipe_is_discovered_and_names_the_trigger_phrase() -> None:
    by_name = {c["name"]: c for c in list_capabilities()}
    assert "compose/tactile_reduce" in by_name
    summary = by_name["compose/tactile_reduce"]["summary"]
    assert "keep contact and slip events, drop idle frames" in summary


def test_recipe_walks_mapping_confirm_run() -> None:
    text = RECIPE.read_text(encoding="utf-8")
    for step in (
        "describe_data_source",
        "list_pipeline_capabilities",
        "preview_pipeline",
        "bagel_mcp.pipeline.tasks.reduce.tactile",
        "sensor_id",
        "gelsight_mini",
        "digit",
        "idle fraction",
        "bagel_mcp/tactile/defaults.yaml",
    ):
        assert step in text, step


def test_example_pipeline_uses_the_task() -> None:
    if not pathlib.Path("pipelines/tactile_reduce.yaml").exists():  # inside an image
        return
    config = yaml.safe_load(pathlib.Path("pipelines/tactile_reduce.yaml").read_text("utf-8"))
    assert config["tasks"][0]["module"] == "bagel_mcp.pipeline.tasks.reduce.tactile"
    models = {s["sensor_model"] for s in config["tasks"][0]["args"]["sensors"]}
    assert models == {"digit", "gelsight_mini"}


def _sync_args(tmp_path: pathlib.Path, env: dict[str, str], *groups: str) -> list[str]:
    fake_uv = tmp_path / "uv"
    fake_uv.write_text('#!/usr/bin/env bash\necho "$@"\n', encoding="utf-8")
    fake_uv.chmod(fake_uv.stat().st_mode | stat.S_IEXEC)
    result = subprocess.run(  # noqa: S603
        ["bash", "docker/sync-deps.sh", "false", *groups],  # noqa: S607
        env={**os.environ, **env, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.split()


def test_sync_adds_tactile_only_when_tactile_mode_is_true(tmp_path: pathlib.Path) -> None:
    if not pathlib.Path("docker/sync-deps.sh").exists():  # inside an image: no docker/
        return
    assert "tactile" not in _sync_args(tmp_path, {}, "ros2")
    assert "tactile" not in _sync_args(tmp_path, {"TACTILE_MODE": "false"}, "ros2")
    args = _sync_args(tmp_path, {"TACTILE_MODE": "true"}, "ros2")
    assert args[args.index("tactile") - 1] == "--extra"


def test_only_the_tactile_service_builds_tactile_and_ci_tests_it() -> None:
    if not pathlib.Path("compose.yaml").exists():
        return
    services = yaml.safe_load(pathlib.Path("compose.yaml").read_text(encoding="utf-8"))["services"]
    enabled = [
        name
        for name, service in services.items()
        if str(service.get("build", {}).get("args", {}).get("TACTILE_MODE", "false")).lower()
        == "true"
    ]
    assert enabled == [SERVICE]
    workflows = pathlib.Path(".github/workflows")
    for workflow in ("docker-build.yaml", "publish.yaml", "test.yaml"):
        assert SERVICE in (workflows / workflow).read_text(encoding="utf-8"), workflow


def test_recipe_previews_and_confirms_before_writing() -> None:
    """Preview-first reduction (AGENTS.md): dry run, report, confirm, then run."""
    text = RECIPE.read_text(encoding="utf-8")
    preview = text.index("call `preview_pipeline`")
    report = text.index("detected_events")
    kept = text.index("kept_seconds")
    confirm = text.index("Only now ask for confirmation")
    run = text.index("bagel-run")
    assert preview < report < confirm < run
    assert preview < kept < confirm
    assert "calibration" in text[preview:confirm]
