"""One isolated Bagel runtime. Prepare first; subscribe only after activation.

stdout is a structured supervisor channel. Source credentials are read locally
and never emitted. Native diagnostics go to stderr in this first integration.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import sys
import threading
import uuid
from collections.abc import Callable
from pathlib import Path

from bagel_mcp.sink.publish.delivery import contract


def emit(value: object) -> None:
    """Write one JSON supervisor event to stdout."""
    print(json.dumps(value), flush=True)  # noqa: T201 -- structured supervisor protocol


def artifact_bytes(releases: Path, exclude: Path | None = None) -> int:
    """Count managed files once, omitting an explicitly excluded predecessor cache."""
    total = 0
    for path in releases.resolve().glob("**/*"):
        if exclude is not None and path.is_relative_to(exclude):
            continue
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
    return total


def preparation_bytes(releases: Path, predecessor: Path | None = None) -> int:
    """Exclude predecessor paths in the same scan; never subtract a racing scan."""
    if predecessor is not None:
        predecessor = predecessor.resolve()
        if predecessor.parent.parent != releases.resolve() or predecessor.name != "cache":
            raise ValueError("Predecessor cache is outside managed releases.")
    return artifact_bytes(releases, exclude=predecessor)


def storage_limits(config: dict, topic_count: int) -> tuple[int, int]:
    """Validate the same live buffer allocation used by capture accounting.

    Each topic rotates between current and overflow JSONL files. This reserves
    their configured capacity, not an upper bound on serialized output size.
    """
    buffer = int(config.get("buffer_bytes_per_topic", 16 * 1024 * 1024))
    quota = int(config.get("artifact_quota_bytes", 512 * 1024 * 1024))
    if not 1 <= buffer <= 128 * 1024 * 1024 or quota <= 2 * buffer * topic_count:
        raise ValueError("Capture quota must exceed both live buffer segments for all topics.")
    return buffer, quota


class CaptureQuotaError(RuntimeError):
    """The release has no room for another capture (stable code: quota_reached)."""


def capture_once(  # noqa: PLR0913 -- the worker's per-release capture context
    asof: float,
    *,
    pipeline: object,
    original: Callable[..., None],
    directory: Path,
    job: dict,
    spec: dict,
    source: dict,
    quota: int,
    recorder: object | None = None,
) -> dict:
    """Run one capture and return its execution event.

    The provenance record is written only after every output is stamped and
    enqueued, outside the ``try`` that reports failure, so a record problem can
    never turn a completed capture into a failed one or change its event id.
    """
    from bagel_mcp.artifacts import is_run_records_path

    before = len(pipeline._produced)
    event_id = None
    artifacts: list[dict] = []
    try:
        used = artifact_bytes(directory.parent)
        if used >= quota:
            raise CaptureQuotaError("Local capture storage quota reached.")
        job_owner = {key: job.get(key) for key in ("tenant_id", "robot_id", "installation_id")}
        original(asof, capture_owner=job_owner)
        event_id = uuid.uuid4().hex
        from bagel_mcp.sink.publish.provenance import build_provenance
        from bagel_mcp.sink.publish.uploads import enqueue

        provenance = {
            "run_id": job["target_id"],
            "origin": source.get("origin", "real"),
            "pipeline_id": spec["name"],
            "pipeline_revision": job["digest"],
            "bagel_event_id": event_id,
            "t_start": max(0, asof - spec["lookback_seconds"]),
            "t_end": asof,
            "trigger": spec["trigger"],
            "trigger_t": asof,
            "lookback_s": spec["lookback_seconds"],
            "lookahead_s": 0,
            **(build_provenance() or {}),
        }
        for produced in pipeline._produced[before:]:
            path = Path(produced).resolve()
            if not path.is_relative_to(directory):
                raise RuntimeError("Runtime output escaped its managed directory.")
            if is_run_records_path(path, directory):
                # Defence in depth: run records are never capture artifacts.
                print("Skipping a provenance run record.", file=sys.stderr)  # noqa: T201
                continue
            sha = hashlib.sha256()
            with path.open("rb") as f:
                for block in iter(lambda: f.read(1024 * 1024), b""):
                    sha.update(block)
            sha = sha.hexdigest()
            enqueue(
                directory,
                path,
                provenance,
                {
                    "tenant_id": job["tenant_id"],
                    "robot_id": job["robot_id"],
                    "installation_id": job["installation_id"],
                },
                already_stamped=True,
            )
            artifacts.append(
                {
                    "path": str(path.relative_to(directory)),
                    "sha256": sha,
                    "bytes": path.stat().st_size,
                }
            )
        event = {
            "type": "execution",
            "event_id": event_id,
            "release_id": directory.name,
            "digest": job["digest"],
            "asof": asof,
            "status": "completed",
            "artifacts": artifacts[:8],
        }
    except Exception as exc:
        event = {
            "type": "execution",
            # Once allocated, the event id is the one uploads already carry.
            "event_id": event_id or uuid.uuid4().hex,
            "release_id": directory.name,
            "digest": job["digest"],
            "asof": asof,
            "status": "failed",
            "error": "quota_reached" if isinstance(exc, CaptureQuotaError) else type(exc).__name__,
        }
    finally:
        pipeline._produced.clear()
    if recorder is not None:
        if event["status"] == "completed":
            from bagel_mcp.provenance.managed import Capture

            event.update(
                recorder.record(
                    Capture(
                        target_id=job["target_id"],
                        event_id=event_id,
                        pipeline_revision=job["digest"],
                        task="write_topics_to_file",
                        asof=asof,
                        artifacts=artifacts,
                    )
                )
            )
        event.update(recorder.snapshot())
    return event


def main() -> None:  # noqa: C901, PLR0915 -- one worker preparation/activation lifecycle
    """Run the opt-in fleet capture process."""
    parent = os.getppid()
    job = json.loads(Path(sys.argv[1]).read_text())
    config = json.loads(Path(sys.argv[2]).read_text())
    directory = Path(sys.argv[3]).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    spec = contract.validate(job["spec"])
    source = config["sources"].get(spec["source"])
    if not source or source.get("sink") not in ("mqtt", "ros2.bridge"):
        raise ValueError("Source alias is not configured for this runtime.")
    if not set(spec["topics"]).issubset(set(source.get("topics", []))):
        raise ValueError("Requested topics are outside the locally approved source.")
    if contract.digest(spec) != job["digest"] or job["runtime"] != contract.RUNTIME:
        raise ValueError("Artifact digest or runtime contract mismatch.")
    # Pin the runtime contract at installation time. An older Bagel image must
    # fail preparation rather than silently treat an unsupported task as active.
    from bagel_mcp.di import module
    from bagel_mcp.pipeline import capabilities
    from bagel_mcp.pipeline.base import Pipeline
    from bagel_mcp.settings import settings

    allowed = "bagel_mcp.pipeline.tasks.write_topics_to_file"
    info = next((c for c in capabilities.list_capabilities(False) if c["module"] == allowed), None)
    if not info or not {"topics", "output_format", "flatten"}.issubset(
        {p["name"] for p in info["parameters"]}
    ):
        raise ValueError("Installed Bagel runtime lacks the required capture task.")
    # Per-process settings prevent different revisions sharing source buffers.
    settings.CACHE_DIRECTORY = str(directory / "cache")
    settings.ARTIFACT_DIRECTORY = str(directory / "artifacts")
    settings.JSONL_BUFFER_SIZE_PER_TOPIC_BYTES, quota = storage_limits(config, len(spec["topics"]))
    settings.SINK_TOTAL_BUFFER_BYTES = settings.JSONL_BUFFER_SIZE_PER_TOPIC_BYTES * 8
    predecessor_arg = next(iter(sys.argv[4:]), "")
    predecessor = Path(predecessor_arg) if predecessor_arg else None
    if preparation_bytes(directory.parent, predecessor) >= quota:
        raise ValueError("Retained release storage already reaches the capture quota.")
    # Provenance: code identity is computed once here, never per capture.
    from bagel_mcp.provenance import code_identity
    from bagel_mcp.provenance.managed import ManagedRecorder, records_limit
    from bagel_mcp.sink.publish.provenance import build_provenance

    recorder = ManagedRecorder(
        directory,
        quota=quota,
        sublimit=records_limit(config, quota),
        code=code_identity.current(build=build_provenance()),
        used_bytes=lambda: artifact_bytes(directory.parent),
    )
    sink = module.provide(
        "bagel_mcp.sink." + source["sink"],
        {"host": source["host"], "port": source["port"], **source.get("args", {})},
    )
    try:
        missing = set(spec["topics"]) - set(sink.available_topics)
        if missing:
            raise ValueError("Required topics are unavailable.")
        pipeline = Pipeline.build(contract.native(spec, str(sink.directory), job["asset_id"]))
        original = pipeline.run_at
        run_lock = threading.Lock()

        def capture(asof: float) -> None:
            """Run a capture and report bounded local artifact evidence."""
            with run_lock:
                emit(
                    capture_once(
                        asof,
                        pipeline=pipeline,
                        original=original,
                        directory=directory,
                        job=job,
                        spec=spec,
                        source=source,
                        quota=quota,
                        recorder=recorder,
                    )
                )

        pipeline.run_at = capture
        emit({"type": "ready", "digest": job["digest"], "quota_bytes": quota})
        if sys.stdin.readline().strip() != "activate":
            return
        # Subscribe the cadence topic last so all capture buffers exist first.
        sink.ensure_capacity(
            spec["topics"], buffer_size_bytes=settings.JSONL_BUFFER_SIZE_PER_TOPIC_BYTES
        )
        order = [t for t in spec["topics"] if t != spec["trigger"]["topic"]] + [
            spec["trigger"]["topic"]
        ]
        for topic in order:
            sink.subscribe(
                topic,
                pipeline=pipeline if topic == spec["trigger"]["topic"] else None,
                buffer_size_bytes=settings.JSONL_BUFFER_SIZE_PER_TOPIC_BYTES,
            )
        if set(sink.subscribed_topics) != set(spec["topics"]):
            raise RuntimeError("Subscription activation was incomplete.")
        emit({"type": "active", "digest": job["digest"]})
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        while not stop.wait(1):
            if sys.stdin.closed or os.getppid() != parent:
                break
    finally:
        sink.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Details may contain source credentials. Only a stable class crosses
        # the supervisor/cloud boundary; local operator config explains sources.
        emit({"type": "failed", "error": type(exc).__name__})
        sys.exit(1)
