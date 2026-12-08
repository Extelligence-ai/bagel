"""Fleet request bodies stay under the 8 KB gateway limit, refused locally otherwise."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from bagel_mcp.provenance.counters import Counters
from bagel_mcp.sink.publish import uploads

HEX = "0123456789abcdef" * 2


def _certificate(ca_key: object, leaf_key: ec.EllipticCurvePrivateKey) -> str:
    """A CA-issued leaf with the extensions an enrollment CA typically adds."""
    now = datetime.now(timezone.utc)
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Fleet Robot Issuing CA 2026")])
    # The CN is tenant/robot_id, at most 64 characters.
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "t" * 31 + "/" + "r" * 32)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=90))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, False, False, False, False),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.UniformResourceIdentifier("urn:robot:" + HEX)]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode()


@pytest.fixture(scope="module")
def certificates() -> dict[str, str]:
    leaf = ec.generate_private_key(ec.SECP256R1())
    return {
        "ec-ca": _certificate(ec.generate_private_key(ec.SECP384R1()), leaf),
        # Conservative upper bound: an RSA-4096 issuing CA makes the longest signature.
        "rsa4096-ca": _certificate(rsa.generate_private_key(65537, 4096), leaf),
    }


def managed_manifest() -> dict:
    """The largest manifest the managed capture worker produces (event trigger, max build)."""
    return {
        "run_id": "tgt_" + HEX,
        "origin": "real",
        "pipeline_id": "a" * 64,
        "pipeline_revision": "e" * 64,
        "bagel_event_id": HEX,
        "t_start": 1765000000.123456,
        "t_end": 1765000005.123456,
        "trigger": {
            "kind": "event",
            "topic": "/" + "t" * 199,
            "field": ["f" * 64] * 8,
            "operator": "gte",
            "value": -1.7976931348623157e308,
            "debounce_seconds": 3600,
        },
        "trigger_t": 1765000005.123456,
        "lookback_s": 3600,
        "lookahead_s": 0,
        "build_id": "b" * 200,
        "vcs_ref": "c" * 100,
        "filename": "x" * 120 + ".parquet",
        "sha256": "d" * 64,
        "size_bytes": 2**40,
    }


def test_managed_capture_bodies_stay_well_under_the_escalation_threshold(
    certificates: dict[str, str],
) -> None:
    """Body-size measurement for the managed path: the worst case is far below 6 KiB."""
    for name, pem in certificates.items():
        sizes = uploads.measure_request(managed_manifest(), pem)
        print(name, sizes)  # noqa: T201 -- reported in the PR as the measurement
        assert sizes["body_bytes"] < 6 * 1024
        assert sizes["manifest_canonical_bytes"] <= 4096


def test_inline_anomaly_labels_reach_the_limit_and_are_refused_locally(
    certificates: dict[str, str],
) -> None:
    base = {"run_id": "run-1", "origin": "real", "filename": "clip.mcap", "sha256": "d" * 64}
    label = {"label": "gripper_stall", "t_start": 1765000000.123, "t_end": 1765000001.456}
    count = 0
    while (
        uploads.measure_request({**base, "anomaly_labels": [label] * count}, certificates["ec-ca"])[
            "body_bytes"
        ]
        < uploads.MAX_REQUEST_BODY_BYTES
    ):
        count += 1
    print("anomaly labels before refusal:", count)  # noqa: T201
    assert 50 < count < 200  # tens of labels are fine; an unbounded list is not


@pytest.fixture
def signed_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificates: dict[str, str]
) -> SimpleNamespace:
    import bagel_mcp.sink.publish

    monkeypatch.setattr(bagel_mcp.sink.publish, "require_fleet", lambda: None)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "org/robot")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    (tmp_path / "robot.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (tmp_path / "robot.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    identity = SimpleNamespace(
        tenant="org",
        robot_id="robot",
        enroll_url="https://fleet.example/enroll",
        cert_path=tmp_path / "robot.crt",
        key_path=tmp_path / "robot.key",
    )
    monkeypatch.setattr(uploads, "load_identity", lambda _: identity)
    post = Mock(return_value=httpx.Response(200, json={"upload_id": "one", "confirmed": True}))
    monkeypatch.setattr(httpx.Client, "post", post)
    seen: list = []
    client = uploads.UploadClient(
        tmp_path, {"tenant_id": "org", "robot_id": "robot"}, lambda n, r: seen.append((n, r))
    )
    return SimpleNamespace(client=client, post=post, seen=seen)


def test_the_measured_size_is_exactly_what_is_sent(signed_client: SimpleNamespace) -> None:
    signed_client.client.request("presigned", {"filename": "clip.mcap"})
    sent = signed_client.post.call_args.kwargs["json"]
    url = signed_client.post.call_args.args[0]
    assert signed_client.seen == [(len(httpx.Request("POST", url, json=sent).content), False)]


def test_an_oversize_body_is_refused_before_any_network_io(
    signed_client: SimpleNamespace,
) -> None:
    with pytest.raises(uploads.RequestTooLargeError) as error:
        signed_client.client.request("presigned", {"filename": "clip.mcap", "pad": "x" * 8000})
    assert error.value.code == "request_oversize" and "8000" in str(error.value)
    signed_client.post.assert_not_called()
    assert signed_client.seen[-1][1] is True and signed_client.seen[-1][0] >= 8000


def test_oversize_receipts_are_parked_counted_and_not_retried_under_the_same_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "releases" / "rev1"
    release.mkdir(parents=True)
    artifact = release / "clip.csv"
    artifact.write_bytes(b"clip")
    owner = {"tenant_id": "org", "robot_id": "robot", "installation_id": "install"}
    uploads.enqueue(release, artifact, {"run_id": "r", "anomaly_labels": ["x" * 9000]}, owner)
    monkeypatch.setattr(
        uploads,
        "load_identity",
        lambda _: SimpleNamespace(tenant="org", robot_id="robot", installation_id="install"),
    )

    def upload(
        self: uploads.UploadClient, path: Path, manifest: dict, source: object = None
    ) -> None:
        self.observe(9100, True)
        raise uploads.RequestTooLargeError("too big")

    monkeypatch.setattr(uploads.UploadClient, "upload", upload)
    assert uploads.flush_pending(tmp_path / "releases", tmp_path)["refused"] == 1
    receipts = [p for p in (release / "uploads").iterdir() if not p.name.startswith(".")]
    assert [p.suffix for p in receipts] == [".oversize"]
    assert uploads.flush_pending(tmp_path / "releases", tmp_path)["refused"] == 0  # same limit
    counters = Counters(release).snapshot()
    assert counters["uploads_refused"]["request_oversize"] == 1
    assert counters["upload_request_bytes"]["max"] == 9100
    assert counters["upload_request_bytes"]["buckets"]["refused"] == 1


def test_request_sizes_land_in_histogram_buckets(tmp_path: Path) -> None:
    counters = Counters(tmp_path)
    for size in (100, 5000, 7000):
        counters.request(size, refused=False)
    sizes = counters.snapshot()["upload_request_bytes"]
    assert sizes["max"] == 7000
    assert sizes["buckets"] == {"lt_4k": 1, "4k_6k": 1, "6k_8k": 1, "refused": 0}


def test_measurement_script_reports_and_escalates(tmp_path: Path, certificates: dict) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "measure", Path(__file__).parents[3] / "scripts" / "measure_fleet_request_sizes.py"
    )
    measure = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(measure)
    uploads_dir = tmp_path / "releases" / "rev1" / "uploads"
    uploads_dir.mkdir(parents=True)
    (uploads_dir / "a.json").write_text(json.dumps({"manifest": managed_manifest()}))
    cert = tmp_path / "robot.crt"
    cert.write_text(certificates["ec-ca"])
    assert measure.main([str(tmp_path / "releases"), str(cert)]) == 0
    big = {**managed_manifest(), "anomaly_labels": ["x" * 5000]}
    (uploads_dir / "b.confirmed").write_text(json.dumps({"manifest": big}))
    assert measure.main([str(tmp_path / "releases"), str(cert)]) == 2
    parked = {"receipt": {"manifest": managed_manifest()}, "refused": {"limit": 8000}}
    (uploads_dir / "c.oversize").write_text(json.dumps(parked))
    assert measure.main([str(tmp_path / "releases"), str(cert)]) == 2  # parsed, not KeyError


def _parked_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, bytes]:
    release = tmp_path / "releases" / "rev1"
    release.mkdir(parents=True)
    artifact = release / "clip.csv"
    artifact.write_bytes(b"clip")
    owner = {"tenant_id": "org", "robot_id": "robot", "installation_id": "install"}
    uploads.enqueue(release, artifact, {"run_id": "r"}, owner)
    receipt = next((release / "uploads").glob("*.json"))
    original = receipt.read_bytes()
    monkeypatch.setattr(
        uploads,
        "load_identity",
        lambda _: SimpleNamespace(tenant="org", robot_id="robot", installation_id="install"),
    )

    def refuse(self: uploads.UploadClient, *_args: object, **_kwargs: object) -> None:
        raise uploads.RequestTooLargeError("too big", 9100, uploads.MAX_REQUEST_BODY_BYTES)

    monkeypatch.setattr(uploads.UploadClient, "upload", refuse)
    assert uploads.flush_pending(tmp_path / "releases", tmp_path)["refused"] == 1
    return release, receipt, original


def test_a_parked_receipt_records_why_and_keeps_its_original_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release, receipt, original = _parked_release(tmp_path, monkeypatch)
    parked = json.loads(receipt.with_suffix(".oversize").read_text())
    assert parked["refused"] == {"code": "request_oversize", "bytes": 9100, "limit": 8000}
    assert uploads.canonical(parked["receipt"]).encode() == original
    assert not receipt.exists()


def test_parked_receipts_requeue_automatically_once_the_limit_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release, receipt, original = _parked_release(tmp_path, monkeypatch)
    assert uploads.requeue_oversize(tmp_path / "releases") == 0  # same limit: stays parked
    monkeypatch.setattr(uploads, "MAX_REQUEST_BODY_BYTES", 16_000)
    sent = Mock()
    monkeypatch.setattr(uploads.UploadClient, "upload", sent)
    result = uploads.flush_pending(tmp_path / "releases", tmp_path)
    assert result["requeued"] == 1 and result["uploaded"] == 1 and sent.call_count == 1
    assert receipt.with_suffix(".confirmed").read_bytes() == original


def test_the_operator_command_requeues_every_parked_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    release, receipt, original = _parked_release(tmp_path, monkeypatch)
    assert uploads.main(["retry-oversize", "--state", str(tmp_path)]) == 0
    assert "Re-queued 1" in capsys.readouterr().out
    assert receipt.read_bytes() == original and not receipt.with_suffix(".oversize").exists()


def test_refusals_are_logged_and_reported_without_waiting_for_a_capture(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from bagel_mcp.sink.publish.delivery import main

    agent = SimpleNamespace(uploads={"refused": 0, "requeued": 0})
    with caplog.at_level("WARNING", logger="fleet-agent"):
        main.record_upload_result(agent, {"refused": 2, "requeued": 0})
        main.record_upload_result(agent, {"refused": 0, "requeued": 1})
    assert agent.uploads == {"refused": 2, "requeued": 1}
    assert "refused locally this pass: 2" in caplog.text


def test_a_failed_park_rotates_past_and_never_stalls_later_uploads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "releases" / "rev1"
    release.mkdir(parents=True)
    owner = {"tenant_id": "org", "robot_id": "robot", "installation_id": "install"}
    for name in ("big.csv", "small.csv"):
        (release / name).write_bytes(name.encode())
        uploads.enqueue(release, release / name, {"run_id": name}, owner)
    monkeypatch.setattr(
        uploads,
        "load_identity",
        lambda _: SimpleNamespace(tenant="org", robot_id="robot", installation_id="install"),
    )
    sent = []

    def upload(self: uploads.UploadClient, path: Path, manifest: dict, **_: object) -> None:
        if path.name == "big.csv":
            raise uploads.RequestTooLargeError("too big", 9000, 8000)
        sent.append(path.name)

    real_write = uploads._atomic_write

    def failing_write(target: Path, data: bytes, **kwargs: object) -> None:
        if Path(target).suffix == ".oversize":
            raise OSError("disk full")
        real_write(target, data, **kwargs)

    monkeypatch.setattr(uploads.UploadClient, "upload", upload)
    monkeypatch.setattr(uploads, "_atomic_write", failing_write)
    result = uploads.flush_pending(tmp_path / "releases", tmp_path)
    assert sent == ["small.csv"] and result["uploaded"] == 1 and result["refused"] == 1
    suffixes = sorted(p.suffix for p in (release / "uploads").iterdir() if p.name[0] != ".")
    assert suffixes == [".confirmed", ".json"]  # the refused receipt is retained as pending


def test_requeue_waits_for_a_park_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    release, receipt, original = _parked_release(tmp_path, monkeypatch)
    lock = uploads._oversize_lock(release / "uploads")
    lock.acquire()  # the supervisor is mid-park
    done = []
    worker = threading.Thread(
        target=lambda: done.append(uploads.requeue_oversize(tmp_path / "releases", force=True))
    )
    worker.start()
    worker.join(timeout=0.5)
    assert worker.is_alive() and receipt.with_suffix(".oversize").exists()
    lock.release()
    worker.join(timeout=10)
    assert done == [1] and receipt.read_bytes() == original


def test_requeue_never_deletes_a_parked_file_that_changed_underneath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release, receipt, original = _parked_release(tmp_path, monkeypatch)
    parked = receipt.with_suffix(".oversize")
    real_write = uploads._atomic_write

    def write_then_repark(target: Path, data: bytes, **kwargs: object) -> None:
        real_write(target, data, **kwargs)
        parked.write_bytes(parked.read_bytes() + b" ")  # re-parked meanwhile

    monkeypatch.setattr(uploads, "_atomic_write", write_then_repark)
    uploads.requeue_oversize(tmp_path / "releases", force=True)
    assert parked.exists()


def test_legacy_unwrapped_oversize_receipts_requeue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "releases" / "rev1"
    release.mkdir(parents=True)
    (release / "clip.csv").write_bytes(b"clip")
    owner = {"tenant_id": "org", "robot_id": "robot", "installation_id": "install"}
    uploads.enqueue(release, release / "clip.csv", {"run_id": "r"}, owner)
    receipt = next((release / "uploads").glob("*.json"))
    original = receipt.read_bytes()
    receipt.rename(receipt.with_suffix(".oversize"))  # the early dev-head format
    assert uploads.requeue_oversize(tmp_path / "releases") == 1
    assert receipt.read_bytes() == original
