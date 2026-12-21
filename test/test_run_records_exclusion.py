"""Provenance run records (`_runs`) are excluded from scans and uploads, never from quotas."""

import pathlib

import pytest

from bagel_mcp import artifacts
from bagel_mcp.settings import settings


@pytest.fixture
def artifact_dir(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    root = tmp_path / "artifacts"
    (root / "_runs").mkdir(parents=True)
    monkeypatch.setattr(settings, "ARTIFACT_DIRECTORY", str(root))
    return root


def test_component_relative_to_the_scan_root(
    tmp_path: pathlib.Path, artifact_dir: pathlib.Path
) -> None:
    edge_root = tmp_path / "delivery"
    record = edge_root / "releases" / "r1" / "artifacts" / "_runs" / "x.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}")
    capture = edge_root / "releases" / "r1" / "artifacts" / "clip.parquet"
    capture.write_text("c")
    assert artifacts.is_run_records_path(record, edge_root)
    assert not artifacts.is_run_records_path(capture, edge_root)


def test_a_file_merely_named_runs_is_not_excluded(
    tmp_path: pathlib.Path, artifact_dir: pathlib.Path
) -> None:
    named = tmp_path / "src" / "_runs"
    named.parent.mkdir()
    named.write_text("data")
    assert not artifacts.is_run_records_path(named, tmp_path / "src")


def test_a_runs_directory_above_the_scan_root_does_not_exclude_everything(
    tmp_path: pathlib.Path, artifact_dir: pathlib.Path
) -> None:
    root = tmp_path / "_runs" / "project"
    root.mkdir(parents=True)
    data = root / "clip.mcap"
    data.write_text("c")
    assert not artifacts.is_run_records_path(data, root)


def test_paths_resolving_under_the_artifact_records_are_excluded(
    tmp_path: pathlib.Path, artifact_dir: pathlib.Path
) -> None:
    record = artifact_dir / "_runs" / "abc.json"
    record.write_text("{}")
    alias = tmp_path / "elsewhere" / "alias.json"
    alias.parent.mkdir()
    alias.symlink_to(record)
    assert artifacts.is_run_records_path(alias, alias.parent)
    assert artifacts.is_run_records_path(record, tmp_path / "unrelated-root")


def test_release_storage_accounting_still_counts_run_records(tmp_path: pathlib.Path) -> None:
    from bagel_mcp.sink.publish.delivery.worker import artifact_bytes

    release = tmp_path / "releases" / "rev1" / "artifacts"
    (release / "_runs").mkdir(parents=True)
    (release / "clip.parquet").write_bytes(b"x" * 10)
    (release / "_runs" / "abc.json").write_bytes(b"y" * 7)
    assert artifact_bytes(tmp_path / "releases") == 17
