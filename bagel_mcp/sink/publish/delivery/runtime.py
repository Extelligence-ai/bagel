"""Bounded subprocess handoff. A prepared worker has not subscribed yet."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

log = logging.getLogger("fleet-agent")
# A recorder command's reply deadline. The worker replies busy within its own
# shorter wait when a capture runs, so only a wedged worker reaches this.
COMMAND_TIMEOUT_SECONDS = 10


class RuntimeFailureError(RuntimeError):
    """A native worker could not prepare or activate the requested capture."""

    pass


class CaptureWithoutLevelsError(RuntimeFailureError):
    """The capture was prepared without recorder levels (worker reply code no_levels)."""


class CaptureBusyError(RuntimeFailureError):
    """A capture held the worker's run lock, so the command was not applied (code busy)."""


# Worker reply codes for a refused recorder command, with the error each raises.
REFUSALS = {
    "no_levels": (
        CaptureWithoutLevelsError,
        "Bagel recorder command refused: this capture has no recorder levels",
    ),
    "busy": (
        CaptureBusyError,
        "Bagel recorder command not applied: a capture was running; it is retried",
    ),
}


class Worker:
    """One isolated native capture runtime with an acknowledgment channel."""

    def __init__(
        self, job: dict, root: Path | str, sources: Path | str, predecessor: Path | None = None
    ) -> None:
        """Initialize local state and the collaborators owned by this instance."""
        self.job = job
        self._cache_cleaned = False
        self._discarded = False
        self.quota: int | None = None
        # Every incarnation gets its own root, including same-target recovery.
        release = hashlib.sha256(
            json.dumps(
                [job["target_id"], job.get("credential_generation"), uuid.uuid4().hex]
            ).encode()
        ).hexdigest()
        self.root = Path(root) / release
        self.root.mkdir(parents=True, exist_ok=True)
        self._lease = (self.root / "worker.lock").open("a")
        fcntl.flock(self._lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        manifest = self.root / "job.json"
        manifest.write_text(json.dumps(job))
        self.events = queue.Queue(maxsize=100)
        self.last_execution = {}
        # Appended by the stdout reader thread, drained by the supervisor: both
        # under one lock, so no truncation event is lost between them.
        self.truncations: list[dict] = []
        self._truncations_lock = threading.Lock()
        self.recorder_failed = False
        # Set when the worker dropped its recorder levels (a fixed reason code).
        self.recorder_disabled: str | None = None
        # Share the supervisor session so forced server shutdown also kills workers.
        try:
            self.process = subprocess.Popen(  # noqa: S603 -- fixed worker module and local paths
                [
                    sys.executable,
                    "-m",
                    "bagel_mcp.sink.publish.delivery.worker",
                    str(manifest),
                    str(sources),
                    str(self.root),
                    str(predecessor) if predecessor is not None else "",
                ],
                pass_fds=(self._lease.fileno(),),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except Exception:
            self._lease.close()
            (self.root / "job.json").unlink(missing_ok=True)
            (self.root / "worker.lock").unlink(missing_ok=True)
            self.root.rmdir()
            raise
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        for line in self.process.stdout:
            try:
                event = json.loads(line)
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "execution":
                    self.last_execution = event
                elif event.get("type") == "truncated":
                    self.record_truncation(event)
                elif event.get("type") == "recorder_disabled":
                    self.recorder_disabled = str(event.get("reason", "unknown"))[:80]
                    log.warning(
                        "Recorder levels disabled for this capture (%s); capturing at normal",
                        self.recorder_disabled,
                    )
                else:
                    self.events.put_nowait(event)
            except (ValueError, queue.Full):
                continue

    def wait(self, kind: str, timeout: float = 30, command_id: str | None = None) -> None:
        """Wait for a matching worker acknowledgment within the deadline.

        With a command id, only the reply to that command counts: a late reply
        to an earlier, timed-out command is discarded.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeFailureError("Bagel worker exited before activation.")
            try:
                event = self.events.get(timeout=0.1)
            except queue.Empty:
                continue
            if "id" in event and event["id"] != command_id:
                continue  # the reply to another (timed-out) command
            if event.get("type") == "failed" and event.get("code") in REFUSALS:
                error, message = REFUSALS[event["code"]]
                raise error(message)
            if event.get("type") == "failed":
                raise RuntimeFailureError(
                    "Bagel preparation or activation failed: " + event.get("error", "unknown")
                )
            if event.get("type") == kind and event.get("digest") == self.job["digest"]:
                if kind == "ready":
                    quota = event.get("quota_bytes")
                    if type(quota) is not int or quota < 1:
                        raise RuntimeFailureError("Prepared worker did not report a valid quota.")
                    self.quota = quota
                return
        raise RuntimeFailureError(
            "Bagel did not acknowledge " + kind + " within the activation deadline."
        )

    def activate(self, recorder: tuple[str, ...] = ()) -> None:
        """Install recorder settings, then start subscriptions.

        A refused setting leaves the capture at the normal level with no cap
        and is flagged for reconciliation; it never blocks the capture.
        """
        cap_failed = False
        for line in recorder:
            if line == "level detailed" and cap_failed:
                # Never detailed without the cap that was asked for.
                logging.warning("Recorder kept at normal: its cap was not installed")
                self.recorder_failed = True
                continue
            try:
                self.command(line)
            except RuntimeFailureError as exc:
                logging.warning("Recorder setting not installed: %s", exc)
                self.recorder_failed = True
                cap_failed = cap_failed or line.startswith("max_bytes ")
        self.process.stdin.write("activate\n")
        self.process.stdin.flush()
        self.wait("active")

    def record_truncation(self, event: dict) -> None:
        """Queue a truncation event from the worker (reader thread)."""
        with self._truncations_lock:
            self.truncations.append(event)

    def drain_truncations(self) -> list[dict]:
        """Take every queued truncation event atomically."""
        with self._truncations_lock:
            events, self.truncations = self.truncations, []
        return events

    def command(self, line: str) -> None:
        """Send one recorder command to the worker and await the reply to it."""
        self.commands_sent = getattr(self, "commands_sent", 0) + 1
        command_id = str(self.commands_sent)
        self.process.stdin.write(f"#{command_id} {line}\n")
        self.process.stdin.flush()
        # A running capture makes the worker reply busy (not applied) at once.
        self.wait("recorder", timeout=COMMAND_TIMEOUT_SECONDS, command_id=command_id)

    def stop(self) -> None:
        """Stop the owned worker and wait for termination."""
        if self.process.poll() is None:
            try:
                self.process.terminate()
            except ProcessLookupError:
                return
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        reader = getattr(self, "_reader", None)
        if reader is not None and self.process.poll() is not None:
            # The reader may still hold the last lines (a final truncation).
            reader.join(timeout=5)
        if not self._cache_cleaned and self.process.poll() is not None:
            self._cache_cleaned = True
            cache = self.root / "cache"
            try:
                manifest = json.loads((self.root / "job.json").read_text())
                if manifest == self.job and not cache.is_symlink():
                    shutil.rmtree(cache)  # Only this terminated worker's transient source cache.
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                logging.warning("Stopped capture cache retained after cleanup failure.")
            finally:
                if getattr(self, "_lease", None):
                    self._lease.close()

    def discard_prepared(self) -> None:
        """Remove a failed, stopped preparation only when it contains no capture data."""
        if self._discarded:
            return
        self.stop()
        if self.process.poll() is None:
            return
        try:
            if json.loads((self.root / "job.json").read_text()) != self.job:
                return
            entries = list(self.root.rglob("*"))
            if any(path.is_symlink() for path in entries):
                return
            if any(
                path.is_file() and path not in {self.root / "job.json", self.root / "worker.lock"}
                for path in entries
            ):
                return
            for directory in sorted(
                (p for p in entries if p.is_dir()), key=lambda p: len(p.parts), reverse=True
            ):
                directory.rmdir()  # Empty preparation directories only; never capture files.
            (self.root / "job.json").unlink()
            (self.root / "worker.lock").unlink(missing_ok=True)
            self.root.rmdir()
            self._discarded = True
        except (OSError, ValueError):
            logging.warning("Failed preparation retained for local reconciliation.")


class BagelRuntime:
    """Prepare and replace workers while preserving the prior release on failure."""

    def __init__(self, root: Path | str, sources: Path | str) -> None:
        """Initialize local state and the collaborators owned by this instance."""
        self.root, self.sources = root, sources
        self.worker = None
        # Desired recorder settings outlive workers: every activation gets them.
        self.recorder = {"level": None, "max_bytes": None}
        self.recorder_stale = False
        # Truncation events of stopped or replaced workers, kept until drained,
        # so a gap is never lost when the capture changes between polls.
        self.retired_truncations: list[dict] = []
        self.reclaim_caches()

    @property
    def digest(self) -> str | None:
        """Return the active digest only while its worker is running."""
        return (
            self.worker.job["digest"]
            if self.worker and self.worker.process.poll() is None
            else None
        )

    @property
    def execution(self) -> dict:
        """Return the latest execution evidence from the current worker."""
        return self.worker.last_execution if self.worker else {}

    def inventory(self) -> dict:
        """Report local capture capabilities without connection details or credentials."""
        from bagel_mcp.sink.publish.delivery import contract

        try:
            config = json.loads(Path(self.sources).read_text())
            sources = {
                name: sorted(set(source.get("topics", [])))
                for name, source in config.get("sources", {}).items()
                if source.get("sink") in ("mqtt", "ros2.bridge")
            }
        except (OSError, ValueError, TypeError, AttributeError):
            # An unreadable configuration permits no new capture, but must not
            # prevent stopping the already running managed capture.
            sources = {}
        inventory = {
            "protocol": 2,
            "runtime": contract.RUNTIME,
            "sources": sources,
            "current_digest": self.digest,
        }
        try:  # an edge-query config problem must never break the capture tick
            from bagel_mcp.sink.publish.delivery import edge_query

            advertised = edge_query.capability(self.sources)
            if advertised:
                inventory["capabilities"] = {edge_query.SCHEMA: advertised}
        except Exception:
            log.warning("Edge query capability unavailable; inventory sent without it")
        return inventory

    def _recorder_configured(self) -> None:
        from bagel_mcp.sink.publish.delivery import recorder_levels as recorder

        try:
            configured = recorder.levels(json.loads(Path(self.sources).read_text()))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise RuntimeFailureError("Recorder configuration could not be read.") from exc
        if configured is None:
            raise recorder.RecorderUnsupportedError

    def set_level(self, value: object) -> None:
        """Apply recorder.level (None restores normal) without restarting the capture."""
        from bagel_mcp.sink.publish.delivery import recorder_levels as recorder

        if value is None:
            self._reset("level", "level normal")
            return
        if value == "normal":
            # Returning a capture to normal never needs the operator's levels:
            # it was built with them. Only a robot with nothing to undo and no
            # levels configured reports the key unsupported, and even then the
            # cached level is cleared first, so a later capture starts normal.
            if not self._reset_needed("level"):
                self.recorder["level"] = None
                self._recorder_configured()
                return
            self._reset("level", "level normal")
            return
        self._recorder_configured()
        self._check_capture_levels()
        name = recorder.level_name(value)
        if self.digest:
            self.worker.command("level " + name)
        self.recorder["level"] = name  # cached only once the capture has it

    def set_max_bytes(self, value: object) -> None:
        """Apply recorder.max_bytes (None removes the cap) to the running capture."""
        from bagel_mcp.sink.publish.delivery import recorder_levels as recorder

        if value is None:
            self._reset("max_bytes", "max_bytes 0")
            return
        self._recorder_configured()
        self._check_capture_levels()
        limit = recorder.cap(value)
        if self.digest:
            self.worker.command(f"max_bytes {limit or 0}")
        self.recorder["max_bytes"] = limit  # cached only once the capture has it

    def _reset(self, key: str, line: str) -> None:
        """Undo a recorder setting, even if the operator has since removed levels.

        The running capture was built with its levels, so it can always go back
        to normal. A reset is sent whenever that capture may hold a setting: the
        cache says so, or a command was sent to it (one that timed out may still
        have taken effect).
        """
        if self._reset_needed(key) and not getattr(self.worker, "recorder_disabled", None):
            try:
                self.worker.command(line)
            except CaptureWithoutLevelsError:
                pass  # a capture without levels is already at normal: the reset is done
        self.recorder[key] = None

    def _check_capture_levels(self) -> None:
        """Explain why a running capture cannot take a recorder setting."""
        reason = getattr(self.worker, "recorder_disabled", None) if self.digest else None
        if reason:
            raise RuntimeFailureError(f"Recorder levels disabled for this capture: {reason}")

    def _reset_needed(self, key: str) -> bool:
        """Return True if the running capture may hold a setting for this key."""
        return bool(
            self.digest
            and (
                self.recorder[key] not in (None, "normal")
                or getattr(self.worker, "commands_sent", 0)
            )
        )

    def _initial_recorder(self) -> tuple[str, ...]:
        """Commands that give a new worker the desired settings before it subscribes."""
        lines = []
        if self.recorder["max_bytes"]:  # the cap first, so detailed never runs uncapped
            lines.append(f"max_bytes {self.recorder['max_bytes']}")
        if self.recorder["level"] not in (None, "normal"):
            lines.append("level " + self.recorder["level"])
        return tuple(lines)

    def _activate_worker(self, worker: Worker) -> None:
        initial = self._initial_recorder()
        if initial:
            worker.activate(initial)
        else:
            worker.activate()
        self.worker = worker
        if getattr(worker, "recorder_failed", False):
            # The capture runs at normal; the desired-state client re-applies.
            self.recorder = {"level": None, "max_bytes": None}
            self.recorder_stale = True

    def take_recorder_stale(self) -> bool:
        """Return True once after a new capture refused its recorder settings."""
        stale, self.recorder_stale = self.recorder_stale, False
        return stale

    def take_truncations(self) -> list[dict]:
        """Drain truncation events (retired workers' first) for gap reports."""
        events, self.retired_truncations = self.retired_truncations, []
        if self.worker:
            events += self.worker.drain_truncations()
        return events

    def _retire_worker(self) -> None:
        """Keep the current worker's undrained truncation events before dropping it."""
        if self.worker is not None:
            drain = getattr(self.worker, "drain_truncations", None)
            self.retired_truncations += drain() if drain else []
        self.worker = None

    def reclaim_caches(self) -> None:
        """Reclaim only journaled caches whose owner and child released their lease."""
        for manifest in Path(self.root).glob("*/job.json"):
            root = manifest.parent
            cache, lease = root / "cache", root / "worker.lock"
            if root.is_symlink() or cache.is_symlink() or not lease.is_file() or lease.is_symlink():
                continue  # Legacy roots without a lease require operator reconciliation.
            try:
                job = json.loads(manifest.read_text())
                if not job.get("target_id") or not job.get("digest"):
                    continue
                with lease.open("r+") as handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    shutil.rmtree(cache)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                logging.warning("Orphan capture cache retained after cleanup failure.")

    def prepare(self, job: dict) -> Worker:
        """Build an isolated worker without activating subscriptions."""
        self.reclaim_caches()
        predecessor = self.worker.root / "cache" if self.worker else None
        worker = Worker(job, self.root, self.sources, predecessor)
        try:
            worker.wait("ready")
            return worker
        except Exception:
            worker.discard_prepared()
            raise

    def check_storage(self, quota: int | None) -> None:
        """Recheck actual occupied bytes after retiring the predecessor cache."""
        from bagel_mcp.sink.publish.delivery.worker import artifact_bytes

        try:
            if type(quota) is not int or quota < 1:
                raise RuntimeFailureError("Prepared worker did not report a valid quota.")
            if artifact_bytes(Path(self.root)) >= quota:
                raise RuntimeFailureError("Capture storage quota reached after predecessor stop.")
        except (OSError, ValueError, TypeError) as exc:
            raise RuntimeFailureError(
                "Capture storage could not be checked before activation."
            ) from exc

    def activate(self, prepared: Worker) -> None:
        """Activate the prepared worker and preserve a recoverable previous release."""
        old_job = self.worker.job if self.worker else None
        self.stop()
        try:
            self.check_storage(prepared.quota)
            self._activate_worker(prepared)
        except Exception:
            prepared.discard_prepared()
            if old_job:
                previous = None
                try:
                    previous = self.prepare(old_job)
                    self.check_storage(previous.quota)
                    self._activate_worker(previous)
                except Exception:
                    if previous:
                        previous.discard_prepared()
                    self._retire_worker()
            raise

    def restore(self, job: dict) -> None:
        """Restore only the last durable active release."""
        self.activate(self.prepare(job))

    def stop(self) -> None:
        """Stop the owned worker and wait for termination."""
        if self.worker:
            self.worker.stop()  # its reader has seen every event once the process ends
            self._retire_worker()
