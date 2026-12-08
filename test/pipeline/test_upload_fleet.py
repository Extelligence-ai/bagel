"""Paired fleet upload retries and managed capture durability."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from bagel_mcp.pipeline.tasks.upload.fleet import UploadFilesToFleet
from bagel_mcp.sink.publish import capture_metadata, uploads


@pytest.fixture(autouse=True)
def isolated_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bagel_mcp.settings import settings

    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
    monkeypatch.setattr(settings, "ARTIFACT_DIRECTORY", str(tmp_path / "artifacts"))
    monkeypatch.setattr(settings, "FLEET_DELIVERY_DIRECTORY", str(tmp_path / "delivery"))


def test_pipeline_attaches_run_build_labels_without_aws_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "clip.mcap"
    path.write_bytes(b"clip")
    client = Mock()
    monkeypatch.setattr(
        "bagel_mcp.sink.publish.capture_metadata.load_identity",
        lambda _: SimpleNamespace(tenant="org", robot_id="robot", installation_id="install"),
    )
    monkeypatch.setattr("bagel_mcp.pipeline.tasks.upload.fleet.UploadClient", lambda *args: client)
    capture_metadata.stamp(path, capture_metadata.current_owner())
    provenance = {
        "build_id": "v2",
        "anomaly_labels": [{"label": "stall", "t_start": 1, "t_end": 2}],
    }
    UploadFilesToFleet(str(path), "run-1", "real", provenance).execute(0, None)
    manifest = client.upload.call_args.args[1]
    assert manifest == {
        **provenance,
        "run_id": "run-1",
        "origin": "real",
        "filename": "clip.mcap",
        "size_bytes": 4,
        "sha256": hashlib.sha256(b"clip").hexdigest(),
    }


def test_lost_put_response_confirms_existing_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "clip.mcap"
    path.write_bytes(b"clip")
    client = uploads.UploadClient(tmp_path)
    requests = []

    def request(operation: str, payload: dict) -> dict:
        requests.append((operation, payload))
        return {
            "upload_id": "receipt",
            "confirmed": False,
            "url": "https://storage/file",
            "headers": {"x-amz-checksum-sha256": "checksum"},
        }

    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(httpx.Client, "put", lambda *a, **kw: httpx.Response(412))
    client.upload(path, {"size_bytes": 4})
    assert requests[-1] == ("confirm", {"upload_id": "receipt"})


def test_pending_survives_failure_restart_and_never_moves_to_other_org(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "releases" / "revision"
    release.mkdir(parents=True)
    artifact = release / "clip.mcap"
    artifact.write_bytes(b"clip")
    owner = {"tenant_id": "org-1", "robot_id": "robot-1", "installation_id": "install-1"}
    uploads.enqueue(release, artifact, {"run_id": "run-1", "origin": "real"}, owner)
    receipts = list(release.glob("uploads/*.json"))
    assert len(receipts) == 1
    assert json.loads(receipts[0].read_text())["owner"] == owner
    identity = SimpleNamespace(tenant="other-org", robot_id="robot-1", installation_id="install-1")
    monkeypatch.setattr(uploads, "load_identity", lambda _: identity)
    send = Mock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(uploads.UploadClient, "upload", send)
    uploads.flush_pending(tmp_path / "releases", tmp_path / "identity")
    send.assert_not_called()
    identity.tenant = "org-1"
    uploads.flush_pending(tmp_path / "releases", tmp_path / "identity")
    assert receipts[0].exists()
    send.side_effect = None
    uploads.flush_pending(tmp_path / "releases", tmp_path / "identity")
    assert not receipts[0].exists()
    assert receipts[0].with_suffix(".confirmed").exists()
    uploads.flush_pending(tmp_path / "releases", tmp_path / "identity")
    assert send.call_count == 2
    assert artifact.exists()


def test_manifest_changes_with_content_and_retains_exact_provenance(tmp_path: Path) -> None:
    path = tmp_path / "clip.mcap"
    path.write_bytes(b"one")
    provenance = {"run_id": "run", "origin": "sim", "t_start": 1.25, "t_end": 3.5}
    first = uploads.manifest_for(path, path.name, provenance)
    path.write_bytes(b"two")
    second = uploads.manifest_for(path, path.name, provenance)
    assert first["sha256"] != second["sha256"]
    assert all(second[k] == v for k, v in provenance.items())


def test_certificate_owner_is_checked_again_on_every_signed_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    import bagel_mcp.sink.publish

    monkeypatch.setattr(bagel_mcp.sink.publish, "require_fleet", lambda: None)
    key = ec.generate_private_key(ec.SECP256R1())
    key_path = tmp_path / "robot.key"
    cert_path = tmp_path / "robot.crt"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    identity = SimpleNamespace(
        tenant="org",
        robot_id="robot",
        enroll_url="https://fleet.example/enroll",
        cert_path=cert_path,
        key_path=key_path,
    )
    monkeypatch.setattr(uploads, "load_identity", lambda _: identity)
    post = Mock(return_value=httpx.Response(200, json={"upload_id": "one"}))
    monkeypatch.setattr(httpx.Client, "post", post)
    client = uploads.UploadClient(tmp_path, {"tenant_id": "org", "robot_id": "robot"})
    for cn in ("org/robot", "other-org/other-robot"):
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(timezone.utc))
            .not_valid_after(datetime.now(timezone.utc) + timedelta(days=1))
            .sign(key, hashes.SHA256())
        )
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        if cn == "org/robot":
            client.request("presigned", {"filename": "clip.mcap"})
            envelope = post.call_args.kwargs["json"]
            import base64

            message = (
                "fleet-upload-v1\nPOST\n/fleet/uploads/presigned\n"
                + str(envelope["timestamp"])
                + "\n"
                + uploads.canonical(envelope["payload"])
            ).encode()
            cert.public_key().verify(
                base64.b64decode(envelope["signature"]), message, ec.ECDSA(hashes.SHA256())
            )
        else:
            # Even if identity.yaml is stale, use the same certificate snapshot
            # for ownership validation and the outgoing signed request.
            with pytest.raises(ValueError, match="another enrollment"):
                client.request("presigned", {"filename": "clip.mcap"})
    assert post.call_count == 1


def test_disabled_fleet_cannot_send_upload_proofs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.settings import settings
    from bagel_mcp.sink.publish import FleetDisabledError

    monkeypatch.setattr(settings, "FLEET_ENABLED", False)
    with pytest.raises(FleetDisabledError):
        uploads.UploadClient(tmp_path).request("presigned", {})


def test_signed_storage_url_is_redacted_from_real_httpx_request_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    path = tmp_path / "clip.mcap"
    path.write_bytes(b"clip")
    client = uploads.UploadClient(tmp_path)
    grant = {
        "upload_id": "receipt",
        "confirmed": False,
        "url": "https://storage/file?X-Amz-Credential=private-id&X-Amz-Signature=private-signature",
        "headers": {},
    }
    monkeypatch.setattr(client, "request", lambda *args: grant)
    original = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original(transport=transport, **kwargs))
    with caplog.at_level(logging.INFO, logger="httpx"):
        client.upload(path, {"size_bytes": 4})
    assert "HTTP Request: PUT https://storage/file?redacted" in caplog.text
    assert "private-id" not in caplog.text
    assert "private-signature" not in caplog.text


def test_pipeline_retry_keeps_original_owner_after_repairing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from bagel_mcp.pipeline.tasks.upload import fleet
    from test.sink.publish.test_identity import _build_ca_and_robot_cert

    key = ec.generate_private_key(ec.SECP256R1())
    key_path, cert_path = tmp_path / "robot.key", tmp_path / "robot.crt"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    current = SimpleNamespace(
        installation_id="install-a",
        tenant="tenant-a",
        robot_id="robot-a",
        enroll_url="https://fleet.example",
        key_path=key_path,
        cert_path=cert_path,
    )
    monkeypatch.setattr(capture_metadata, "load_identity", lambda _: current)
    monkeypatch.setattr(uploads, "load_identity", lambda _: current)
    post = Mock(side_effect=RuntimeError("network unavailable"))
    monkeypatch.setattr(httpx.Client, "post", post)
    path = tmp_path / "capture.mcap"
    path.write_bytes(b"tenant-a capture")
    monkeypatch.setattr(fleet.settings, "ARTIFACT_DIRECTORY", str(tmp_path / "artifacts"))
    capture_metadata.stamp(path, capture_metadata.current_owner())
    task = UploadFilesToFleet(str(path), "run-a", "simulation")
    cert_path.write_bytes(_build_ca_and_robot_cert("tenant-a/robot-a", key.public_key())[0])
    with pytest.raises(RuntimeError, match="network unavailable"):
        task.execute(0, None)
    current.tenant, current.robot_id = "tenant-b", "robot-b"
    cert_path.write_bytes(_build_ca_and_robot_cert("tenant-b/robot-b", key.public_key())[0])
    retry = UploadFilesToFleet(str(path), "run-a", "simulation")
    retry.execute(0, None)
    assert retry.quarantined == 1
    assert post.call_count == 1
    assert path.read_bytes() == b"tenant-a capture"


def test_unpaired_upload_task_construction_does_not_load_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load = Mock(side_effect=ValueError("not paired"))
    monkeypatch.setattr("bagel_mcp.sink.publish.capture_metadata.load_identity", load)
    UploadFilesToFleet("clip.mcap", "unpaired-run", "simulation")
    load.assert_not_called()


def test_capture_before_first_upload_keeps_recorded_owner_and_reused_run_is_independent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = SimpleNamespace(tenant="a", robot_id="robot", installation_id="install-a")
    monkeypatch.setattr(capture_metadata, "load_identity", lambda _: identity)
    first = tmp_path / "first.mcap"
    first.write_bytes(b"old capture")
    capture_metadata.stamp(first, capture_metadata.current_owner())
    identity.tenant, identity.installation_id = "b", "install-b"
    second = tmp_path / "second.mcap"
    second.write_bytes(b"new capture")
    capture_metadata.stamp(second, capture_metadata.current_owner())
    send = Mock()
    monkeypatch.setattr(uploads.UploadClient, "upload", send)
    task = UploadFilesToFleet(str(tmp_path), "same-run", "simulation")
    task.execute(0, None)
    assert task.quarantined == 1
    assert send.call_count == 1
    assert send.call_args.args[0] == second
    assert first.read_bytes() == b"old capture"
    assert not any("capture-ownership" in str(call.args[0]) for call in send.call_args_list)


def test_unstamped_or_modified_capture_is_quarantined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = SimpleNamespace(tenant="a", robot_id="r", installation_id="i")
    monkeypatch.setattr(capture_metadata, "load_identity", lambda _: identity)
    path = tmp_path / "clip.mcap"
    path.write_bytes(b"before")
    task = UploadFilesToFleet(str(path), "run", "simulation")
    send = Mock()
    monkeypatch.setattr(uploads.UploadClient, "upload", send)
    task.execute(0, None)
    assert task.quarantined == 1
    capture_metadata.stamp(path, capture_metadata.current_owner())
    path.write_bytes(b"changed")
    task.execute(0, None)
    assert task.quarantined == 1
    send.assert_not_called()


def test_pipeline_stamps_identity_from_before_capture_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.pipeline.base import Pipeline

    identity = SimpleNamespace(tenant="a", robot_id="r", installation_id="old")
    monkeypatch.setattr(capture_metadata, "load_identity", lambda _: identity)
    path = tmp_path / "clip.mcap"

    class Capture:
        upload = False

        def execute(self, *args: object) -> list[Path]:
            path.write_bytes(b"recorded under A")
            identity.tenant, identity.installation_id = "b", "replacement"
            return [path]

    pipeline = Pipeline(
        "capture",
        "site",
        "robot",
        str(tmp_path),
        False,
        SimpleNamespace(topic="sensor"),
        [],
        [(Capture(), None)],
        False,
    )
    pipeline.run_at(1)
    assert capture_metadata.recorded_owner(path) == {
        "tenant_id": "a",
        "robot_id": "r",
        "installation_id": "old",
    }
    send = Mock()
    monkeypatch.setattr(uploads.UploadClient, "upload", send)
    task = UploadFilesToFleet(str(path), "run", "simulation")
    task.execute(0, None)
    assert task.quarantined == 1
    send.assert_not_called()


def test_path_replacement_after_verification_cannot_change_uploaded_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = SimpleNamespace(tenant="a", robot_id="r", installation_id="i")
    monkeypatch.setattr(capture_metadata, "load_identity", lambda _: identity)
    path = tmp_path / "capture.mcap"
    path.write_bytes(b"tenant-a capture")
    capture_metadata.stamp(path, capture_metadata.current_owner())
    sent = []

    def request(self: object, operation: str, payload: dict) -> dict:
        if operation == "presigned":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"tenant-b replacement")
            replacement.replace(path)
            return {
                "confirmed": False,
                "url": "https://storage.example/file",
                "headers": {},
                "upload_id": "one",
            }
        return {"confirmed": True}

    def put(self: object, url: str, **kwargs: object) -> httpx.Response:
        sent.append(kwargs["content"].read())
        return httpx.Response(200)

    monkeypatch.setattr(uploads.UploadClient, "request", request)
    monkeypatch.setattr(httpx.Client, "put", put)
    UploadFilesToFleet(str(path), "run", "simulation").execute(0, None)
    assert sent == [b"tenant-a capture"]
    assert path.read_bytes() == b"tenant-b replacement"


def test_metadata_write_failure_keeps_local_output_and_quarantines_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = SimpleNamespace(tenant="a", robot_id="r", installation_id="i")
    monkeypatch.setattr(capture_metadata, "load_identity", lambda _: identity)
    monkeypatch.setattr(capture_metadata, "_atomic_write", Mock(side_effect=OSError("read only")))
    path = tmp_path / "local.mcap"
    path.write_bytes(b"local output")
    capture_metadata.stamp_outputs([path], capture_metadata.current_owner())
    task = UploadFilesToFleet(str(path), "run", "simulation")
    send = Mock()
    monkeypatch.setattr(uploads.UploadClient, "upload", send)
    task.execute(0, None)
    assert task.quarantined == 1
    assert path.read_bytes() == b"local output"
    send.assert_not_called()


def test_failed_restamp_never_reuses_old_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "clip"
    path.write_bytes(b"same bytes")
    owner = {"tenant_id": "a", "robot_id": "r", "installation_id": "i"}
    capture_metadata.stamp(path, owner)
    path.write_bytes(b"same bytes")
    monkeypatch.setattr(capture_metadata, "_atomic_write", Mock(side_effect=OSError("full")))
    capture_metadata.stamp_outputs([path], {**owner, "tenant_id": "b"})
    assert capture_metadata.recorded_owner(path) is None


def test_unreadable_file_does_not_abort_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad, good = tmp_path / "bad", tmp_path / "good"
    good.write_bytes(b"clip")
    owner = {"tenant_id": "a", "robot_id": "r", "installation_id": "i"}
    capture_metadata.stamp(good, owner)
    monkeypatch.setattr(capture_metadata, "current_owner", lambda: owner)
    task = UploadFilesToFleet(str(tmp_path), "run", "sim")
    monkeypatch.setattr(task, "_source_files", lambda: [(bad, "bad"), (good, "good")])
    client = Mock()
    monkeypatch.setattr("bagel_mcp.pipeline.tasks.upload.fleet.UploadClient", lambda *a: client)
    task.execute(0, None)
    assert task.quarantined == 1
    assert client.upload.call_count == 1


@pytest.mark.parametrize("receipt_state", [True, False, None, "true"])
def test_missing_local_file_recovers_confirmed_remote_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt_state: object
) -> None:
    root = tmp_path / "releases"
    release = root / "release"
    release.mkdir(parents=True)
    path = release / "clip"
    path.write_bytes(b"clip")
    owner = {"tenant_id": "a", "robot_id": "r", "installation_id": "i"}
    uploads.enqueue(release, path, {"run_id": "run", "origin": "sim"}, owner)
    path.unlink()
    monkeypatch.setattr(
        uploads,
        "load_identity",
        lambda _: SimpleNamespace(tenant="a", robot_id="r", installation_id="i"),
    )
    request = Mock(
        side_effect=[
            {"upload_id": "remote", "confirmed": False},
            {"status": "queued"},
            {"upload_id": "remote", "confirmed": receipt_state},
        ]
    )
    monkeypatch.setattr(uploads.UploadClient, "request", request)
    assert uploads.flush_pending(root, tmp_path / "identity")["uploaded"] == int(
        receipt_state is True
    )
    assert request.call_args_list[1].args == ("confirm", {"upload_id": "remote"})
    assert len(list(release.glob("uploads/*.confirmed"))) == int(receipt_state is True)
    assert len(list(release.glob("uploads/*.json"))) == int(receipt_state is not True)


@pytest.mark.parametrize("failure", ["owner", "stamp", "disabled"])
def test_capture_metadata_failure_preserves_ordinary_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from bagel_mcp.pipeline.base import Pipeline
    from bagel_mcp.settings import settings

    path = tmp_path / "local-output.mcap"
    owner = {"tenant_id": "old", "robot_id": "r", "installation_id": "old"}
    path.write_bytes(b"previous")
    capture_metadata.stamp(path, owner)

    def fail(*args: object) -> None:
        raise RuntimeError("metadata unavailable")

    if failure == "disabled":
        monkeypatch.setattr(settings, "FLEET_ENABLED", False)
        monkeypatch.setattr(
            capture_metadata, "current_owner", lambda: pytest.fail("disabled stamp")
        )
    else:
        monkeypatch.setattr(
            capture_metadata, "current_owner" if failure == "owner" else "stamp_outputs", fail
        )

    class Capture:
        upload = False

        def execute(self, *args: object) -> list[Path]:
            path.write_bytes(b"new local output")
            return [path]

    pipeline = Pipeline(
        "local",
        "site",
        "robot",
        str(tmp_path),
        False,
        SimpleNamespace(topic="sensor"),
        [],
        [(Capture(), None)],
        False,
    )
    pipeline.run_at(1)
    assert pipeline.summary.succeeded == 1
    assert path in pipeline._produced
    assert path.read_bytes() == b"new local output"
    assert capture_metadata.recorded_owner(path) is None


def test_fleet_upload_respects_disabled_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.settings import settings
    from bagel_mcp.sink.publish import FleetDisabledError

    monkeypatch.setattr(settings, "FLEET_ENABLED", False)
    monkeypatch.setattr(uploads.UploadClient, "upload", lambda *args: pytest.fail("uploaded"))
    with pytest.raises(FleetDisabledError):
        UploadFilesToFleet(str(tmp_path), "run", "simulation").execute(0, None)


def test_receipt_disappearing_during_scan_is_not_recreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "releases"
    receipt = root / "release" / "uploads" / "receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text("{}")
    monkeypatch.setattr(uploads, "load_identity", lambda _: SimpleNamespace(installation_id="i"))
    original = Path.read_text

    def renamed(path: Path, *args: object, **kwargs: object) -> str:
        if path == receipt:
            path.rename(path.with_suffix(".confirmed"))
            raise FileNotFoundError("confirmed concurrently")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", renamed)
    uploads.flush_pending(root, tmp_path)
    assert not receipt.exists()
    assert receipt.with_suffix(".confirmed").read_bytes() == b"{}"


def test_receipt_disappearing_before_stat_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = tmp_path / "release" / "uploads" / "missing.json"
    monkeypatch.setattr(uploads, "load_identity", lambda _: SimpleNamespace(installation_id="i"))
    monkeypatch.setattr(Path, "glob", lambda *args: iter([receipt]))
    assert uploads.flush_pending(tmp_path, tmp_path) == {
        "uploaded": 0,
        "quarantined": 0,
        "refused": 0,
        "requeued": 0,
    }


@pytest.mark.parametrize(
    "job_owner", [{"tenant_id": "a", "robot_id": "r", "installation_id": "ia"}, None, {}]
)
def test_managed_capture_first_stamp_uses_job_not_new_disk_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, job_owner: dict | None
) -> None:
    from bagel_mcp.pipeline.base import Pipeline
    from bagel_mcp.sink.publish.delivery import edge_query

    disk_owner = {"tenant_id": "b", "robot_id": "r", "installation_id": "ib"}
    monkeypatch.setattr(capture_metadata, "current_owner", lambda: disk_owner)
    output = tmp_path / "record.parquet"
    seen = []
    actual_stamp = capture_metadata.stamp

    def stamp(path: Path, owner: dict | None) -> None:
        seen.append(owner)
        actual_stamp(path, owner)
        # Observe the first stamp before upload enqueue can run, sharing query root.
        assert edge_query.owned_by_current_enrolment([path])[0] == {}

    monkeypatch.setattr(capture_metadata, "stamp", stamp)

    class Capture:
        upload = False

        def execute(self, *args: object) -> list[Path]:
            output.write_bytes(b"captured under old job")
            return [output]

    pipeline = Pipeline(
        "managed",
        "site",
        "r",
        str(tmp_path),
        False,
        SimpleNamespace(topic="sensor"),
        [],
        [(Capture(), None)],
        False,
    )
    pipeline.run_at(1, capture_owner=job_owner)
    assert pipeline.summary.succeeded == 1
    if job_owner:
        assert seen == [job_owner]
        uploads.enqueue(
            tmp_path, output, {"run_id": "r", "origin": "sim"}, job_owner, already_stamped=True
        )
        assert seen == [job_owner]  # enqueue must never restamp
    else:
        assert capture_metadata.recorded_owner(output) is None
        with pytest.raises(ValueError, match="quarantined"):
            uploads.enqueue(tmp_path, output, {}, disk_owner, already_stamped=True)


def test_pipeline_task_oversize_refusals_are_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.provenance.counters import Counters
    from bagel_mcp.settings import settings

    path = tmp_path / "clip.mcap"
    path.write_bytes(b"clip")
    monkeypatch.setattr(
        "bagel_mcp.sink.publish.capture_metadata.load_identity",
        lambda _: SimpleNamespace(tenant="org", robot_id="robot", installation_id="install"),
    )
    capture_metadata.stamp(path, capture_metadata.current_owner())

    class Client:
        def __init__(self, directory: Path, owner: dict, observe: object) -> None:
            self.observe = observe

        def upload(self, *_args: object, **_kwargs: object) -> None:
            self.observe(9000, True)
            raise uploads.RequestTooLargeError("too big")

    monkeypatch.setattr("bagel_mcp.pipeline.tasks.upload.fleet.UploadClient", Client)
    task = UploadFilesToFleet(str(path), "run-1", "real", {"anomaly_labels": ["x"] * 2000})
    task.execute(0, None)
    assert task.refused == 1 and path.exists()
    counters = Counters.for_artifacts(settings.ARTIFACT_DIRECTORY).snapshot()
    assert counters["uploads_refused"]["request_oversize"] == 1
    assert counters["upload_request_bytes"]["buckets"]["refused"] == 1
