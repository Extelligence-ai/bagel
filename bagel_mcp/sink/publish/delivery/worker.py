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
from collections.abc import Callable, Iterator
from pathlib import Path

from bagel_mcp.sink.publish.delivery import contract, recorder_levels

_emit_lock = threading.Lock()


def emit(value: object) -> None:
    """Write one JSON supervisor event to stdout as a single line.

    Capture events and command replies come from different threads, so each
    line is written in one call under a lock and never interleaves.
    """
    line = json.dumps(value) + "\n"
    with _emit_lock:
        sys.stdout.write(line)
        sys.stdout.flush()


def _file_sizes(root: Path, exclude: Path | None = None) -> Iterator[tuple[Path, int]]:
    """Walk a tree once, yielding each regular file and its size (never stat excluded)."""
    for path in root.resolve().glob("**/*"):
        if exclude is not None and path.is_relative_to(exclude):
            continue
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            yield path, info.st_size


def artifact_bytes(releases: Path, exclude: Path | None = None) -> int:
    """Count managed files once, omitting an explicitly excluded predecessor cache."""
    return sum(size for _, size in _file_sizes(releases, exclude))


def usage(releases: Path, part: Path) -> tuple[int, int]:
    """Count managed bytes in one walk: the whole tree, and the share under part.

    part is matched against the paths of the resolved walk, so it must be a
    real directory inside releases. In the worker it is the release's own
    artifacts directory: main() resolves the release root, and the pipeline
    creates artifacts under it. A symlink there would only read the share as
    0, which overcounts the capture's bytes (the cap stops sooner), never
    undercounts them.
    """
    part = part.resolve()
    total = within = 0
    for path, size in _file_sizes(releases):
        total += size
        if path.is_relative_to(part):
            within += size
    return total, within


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
    used: int | None = None,
) -> dict:
    """Run one capture and return its execution event.

    used is the managed bytes already counted for this capture (see accounted);
    without it the release tree is walked here.

    The provenance record is written only after every output is stamped and
    enqueued, outside the ``try`` that reports failure, so a record problem can
    never turn a completed capture into a failed one or change its event id.
    """
    from bagel_mcp.artifacts import is_run_records_path

    before = len(pipeline._produced)
    event_id = None
    artifacts: list[dict] = []
    try:
        if used is None:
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


# Reply code: this capture was prepared without recorder levels.
NO_LEVELS = "no_levels"
# Reply code: a capture held the run lock, so the command was not applied.
BUSY = "busy"
# How long a command waits for a running capture before replying busy. Well
# under the supervisor's reply deadline, so its main loop never stalls on it.
BUSY_WAIT_SECONDS = 2.0


def plan_levels(spec: dict, config: dict, source: dict) -> tuple[dict | None, str | None]:
    """Return the usable recorder levels for this capture, or None and a reason code.

    Checked before any source connects: the levels must be valid and approved
    for this source, every level must stay within the capture topic limit, and
    the storage limits must hold for every level's topics. Any failure drops
    the levels (normal only) instead of failing the capture.
    """
    try:
        configured = recorder_levels.levels(config, source)
    except (ValueError, TypeError, AttributeError):
        # Any malformed section degrades the same way, whatever it raises.
        return None, "recorder_levels_invalid_for_source"
    if configured is None:
        return None, None
    per_level = level_topics(spec, configured)
    try:
        for topics in per_level.values():
            contract.validate({**spec, "topics": topics})
    except ValueError:
        return None, "recorder_levels_exceed_topic_limit"
    union = {t for topics in per_level.values() for t in topics}
    try:
        storage_limits(config, len(union))
    except ValueError:
        return None, "recorder_levels_exceed_storage_limits"
    return configured, None


def available_levels(
    spec: dict, configured: dict | None, disabled: str | None, available: list[str]
) -> tuple[dict | None, str | None]:
    """Drop the levels when a topic only they record is not available now."""
    if configured is None:
        return None, disabled
    extra = {t for level in configured.values() for t in level["topics"]}
    if extra - set(available):
        return None, "recorder_level_topics_unavailable"
    return configured, disabled


def level_topics(spec: dict, configured: dict | None) -> dict[str, list[str]]:
    """Topics each level records: the approved capture's, plus the operator's extras."""
    if configured is None:
        return {recorder_levels.DEFAULT_LEVEL: list(spec["topics"])}
    return {
        name: spec["topics"] + [t for t in level["topics"] if t not in spec["topics"]]
        for name, level in configured.items()
    }


