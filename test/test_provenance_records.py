"""Run records and output manifests: bounded, verified, idempotent writes."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from bagel_mcp.provenance import keys, manifest, record

HEX = "0123456789abcdef0123456789abcdef"
ROLES = ("tactile_events", "tactile_frames", "tactile_calibration", "reduced", "reference")


def identity(**code: object) -> record.Identity:
    return record.Identity(
        code=record.Code(
            bagel_version="2.5.2",
            vcs_ref=code.get("vcs_ref", "a" * 40),
            dirty=code.get("dirty", False),
        ),
        source=record.Source(kind="mcap", sha256="b" * 64, hash_kind="full", size_bytes=10),
        pipeline=record.PipelineIdentity(
            name="tactile_reduce",
            config_digest="c" * 64,
            tasks=[record.Step(name="reduce", module="m", config_digest="d" * 64)],
        ),
    )


def outputs(fires: int, salt: str = "") -> list[manifest.Output]:
    rows = []
    for i in range(fires):
        asof = 1_700_000_000.0 + i * 0.05
        for role in ROLES:
            path = (
                "pipeline=tactile_reduce/task=reduce/datestr=2026-12-08/site=lab/asset=gripper/"
                f"log_id=3f9a2b1c-1234-5678-9abc-def012345678/{asof}.{role}.parquet"
            )
            sha = hashlib.sha256((path + salt).encode()).hexdigest()
            rows.append(manifest.Output(path, "reduce", asof, role, sha, 1000 + i))
    return rows


# -- output manifests -----------------------------------------------------------------------


def test_ten_thousand_fires_fit_the_manifest_cap_with_margin(tmp_path: Path) -> None:
    rows = outputs(10_000)  # 50k output rows
    result = record.write(tmp_path, identity(), rows, path_base="artifact_directory")
    run = record.read(tmp_path, result.run_id)
    pin = run.attempts[0].outputs.manifest
    assert pin.rows == 50_000
    assert pin.size_bytes * 3 <= manifest.MAX_BYTES  # at least 3x headroom
    json_bytes = (tmp_path / keys.storage_name(result.run_id)).stat().st_size
    assert json_bytes < 64 * 1024  # the JSON stays small no matter the fire count
    base, read_back = record.read_outputs(tmp_path, run, run.attempts[0])
    assert base == "artifact_directory" and len(read_back) == 50_000
    assert sorted(read_back, key=lambda o: o.path) == sorted(rows, key=lambda o: o.path)


def test_an_over_cap_manifest_is_refused_before_anything_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manifest, "MAX_BYTES", 4096)
    with pytest.raises(manifest.ManifestTooLargeError) as error:
        record.write(tmp_path, identity(), outputs(200), path_base="artifact_directory")
    assert error.value.code == "manifest_oversize"
    assert [p.name for p in tmp_path.iterdir() if not p.name.endswith(".lock")] == []


@pytest.fixture
def written(tmp_path: Path) -> tuple[Path, record.RunRecord]:
    result = record.write(tmp_path, identity(), outputs(20), path_base="artifact_directory")
    return tmp_path, record.read(tmp_path, result.run_id)


def _manifest_path(directory: Path, run: record.RunRecord) -> Path:
    return directory / run.attempts[0].outputs.manifest.file


def test_tampered_manifest_bytes_are_rejected(written: tuple) -> None:
    directory, run = written
    path = _manifest_path(directory, run)
    data = bytearray(path.read_bytes())
    data[100] ^= 0xFF
    path.write_bytes(bytes(data))
    with pytest.raises(manifest.ManifestInvalidError):
        record.read_outputs(directory, run, run.attempts[0])


def test_a_renamed_manifest_is_rejected(written: tuple) -> None:
    directory, run = written
    _manifest_path(directory, run).rename(directory / ("0" * 64 + ".outputs.parquet"))
    with pytest.raises(manifest.ManifestInvalidError):
        record.read_outputs(directory, run, run.attempts[0])
    pin = run.attempts[0].outputs.manifest.model_copy(
        update={"file": "0" * 64 + ".outputs.parquet"}
    )
    with pytest.raises(manifest.ManifestInvalidError):
        manifest.read(directory, keys.parse(run.run_id), 1, pin.model_dump())


def test_row_count_and_size_mismatches_are_rejected(written: tuple) -> None:
    directory, run = written
    pin = run.attempts[0].outputs.manifest.model_dump()
    key = keys.parse(run.run_id)
    with pytest.raises(manifest.ManifestInvalidError):
        manifest.read(directory, key, 1, {**pin, "rows": pin["rows"] + 1})
    with pytest.raises(manifest.ManifestInvalidError):
        manifest.read(directory, key, 1, {**pin, "size_bytes": pin["size_bytes"] + 1})


def test_an_oversize_manifest_file_is_rejected_before_parsing(
    written: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, run = written
    monkeypatch.setattr(manifest, "MAX_BYTES", 64)
    with pytest.raises(manifest.ManifestInvalidError, match="cap"):
        record.read_outputs(directory, run, run.attempts[0])


def test_a_manifest_carrying_another_run_id_is_rejected(tmp_path: Path) -> None:
    other = keys.parse("local:" + HEX)
    data = manifest.build(other, 1, "artifact_directory", outputs(2))
    victim = keys.parse("local:" + "f" * 32)
    path = tmp_path / keys.manifest_name(victim, 1)
    path.write_bytes(data)
    pin = manifest.reference(victim, 1, data, 10)
    with pytest.raises(manifest.ManifestInvalidError, match="metadata"):
        manifest.read(tmp_path, victim, 1, pin)


@pytest.mark.parametrize("bad", ["/etc/passwd", "../x.parquet", "a/../b", "a//b", "a\\b", ""])
def test_manifest_paths_must_be_plain_relative_paths(bad: str) -> None:
    rows = [manifest.Output(bad, "t", 0.0, "r", "0" * 64, 1)]
    with pytest.raises(manifest.ManifestInvalidError):
        manifest.build(keys.parse("local:" + HEX), 1, "artifact_directory", rows)


def test_manifest_bytes_are_deterministic() -> None:
    key = keys.parse("local:" + HEX)
    rows = outputs(50)
    assert manifest.build(key, 1, "release", rows) == manifest.build(key, 1, "release", rows[::-1])


# -- records ---------------------------------------------------------------------------------


def test_same_identity_and_result_is_idempotent(tmp_path: Path) -> None:
    first = record.write(tmp_path, identity(), outputs(3), path_base="artifact_directory")
    second = record.write(tmp_path, identity(), outputs(3), path_base="artifact_directory")
    assert (first.status, second.status) == ("created", "reproduced")
    assert first.run_id == second.run_id and second.attempt == 1
    run = record.read(tmp_path, first.run_id)
    assert len(run.attempts) == 1 and run.attempts[0].execution["reproduced"] == 1
    assert run.reproducible


def test_a_different_result_is_a_classified_attempt_and_reads_need_a_selection(
    tmp_path: Path,
) -> None:
    ident = identity()
    record.write(tmp_path, ident, outputs(3), path_base="artifact_directory")
    result = record.write(tmp_path, ident, outputs(3, salt="x"), path_base="artifact_directory")
    assert result.status == "new_attempt" and result.mismatch == "unexplained_same_code"
    run = record.read(tmp_path, result.run_id)
    with pytest.raises(record.AmbiguousAttemptError, match="2 attempts"):
        record.select(run)
    assert record.select(run, "latest").attempt == 2
    assert record.select(run, 1).attempt == 1
    with pytest.raises(record.RecordError):
        record.select(run, 3)


def test_mismatch_classes(tmp_path: Path) -> None:
    dirty = identity(dirty=True)
    record.write(tmp_path, dirty, outputs(2), path_base="artifact_directory")
    unknown = record.write(tmp_path, dirty, outputs(2, salt="1"), path_base="artifact_directory")
    assert unknown.mismatch == "unknown_code"
    changed = record.write(
        tmp_path,
        dirty,
        outputs(2, salt="2"),
        path_base="artifact_directory",
        code_detail={"libs": {"pyarrow": "99"}},
    )
    assert changed.mismatch == "code_changed"
    assert not record.read(tmp_path, changed.run_id).reproducible


LIBS = {"numpy": "2.5.4", "pyarrow": "18"}


def test_a_result_that_differs_only_by_machine_is_arch_changed(tmp_path: Path) -> None:
    ident = identity()
    x86 = {"machine": "x86_64", "system": "Linux", "libs": LIBS}
    record.write(tmp_path, ident, outputs(2), path_base="artifact_directory", code_detail=x86)
    same = record.write(
        tmp_path, ident, outputs(2, salt="1"), path_base="artifact_directory", code_detail=x86
    )
    assert same.mismatch == "unexplained_same_code"  # identical identity and detail
    arm = record.write(
        tmp_path,
        ident,
        outputs(2, salt="2"),
        path_base="artifact_directory",
        code_detail={"machine": "aarch64", "system": "Linux", "libs": LIBS},
    )
    assert arm.mismatch == "arch_changed"
    both = record.write(
        tmp_path,
        ident,
        outputs(2, salt="3"),
        path_base="artifact_directory",
        code_detail={"machine": "x86_64", "system": "Linux", "libs": {**LIBS, "numpy": "2.2.6"}},
    )
    assert both.mismatch == "code_changed"  # a library moved too
    missing = record.write(
        tmp_path, ident, outputs(2, salt="4"), path_base="artifact_directory", code_detail={}
    )
    assert missing.mismatch == "code_changed"  # no machine recorded: not an arch change


def _attempt_detail(detail: dict) -> record.Attempt:
    """An earlier attempt with this code detail (only the detail matters to classify)."""
    return record.Attempt(
        attempt=1,
        outputs=record.Outputs(
            count=0,
            by_task=[],
            manifest=record.ManifestPin(
                file="0" * 64 + ".outputs.parquet", sha256="0" * 64, size_bytes=0, rows=0
            ),
        ),
        result_digest="r",
        code_detail=detail,
    )


MAC = {"machine": "arm64", "system": "Darwin", "libs": LIBS}
LINUX_ARM = {"machine": "aarch64", "system": "Linux", "libs": LIBS}
LINUX_X86 = {"machine": "x86_64", "system": "Linux", "libs": LIBS}


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (MAC, LINUX_ARM, "platform_changed"),  # Darwin/arm64 vs Linux/aarch64
        ({**MAC, "machine": "x86_64"}, MAC, "arch_changed"),  # macOS Intel vs Apple silicon
        (LINUX_X86, LINUX_ARM, "arch_changed"),  # machine only
        (LINUX_ARM, {**LINUX_ARM, "system": "Darwin"}, "platform_changed"),  # system only
        (MAC, {**LINUX_ARM, "libs": {**LIBS, "numpy": "2.2.6"}}, "code_changed"),  # libs too
        ({"machine": "x86_64", "libs": LIBS}, LINUX_ARM, "code_changed"),  # no system: older
        (LINUX_ARM, {"machine": "aarch64", "libs": LIBS}, "code_changed"),  # no system: older
    ],
)
def test_platform_mismatch_classes(before: dict, after: dict, expected: str) -> None:
    assert record.classify(_attempt_detail(before), after, identity()) == expected


def test_a_darwin_arm64_and_a_linux_aarch64_run_get_different_run_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.provenance import code_identity

    build = {"build_id": "image-1", "vcs_ref": "a" * 40}
    run_ids = {}
    for os_name, arch in (("Darwin", "arm64"), ("Linux", "aarch64")):
        monkeypatch.setattr(code_identity.platform, "system", lambda os_name=os_name: os_name)
        monkeypatch.setattr(code_identity.platform, "machine", lambda arch=arch: arch)
        code = code_identity.current(build=build, root=None)
        ident = identity()
        ident = ident.model_copy(update={"code": record.Code(**code.identity)})
        result = record.write(
            tmp_path,
            ident,
            outputs(1, salt=os_name),
            path_base="artifact_directory",
            code_detail=code.detail,
        )
        assert result.status == "created"
        run = record.read(tmp_path, result.run_id)
        assert (run.identity.code.system, run.identity.code.machine) == (os_name, arch)
        assert run.attempts[0].code_detail["system"] == os_name
        run_ids[os_name] = result.run_id
    assert run_ids["Darwin"] != run_ids["Linux"]


def test_a_record_written_before_the_system_field_still_reads(tmp_path: Path) -> None:
    result = record.write(tmp_path, identity(), outputs(1), path_base="artifact_directory")
    path = tmp_path / keys.storage_name(result.run_id)
    data = json.loads(path.read_text())
    data["identity"]["code"].pop("system")
    path.write_text(json.dumps(data))
    assert record.read(tmp_path, result.run_id).identity.code.system is None


def test_x86_and_arm64_runs_of_the_same_inputs_get_different_run_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.provenance import code_identity

    build = {"build_id": "image-1", "vcs_ref": "a" * 40}
    results = {}
    for arch in ("x86_64", "aarch64"):
        monkeypatch.setattr(code_identity.platform, "machine", lambda arch=arch: arch)
        code = code_identity.current(build=build, root=None)
        ident = record.Identity(
            code=record.Code(**code.identity),
            source=record.Source(kind="mcap", sha256="b" * 64, hash_kind="full", size_bytes=10),
            pipeline=record.PipelineIdentity(
                name="tactile_reduce",
                config_digest="c" * 64,
                tasks=[record.Step(name="reduce", module="m", config_digest="d" * 64)],
            ),
        )
        results[arch] = record.write(
            tmp_path,
            ident,
            outputs(2, salt=arch),
            path_base="artifact_directory",
            code_detail=code.detail,
        )
    assert results["x86_64"].run_id != results["aarch64"].run_id
    assert {r.status for r in results.values()} == {"created"}
    run = record.read(tmp_path, results["aarch64"].run_id)
    assert run.identity.code.machine == "aarch64"
    assert run.attempts[0].code_detail["machine"] == "aarch64"


def test_a_record_written_before_the_machine_field_still_reads(tmp_path: Path) -> None:
    result = record.write(tmp_path, identity(), outputs(1), path_base="artifact_directory")
    path = tmp_path / keys.storage_name(result.run_id)
    data = json.loads(path.read_text())
    data["identity"]["code"].pop("machine")
    path.write_text(json.dumps(data))
    assert record.read(tmp_path, result.run_id).identity.code.machine is None


def test_local_records_keep_the_latest_five_attempts(tmp_path: Path) -> None:
    ident = identity()
    dropped = []
    for n in range(7):
        result = record.write(
            tmp_path, ident, outputs(1, salt=str(n)), path_base="artifact_directory"
        )
        dropped.extend(result.dropped)
    run = record.read(tmp_path, result.run_id)
    assert [a.attempt for a in run.attempts] == [3, 4, 5, 6, 7]
    assert [a.attempt for a in dropped] == [1, 2]
    manifests = {p.name for p in tmp_path.glob("*.outputs.parquet")}
    assert manifests == {a.outputs.manifest.file for a in run.attempts}


def test_managed_records_never_drop_attempts(tmp_path: Path) -> None:
    ident = record.Identity(
        code=record.Code(bagel_version="2.5.2", vcs_ref="a" * 40, dirty=False),
        fleet=record.FleetLink(
            target_id="tgt_" + HEX, bagel_event_id=HEX, pipeline_revision="e" * 64
        ),
    )
    key = keys.fleet("tgt_" + HEX, HEX)
    for n in range(7):
        record.write(
            tmp_path, ident, outputs(1, str(n)), path_base="release", key=key, keep_attempts=None
        )
    assert len(record.read(tmp_path, key).attempts) == 7


def test_a_different_identity_under_the_same_file_fails_closed(tmp_path: Path) -> None:
    result = record.write(tmp_path, identity(), outputs(1), path_base="artifact_directory")
    path = tmp_path / keys.storage_name(result.run_id)
    raw = json.loads(path.read_text())
    raw["identity"]["code"]["bagel_version"] = "9.9.9"
    path.write_text(json.dumps(raw))
    with pytest.raises(record.RecordConflictError):
        record.write(tmp_path, identity(), outputs(1), path_base="artifact_directory")


def test_a_record_stored_under_another_keys_file_is_rejected(tmp_path: Path) -> None:
    result = record.write(tmp_path, identity(), outputs(1), path_base="artifact_directory")
    other = keys.parse("local:" + HEX)
    (tmp_path / keys.storage_name(result.run_id)).rename(tmp_path / keys.storage_name(other))
    with pytest.raises(record.RecordConflictError):
        record.read(tmp_path, other)


def test_oversize_and_unknown_schema_records_are_rejected_before_use(tmp_path: Path) -> None:
    key = keys.parse("local:" + HEX)
    path = tmp_path / keys.storage_name(key)
    path.write_bytes(b" " * (record.MAX_RECORD_BYTES + 1))
    with pytest.raises(record.RecordError, match="cap"):
        record.read(tmp_path, key)
    path.write_text(json.dumps({"schema": "bagel.run.v2", "run_id": str(key)}))
    with pytest.raises(record.RecordError, match="unknown schema"):
        record.read(tmp_path, key)
    path.write_text(json.dumps({"schema": "bagel.run.v1", "run_id": str(key), "extra": 1}))
    with pytest.raises(record.RecordError, match="validation"):
        record.read(tmp_path, key)


def test_local_keys_are_the_digest_of_the_identity_only(tmp_path: Path) -> None:
    a = record.write(
        tmp_path,
        identity(),
        outputs(1),
        path_base="artifact_directory",
        context={"locator": "/data/one.mcap"},
    )
    b = record.write(
        tmp_path / "other",
        identity(),
        outputs(1),
        path_base="artifact_directory",
        context={"locator": "/moved/one.mcap", "parents": [{"run_id": a.run_id}]},
    )
    assert a.run_id == b.run_id  # locator and parent edges are not identity
    assert a.run_id != str(record.local_key(identity(vcs_ref="f" * 40)))


def test_no_temporary_files_are_left_behind(tmp_path: Path) -> None:
    record.write(tmp_path, identity(), outputs(5), path_base="artifact_directory")
    assert not list(tmp_path.glob("*.tmp"))


def test_build_id_is_part_of_the_local_key() -> None:
    base = identity()
    rebuilt = base.model_copy(update={"code": base.code.model_copy(update={"build_id": "b2"})})
    assert record.local_key(base) != record.local_key(rebuilt)


def test_dropped_attempts_report_surviving_outputs_before_their_manifests_go(
    tmp_path: Path,
) -> None:
    base, runs = tmp_path / "artifacts", tmp_path / "artifacts" / "_runs"
    ident = identity()
    first_rows = []
    for n in range(6):
        rows = []
        for row in outputs(1, salt=str(n)):
            path = base / (str(n) + "-" + row.path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(row.path.encode() + str(n).encode())
            rows.append(
                manifest.Output(
                    str(n) + "-" + row.path,
                    row.task,
                    row.asof,
                    row.role,
                    hashlib.sha256(row.path.encode() + str(n).encode()).hexdigest(),
                    1,
                )
            )
        first_rows = first_rows or rows
        result = record.write(runs, ident, rows, path_base="artifact_directory", output_base=base)
    assert [a.attempt for a in result.dropped] == [1]
    assert sorted(o.path for o in result.orphaned) == sorted(o.path for o in first_rows)
    assert not (runs / result.dropped[0].outputs.manifest.file).exists()


def test_a_reproduction_restores_a_missing_or_corrupt_manifest(tmp_path: Path) -> None:
    rows = outputs(3)
    first = record.write(tmp_path, identity(), rows, path_base="artifact_directory")
    run = record.read(tmp_path, first.run_id)
    path = tmp_path / keys.manifest_name(first.run_id, 1)
    for damage in (lambda: path.unlink(), lambda: path.write_bytes(b"garbage")):
        damage()
        again = record.write(tmp_path, identity(), rows, path_base="artifact_directory")
        assert again.status == "reproduced"
        _, read_back = record.read_outputs(tmp_path, run, run.attempts[0])
        assert len(read_back) == len(rows)


def test_a_manifest_that_cannot_be_restored_refuses_the_reproduction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = outputs(3)
    first = record.write(tmp_path, identity(), rows, path_base="artifact_directory")
    (tmp_path / keys.manifest_name(first.run_id, 1)).unlink()
    real_build = manifest.build
    monkeypatch.setattr(manifest, "build", lambda *a: real_build(*a) + b"different writer bytes")
    with pytest.raises(record.RecordError, match="restored"):
        record.write(tmp_path, identity(), rows, path_base="artifact_directory")
    run = record.read(tmp_path, first.run_id)
    assert run.attempts[0].execution.get("reproduced", 0) == 0
