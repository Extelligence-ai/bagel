"""Fingerprint cache and local record retention."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from bagel_mcp.provenance import fingerprint, manifest, record, retention
from test.test_provenance_records import identity, outputs


def test_lookup_never_hashes_or_writes(tmp_path: Path) -> None:
    source = tmp_path / "log.mcap"
    source.write_bytes(b"x" * 10)
    cache = fingerprint.FingerprintCache(tmp_path / "cache")
    assert cache.lookup(source) is None
    assert fingerprint.cached_source(str(source), cache) is None
    assert not (tmp_path / "cache").exists()


def test_a_cache_hit_skips_reading_and_a_change_rehashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "log.mcap"
    source.write_bytes(b"x" * 10)
    cache = fingerprint.FingerprintCache(tmp_path / "cache")
    assert cache.fingerprint(source) == hashlib.sha256(b"x" * 10).hexdigest()
    monkeypatch.setattr(fingerprint, "sha256_file", lambda *_: pytest.fail("rehashed"))
    assert cache.lookup(source) == hashlib.sha256(b"x" * 10).hexdigest()
    cache.fingerprint(source)
    monkeypatch.undo()
    source.write_bytes(b"y" * 10)
    assert cache.lookup(source) is None
    assert cache.fingerprint(source) == hashlib.sha256(b"y" * 10).hexdigest()


def test_tree_and_unhashable_sources(tmp_path: Path) -> None:
    bag = tmp_path / "bag"
    (bag / "sub").mkdir(parents=True)
    (bag / "a.mcap").write_bytes(b"a")
    (bag / "sub" / "b.mcap").write_bytes(b"b")
    cache = fingerprint.FingerprintCache(tmp_path / "cache")
    tree = fingerprint.source(str(bag), cache)
    assert tree["hash_kind"] == "tree" and tree["size_bytes"] == 2
    assert fingerprint.cached_source(str(bag), cache) == tree
    url = fingerprint.source("postgres://db.example.invalid/x", cache)
    assert url == {"sha256": None, "hash_kind": "none", "size_bytes": None}


def test_cache_is_bounded(tmp_path: Path) -> None:
    cache = fingerprint.FingerprintCache(tmp_path / "cache", max_entries=3)
    for n in range(6):
        file = tmp_path / f"f{n}"
        file.write_bytes(bytes([n]))
        cache.fingerprint(file)
    assert len(list((tmp_path / "cache").glob("*.json"))) == 3


def _write_outputs(base: Path, rows: list[manifest.Output]) -> list[manifest.Output]:
    """Create the output files and return rows with their real hashes."""
    real = []
    for row in rows:
        path = base / row.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(row.path.encode())
        sha = hashlib.sha256(row.path.encode()).hexdigest()
        real.append(manifest.Output(row.path, row.task, row.asof, row.role, sha, 1))
    return real


def test_prune_keeps_limits_and_reports_orphaned_outputs(tmp_path: Path) -> None:
    base, runs = tmp_path / "artifacts", tmp_path / "artifacts" / "_runs"
    run_ids = []
    for n in range(4):
        rows = _write_outputs(base, outputs(1, salt=str(n)))
        ident = identity(vcs_ref=str(n) * 40)
        run_ids.append(record.write(runs, ident, rows, path_base="artifact_directory").run_id)
    found = retention.prune(runs, base, fleet_directory=tmp_path / "delivery", max_records=2)
    assert len(list(runs.glob("*.json"))) == 2
    assert {o.run_id for o in found} == set(run_ids[:2])  # the two oldest
    assert all(o.attempt == 1 for o in found) and len(found) == 2 * len(outputs(1))
    assert all((base / o.path).is_file() for o in found)  # outputs are never deleted


def test_prune_waits_for_a_writer_holding_the_record_lock(tmp_path: Path) -> None:
    import threading

    import filelock

    from bagel_mcp.provenance import keys

    base, runs = tmp_path / "artifacts", tmp_path / "artifacts" / "_runs"
    result = record.write(
        runs, identity(), _write_outputs(base, outputs(1)), path_base="artifact_directory"
    )
    record_path = runs / keys.storage_name(result.run_id)
    writer = filelock.FileLock(str(record_path) + ".lock")
    writer.acquire()
    pruner = threading.Thread(
        target=retention.prune,
        args=(runs, base),
        kwargs={"fleet_directory": tmp_path / "delivery", "max_records": 0},
    )
    pruner.start()
    pruner.join(timeout=0.5)
    assert pruner.is_alive() and record_path.exists()  # blocked behind the writer
    writer.release()
    pruner.join(timeout=10)
    assert not pruner.is_alive() and not record_path.exists()


def test_prune_never_touches_a_managed_release(tmp_path: Path) -> None:
    delivery = tmp_path / "delivery"
    runs = delivery / "releases" / "r1" / "artifacts" / "_runs"
    runs.mkdir(parents=True)
    with pytest.raises(retention.ManagedRootError):
        retention.prune(runs, runs.parent, fleet_directory=delivery, max_records=0)


def test_a_tampered_manifest_name_never_deletes_files_outside_the_records(
    tmp_path: Path,
) -> None:
    import json

    from bagel_mcp.provenance import keys

    base, runs = tmp_path / "artifacts", tmp_path / "artifacts" / "_runs"
    rows = _write_outputs(base, outputs(1))
    result = record.write(runs, identity(), rows, path_base="artifact_directory")
    victim = base / rows[0].path
    record_path = runs / keys.storage_name(result.run_id)
    raw = json.loads(record_path.read_text())
    raw["attempts"][0]["outputs"]["manifest"]["file"] = "../" + rows[0].path
    record_path.write_text(json.dumps(raw))
    with pytest.raises(record.RecordError):
        record.read(runs, result.run_id)  # the pin's file name is validated
    retention.prune(runs, base, fleet_directory=tmp_path / "delivery", max_records=0)
    assert victim.exists()  # deletion names come from the key and attempt only
    assert not record_path.exists()


def test_a_source_that_keeps_changing_while_hashed_gets_no_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "log.mcap"
    source.write_bytes(b"x" * 10)
    real = fingerprint.sha256_file

    def rewriting(path: Path, progress: object = None) -> str:
        digest = real(path, progress)
        path.write_bytes(path.read_bytes() + b"y")  # rewritten mid-read
        return digest

    monkeypatch.setattr(fingerprint, "sha256_file", rewriting)
    cache = fingerprint.FingerprintCache(tmp_path / "cache")
    with pytest.raises(fingerprint.SourceChangedError):
        cache.fingerprint(source)
    assert cache.lookup(source) is None


def test_a_change_during_one_read_is_retried_against_a_stable_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "log.mcap"
    source.write_bytes(b"x" * 10)
    real, calls = fingerprint.sha256_file, []

    def once(path: Path, progress: object = None) -> str:
        digest = real(path, progress)
        calls.append(digest)
        if len(calls) == 1:
            path.write_bytes(b"z" * 10)
        return digest

    monkeypatch.setattr(fingerprint, "sha256_file", once)
    sha = fingerprint.FingerprintCache(tmp_path / "cache").fingerprint(source)
    assert sha == hashlib.sha256(b"z" * 10).hexdigest() and len(calls) == 2


def test_a_tree_whose_files_change_between_reads_gets_no_mixed_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bag = tmp_path / "bag"
    bag.mkdir()
    (bag / "a.mcap").write_bytes(b"a1")
    (bag / "b.mcap").write_bytes(b"b1")
    cache = fingerprint.FingerprintCache(tmp_path / "cache")
    real = cache.fingerprint

    def writer_between_files(path: Path, progress: object = None) -> str:
        sha = real(path, progress)
        if Path(path).name == "a.mcap":  # a writer updates a, then b, mid-tree
            (bag / "a.mcap").write_bytes((bag / "a.mcap").read_bytes() + b"+")
            (bag / "b.mcap").write_bytes((bag / "b.mcap").read_bytes() + b"+")
        return sha

    monkeypatch.setattr(cache, "fingerprint", writer_between_files)
    with pytest.raises(fingerprint.SourceChangedError):
        fingerprint.source(str(bag), cache)


def test_a_tree_that_settles_is_fingerprinted_from_one_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bag = tmp_path / "bag"
    bag.mkdir()
    (bag / "a.mcap").write_bytes(b"a1")
    (bag / "b.mcap").write_bytes(b"b1")
    cache = fingerprint.FingerprintCache(tmp_path / "cache")
    real, changed = cache.fingerprint, []

    def once(path: Path, progress: object = None) -> str:
        sha = real(path, progress)
        if not changed:
            changed.append(True)
            (bag / "b.mcap").write_bytes(b"b2")
        return sha

    monkeypatch.setattr(cache, "fingerprint", once)
    tree = fingerprint.source(str(bag), cache)
    expected = fingerprint.source(str(bag), fingerprint.FingerprintCache(tmp_path / "fresh"))
    assert tree == expected


def test_a_record_carrying_another_runs_key_never_touches_that_run(tmp_path: Path) -> None:
    """Reviewer repro: record A edited to carry B's run_id, made oldest, then pruned."""
    import json
    import os

    from bagel_mcp.provenance import keys

    base, runs = tmp_path / "artifacts", tmp_path / "artifacts" / "_runs"
    a = record.write(
        runs,
        identity(vcs_ref="a" * 40),
        _write_outputs(base, outputs(1, "a")),
        path_base="artifact_directory",
    )
    b = record.write(
        runs,
        identity(vcs_ref="b" * 40),
        _write_outputs(base, outputs(1, "b")),
        path_base="artifact_directory",
    )
    a_path = runs / keys.storage_name(a.run_id)
    raw = json.loads(a_path.read_text())
    raw["run_id"] = b.run_id
    a_path.write_text(json.dumps(raw))
    os.utime(a_path, ns=(1, 1))  # oldest
    with pytest.raises(record.RecordConflictError):
        record.read_path(a_path)
    retention.prune(runs, base, fleet_directory=tmp_path / "delivery", max_records=1)
    b_run = record.read(runs, b.run_id)
    assert b_run is not None
    assert record.read_outputs(runs, b_run, b_run.attempts[0])  # B's manifest survives
    assert not a_path.exists()


def test_orphan_marking_never_follows_a_symlink_out_of_the_base(tmp_path: Path) -> None:
    base, runs = tmp_path / "artifacts", tmp_path / "artifacts" / "_runs"
    rows = _write_outputs(base, outputs(1))
    secret = tmp_path / "outside.bin"
    secret.write_bytes((base / rows[0].path).read_bytes())
    (base / rows[0].path).unlink()
    (base / rows[0].path).symlink_to(secret)
    result = record.write(runs, identity(), rows, path_base="artifact_directory")
    run = record.read(runs, result.run_id)
    found = {o.path for o in record.surviving_outputs(runs, run.run_id, run.attempts[0], base)}
    assert rows[0].path not in found