def command(line: str, state: recorder_levels.Recorder | None, digest: str) -> dict:
    """Apply one supervisor recorder command; the reply is the next stdout event.

    Only `level <normal|detailed>` and `max_bytes <n>` exist. A level selects a
    pipeline built at preparation, so switching never restarts the capture.
    """
    command_id = None
    text = line.strip()
    if text.startswith("#"):  # the supervisor's id, echoed so replies match commands
        command_id, _, text = text[1:].partition(" ")
    try:
        verb, _, value = text.partition(" ")
        if state is None:
            if text in ("level normal", "max_bytes 0"):
                # Nothing to undo on a capture without levels: the reset is done.
                return _with_id(
                    {"type": "recorder", "digest": digest, "level": "normal", "max_bytes": None},
                    command_id,
                )
            raise recorder_levels.RecorderUnsupportedError
        if verb == "level":
            state.set_level(value)
        elif verb == "max_bytes":
            state.set_max_bytes(int(value))
        else:
            raise ValueError("Unknown recorder command.")
    except recorder_levels.RecorderUnsupportedError as exc:
        # A distinct code, so the supervisor never matches on message text.
        reply = {"type": "failed", "error": type(exc).__name__, "code": NO_LEVELS}
    except ValueError as exc:
        reply = {"type": "failed", "error": type(exc).__name__}
    else:
        reply = {
            "type": "recorder",
            "digest": digest,
            "level": state.level,
            "max_bytes": state.max_bytes,
        }
    return _with_id(reply, command_id)


def locked_command(
    line: str,
    state: recorder_levels.Recorder | None,
    digest: str,
    run_lock: threading.Lock,
    wait: float = BUSY_WAIT_SECONDS,
) -> dict:
    """Apply a command between captures, or reply busy if a capture runs on.

    Never between a capture's level choice and its accounting. A busy reply
    means the command was not applied, so the supervisor can safely retry it.
    """
    if not run_lock.acquire(timeout=wait):
        text = line.strip()
        command_id = text[1:].partition(" ")[0] if text.startswith("#") else None
        return _with_id({"type": "failed", "error": "CaptureBusy", "code": BUSY}, command_id)
    try:
        return command(line, state, digest)
    finally:
        run_lock.release()


def _with_id(reply: dict, command_id: str | None) -> dict:
    if command_id is not None:
        reply["id"] = command_id
    return reply


def admit(state: recorder_levels.Recorder | None, digest: str) -> tuple[str, dict | None]:
    """Choose the level for this capture; (level, None) runs it.

    A skipped capture returns its reason as an event: rate limits are silent,
    and the first capture stopped by recorder.max_bytes since a capture last ran
    emits one truncation event for the truncated_at_max_bytes gap.
    """
    if state is None:
        return recorder_levels.DEFAULT_LEVEL, None
    skip = state.admit()
    if skip == "max_bytes" and state.first_truncation():
        return state.level, {
            "type": "truncated",
            "digest": digest,
            "level": state.level,
            "window_bytes": state.window_bytes,
            "max_bytes": state.max_bytes,
        }
    return state.level, ({"type": "skipped", "reason": skip} if skip else None)


def accounted(
    levels: recorder_levels.Recorder | None,
    level: str,
    directory: Path,
    run: Callable[[int | None], dict],
) -> dict:
    """Run one capture and count the bytes it left on disk against the level.

    The bytes are measured on disk, not taken from the event, so a capture that
    writes its output and then fails afterwards still counts toward
    recorder.max_bytes. One walk of the release tree gives both the quota total
    passed to run and the artifacts baseline; only the artifacts are walked after.
    """
    if levels is None:
        return run(None)
    artifacts = directory / "artifacts"
    used, before = usage(directory.parent, artifacts)
    event = run(used)
    levels.record(max(0, artifact_bytes(artifacts) - before))
    event["level"] = level
    return event


def sink_budget(buffer_bytes: int, topic_count: int) -> int:
    """Return the sink's buffer budget: room for every level's subscriptions (at least 8)."""
    return buffer_bytes * max(8, topic_count)


def await_activation(levels: recorder_levels.Recorder | None, digest: str) -> bool:
    """Apply recorder commands until `activate`; False when the supervisor went away.

    The supervisor installs the desired recorder settings here, before any
    subscription, so the very first capture already runs at that level.
    """
    for line in sys.stdin:
        if line.strip() == "activate":
            return True
        emit(command(line, levels, digest))
    return False


def main() -> None:  # noqa: C901, PLR0912, PLR0915 -- one worker preparation/activation lifecycle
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
    # Recorder levels come only from this operator-owned file, never the cloud.
    # A recorder section that does not fit this capture disables the levels;
    # it never stops the normal capture from preparing.
    configured, disabled = plan_levels(spec, config, source)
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
    per_level = level_topics(spec, configured)
    every_topic = list(dict.fromkeys(t for topics in per_level.values() for t in topics))
    settings.JSONL_BUFFER_SIZE_PER_TOPIC_BYTES, quota = storage_limits(config, len(every_topic))
    settings.SINK_TOTAL_BUFFER_BYTES = sink_budget(
        settings.JSONL_BUFFER_SIZE_PER_TOPIC_BYTES, len(every_topic)
    )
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
        code=code_identity.safe_current(build_provenance),
        used_bytes=lambda: artifact_bytes(directory.parent),
    )
    sink = module.provide(
        "bagel_mcp.sink." + source["sink"],
        {"host": source["host"], "port": source["port"], **source.get("args", {})},
    )
    try:
        if set(spec["topics"]) - set(sink.available_topics):
            raise ValueError("Required topics are unavailable.")
        configured, disabled = available_levels(spec, configured, disabled, sink.available_topics)
        per_level = level_topics(spec, configured)
        every_topic = list(dict.fromkeys(t for topics in per_level.values() for t in topics))
        if disabled:
            emit({"type": "recorder_disabled", "digest": job["digest"], "reason": disabled})
        levels = recorder_levels.Recorder(configured) if configured else None
        # One pipeline per level, all built now; the cadence pipeline's run_at
        # dispatches to the current level's. contract.native bounds each.
        pipelines = {
            name: Pipeline.build(
                contract.native({**spec, "topics": topics}, str(sink.directory), job["asset_id"])
            )
            for name, topics in per_level.items()
        }
        originals = {name: p.run_at for name, p in pipelines.items()}
        pipeline = pipelines[recorder_levels.DEFAULT_LEVEL]
        run_lock = threading.Lock()

        def capture(asof: float) -> None:
            """Run a capture at the current level and report its evidence."""
            with run_lock:
                level, skipped = admit(levels, job["digest"])
                if skipped is not None:
                    if skipped["type"] == "truncated":
                        emit(skipped)
                    return
                event = accounted(
                    levels,
                    level,
                    directory,
                    lambda used: capture_once(
                        asof,
                        pipeline=pipelines[level],
                        original=originals[level],
                        directory=directory,
                        job=job,
                        spec=spec,
                        source=source,
                        quota=quota,
                        recorder=recorder,
                        used=used,
                    ),
                )
                emit(event)

        pipeline.run_at = capture
        emit({"type": "ready", "digest": job["digest"], "quota_bytes": quota})
        if not await_activation(levels, job["digest"]):
            return
        # Subscribe the cadence topic last so all capture buffers exist first.
        # Every level's topics are subscribed once, so a level switch only
        # changes which pipeline the cadence runs.
        sink.ensure_capacity(
            every_topic, buffer_size_bytes=settings.JSONL_BUFFER_SIZE_PER_TOPIC_BYTES
        )
        order = [t for t in every_topic if t != spec["trigger"]["topic"]] + [
            spec["trigger"]["topic"]
        ]
        for topic in order:
            sink.subscribe(
                topic,
                pipeline=pipeline if topic == spec["trigger"]["topic"] else None,
                buffer_size_bytes=settings.JSONL_BUFFER_SIZE_PER_TOPIC_BYTES,
            )
        if set(sink.subscribed_topics) != set(every_topic):
            raise RuntimeError("Subscription activation was incomplete.")
        emit({"type": "active", "digest": job["digest"]})
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())

        def commands() -> None:
            for line in sys.stdin:
                emit(locked_command(line, levels, job["digest"], run_lock))

        threading.Thread(target=commands, daemon=True).start()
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
