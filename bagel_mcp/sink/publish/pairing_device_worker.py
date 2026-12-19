"""Device-code pairing worker: runs the pure transitions against the fleet service.

Off by default: ``start_background`` does nothing unless
``FLEET_PAIRING_DEVICE_ENABLED`` is true, and nothing imports this module
otherwise. The worker:

- checks the identity directory (``pairing_device.check_identity_directory``)
  and holds the device-pairing lock for its whole lifetime, so there is a
  single device worker and the lock covers every request;
- takes the shared ``.pairing.lock`` only for one bounded step (a nonce fetch
  with its immediate start, a poll, or an install) and releases it for every
  wait, so browser setup and ``pair --url/--resume`` can run in between.
  Lock order: device lock, then ``.pairing.lock``, then the enrollment lock
  inside ``pairing.install``. Contention means a bounded wait: never a new
  request, a rekey or a deadline change;
- after taking ``.pairing.lock`` re-reads enrollment and the saved request,
  runs ``resume`` (the exact pending deadline), then dispatches and saves. If
  another method enrolled the robot it stops without touching that identity;
- refuses to resend a payload the server rejected with 413
  (``rejected_413``, also after a restart) and turns a start that cannot fit
  its budget into a stopped state; both show as denied until ``--new``;
- writes the public status file on every change and at least every
  ``STATUS_REFRESH_S`` (60 s), with ``backoff`` and ``installing`` display
  states, and logs a WARNING banner with the user code when a code appears,
  changes, and every ``BANNER_EVERY_S``;
- installs through ``pairing.install`` and reloads streaming with
  ``pairing.activate``.

It never logs a request or response body, the device_code, the nonce or the
private key: diagnostics are fixed strings.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import pathlib
import random
import threading
import time
from collections.abc import Callable, Iterator

from bagel_mcp.sink.publish import identity, pairing
from bagel_mcp.sink.publish import pairing_device as pd
from bagel_mcp.sink.publish import pairing_device_http as http

log = logging.getLogger(__name__)

STATUS_REFRESH_S = 60.0
BANNER_EVERY_S = 120.0
BROWSER_LOCK = ".pairing.lock"  # the browser setup and CLI pairing lock
ERROR_BACKOFF_S = 60.0


class DeviceWorker:
    """One robot's device-pairing loop (see the module docstring)."""

    def __init__(  # noqa: PLR0913 -- injectable seams for tests
        self,
        directory: pathlib.Path,
        enroll_url: str,
        *,
        http_options: dict | None = None,
        clock: Callable[[], pd.Clock] = pd.read_clock,
        wait: Callable[[float], object] | None = None,
        rng: Callable[[], float] = random.random,
        activate: Callable[[], bool] | None = None,
    ) -> None:
        """Bind the worker to an identity directory and a fleet service base URL."""
        self.directory = pathlib.Path(directory)
        self.enroll_url = enroll_url
        self.http_options = dict(http_options or {})
        self.clock = clock
        self.rng = rng
        self.stop_event = threading.Event()
        self.wait = wait or self.stop_event.wait
        self.activate = activate or _activate_streams
        self.held: object | None = None
        self.diagnostic: str | None = None
        self._installed = False
        self._last_start_problem: str | None = None
        self.display = "keyed"
        self.state: dict | None = None
        self._banner: tuple[str, float] | None = None

    # -- lifetime -----------------------------------------------------------

    @contextlib.contextmanager
    def session(self) -> Iterator[None]:
        """Hold the device-pairing lock (single worker) for the worker's lifetime."""
        with pd.hold(self.directory) as held:
            self.held = held
            try:
                yield
            finally:
                self.held = None

    def run(self) -> None:
        """Run until enrolled or stopped. Never raises; never takes the server down.

        A lock that is busy (another device worker) or a permission or
        ownership problem at start-up is retried every STATUS_REFRESH_S
        rather than ending the worker. The status file is left to whoever
        actually holds the device lock.
        """
        from filelock import Timeout

        while not self.stop_event.is_set():
            try:
                with self.session():
                    self._loop()
                    return
            except Timeout:
                self._start_problem("another device-pairing worker holds the lock")
            except pd.UnsafeIdentityDirectoryError as exc:
                self._start_problem(str(exc))  # fixed, path and uid only
            except OSError as exc:
                self._start_problem(f"identity directory error ({type(exc).__name__})")
            except Exception as exc:
                self._start_problem(f"failed to start ({type(exc).__name__})")
            self.wait(STATUS_REFRESH_S)

    def _start_problem(self, problem: str) -> None:
        """Log a start-up problem at ERROR once, then quietly until it changes."""
        level = logging.INFO if problem == self._last_start_problem else logging.ERROR
        self._last_start_problem = problem
        log.log(level, "Device pairing waits: %s", problem)

    def stop(self) -> None:
        """Ask ``run`` to finish at its next wait."""
        self.stop_event.set()

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                delay = self.step()
            except Exception as exc:  # one failed step never ends the worker
                log.warning("Device pairing step failed (%s); retrying.", type(exc).__name__)
                delay = ERROR_BACKOFF_S
            if self.display == pd.ENROLLED:
                return
            self._sleep(STATUS_REFRESH_S if delay is None else delay)

    def _sleep(self, seconds: float) -> None:
        """Wait in slices of at most STATUS_REFRESH_S, refreshing the status file."""
        remaining = max(seconds, 0.0)
        while remaining > 0 and not self.stop_event.is_set():
            chunk = min(remaining, STATUS_REFRESH_S)
            self.wait(chunk)
            remaining -= chunk
            self._write_status()
            if (self.directory / pd.NEW_REQUEST_FILE).exists():
                return  # act on ``--new`` promptly

    # -- one step -------------------------------------------------------------

    def step(self) -> float | None:
        """Run one bounded step under ``.pairing.lock``; return the delay before the next.

        None means "stopped": the worker only re-checks for ``--new`` every
        STATUS_REFRESH_S. A busy ``.pairing.lock`` (browser or CLI pairing)
        changes nothing and returns STATUS_REFRESH_S.
        """
        from filelock import FileLock, Timeout

        shared = FileLock(str(self.directory / BROWSER_LOCK), mode=0o600, thread_local=False)
        try:
            shared.acquire(timeout=0)
        except Timeout:
            self.diagnostic = "another pairing method is in progress"
            if self.display == pd.WAITING:
                self.display = "backoff"  # no code while another method is pairing
            self._write_status()
            return STATUS_REFRESH_S
        try:
            pairing.clear_active(self.directory)  # a stale marker from a dead holder
            self.diagnostic = None
            delay = self._locked_step()
        finally:
            shared.release()
        if self._installed:
            # Reload streaming only after .pairing.lock is released: the
            # identity is already committed, and a slow reload must not
            # block the browser or CLI flows.
            self._reload_streams()
            self._finish(installed=True)
            return None
        return delay

    def _locked_step(self) -> float | None:
        enrolled = identity.is_enrolled(self.directory)  # re-read once the lock is held
        with pd.transaction(self.directory, held=self.held) as box:
            state = self._apply_new_request(box[0])
            if state is None and not enrolled:
                state = pd.new_attempt(self.directory, self.enroll_url)
            if state is None:  # enrolled by another path, nothing of ours on disk
                self.display = pd.ENROLLED
                return None
            state, refused = self._same_service(state)
            if refused:
                # Never offer the old code. A conflict keeps its evidence
                # (shown as conflict, exit 6); anything else stops as denied.
                state = pd.stop_for_service_change(state)
                box[0] = state
                self.state = state
                log.warning("Device pairing: the configured service changed during a pairing.")
                self.display = state["state"]
                self._write_status()
                return None
            step = pd.resume(state, self.clock(), enrolled)
            step = self._dispatch(step)
            box[0] = step.state
        self.state = step.state
        if step.diagnostic:
            self.diagnostic = step.diagnostic
            log.warning("Device pairing: %s.", step.diagnostic)
        if step.action == "install":
            return self._install(step)
        if step.state["state"] == pd.ENROLLED:
            self._finish()
            return None
        self.display = _display(step)
        self._write_status()
        self._banner_if_due()
        return None if step.action == "stop" else step.delay_s

    def _same_service(self, state: dict) -> tuple[dict, bool]:
        """Keep every request on the service its state was started with.

        A pending or known request is never sent to a different configured
        service (its credentials belong to the old one): the worker refuses
        and stays stopped. A state with no request yet starts over with a new
        key for the configured service, as ``new_attempt`` allows.
        """
        if pd.normalize_enroll_url(state["enroll_url"]) == pd.normalize_enroll_url(self.enroll_url):
            return state, False
        if state.get("pairing_id") or state.get("last_request") or state["state"] != pd.KEYED:
            return state, True
        return pd.new_attempt(self.directory, self.enroll_url, previous=state), False

    def _apply_new_request(self, state: dict | None) -> dict | None:
        marker = self.directory / pd.NEW_REQUEST_FILE
        if not marker.exists():
            return state
        marker.unlink(missing_ok=True)
        if state is not None and state["state"] == pd.STOPPED_DENIED:
            log.warning("Device pairing starts again (pair --new).")
            return pd.clear_stop(state)
        return state

    def _dispatch(self, step: pd.Step) -> pd.Step:
        state = step.state
        if step.action == "start":
            return self._start(state)
        if step.action == "poll":
            if pd.rejected_before_dispatch(state, "poll"):
                return pd.Step(state, "stop", diagnostic="request too large")
            reply = http.post_poll(state["enroll_url"], pd.poll_request(state), **self.http_options)
            now = self.clock()
            outcome = pd.classify(reply.status, reply.body, reply.headers, now_wall=now.wall)
            outcome = _with_reply_diagnostic(outcome, reply)
            return pd.after_poll(state, outcome, self.rng, now=now)
        return step

    def _start(self, state: dict) -> pd.Step:
        if pd.rejected_before_dispatch(state, "start"):
            return pd.Step(state, "stop", diagnostic="request too large")
        reply = http.fetch_nonce(state["enroll_url"], **self.http_options)
        nonce, failure = pd.parse_nonce_response(
            reply.status, reply.body, reply.headers, now_wall=time.time()
        )
        if failure is not None:
            return pd.start_failed(state, _with_reply_diagnostic(failure, reply), self.rng)
        sent = self.clock()  # read immediately before the start POST
        try:
            body = pd.start_request(state, nonce)
            reply = http.post_start(state["enroll_url"], body, **self.http_options)
        except (pd.StartBudgetError, http.RequestTooLargeError):
            return pd.Step(pd.stop_for_budget(state), "stop", diagnostic=pd.STOP_BUDGET)
        except ValueError:  # anything else that stops the start being built
            stopped = pd.stop_with_reason(state, pd.STOP_START_INVALID)
            return pd.Step(stopped, "stop", diagnostic=pd.STOP_START_INVALID)
        return pd.after_start(state, reply.status, reply.body, reply.headers, sent, self.rng)

    def _install(self, step: pd.Step) -> float | None:
        self.display = "installing"
        self._write_status()
        try:
            pairing.install(self.directory, pd.install_pending(step.state), step.issued)
        except (ValueError, OSError) as exc:
            log.warning("Device pairing install refused (%s); retrying.", type(exc).__name__)
            return ERROR_BACKOFF_S
        self._installed = True
        return None

    def _reload_streams(self) -> None:
        for _ in range(10):
            if self.activate():
                return
            self._write_status()  # keep "installing" fresh during a slow reload
            self.wait(3)
        log.warning("Device pairing installed; restart Bagel to load the new identity.")

    def _finish(self, installed: bool = False) -> None:
        """Stop for good once enrolled; never touch an identity another method installed."""
        self.display = pd.ENROLLED
        self._write_status()
        (self.directory / pd.STATE_FILE).unlink(missing_ok=True)  # held the key copy
        if installed:
            log.warning("Device pairing complete: this robot is enrolled.")
        else:
            log.warning("Device pairing stopped: this robot was enrolled by another method.")

    # -- display ----------------------------------------------------------------

    def _write_status(self) -> None:
        if self.state is None:
            return
        try:
            pd.write_status(
                self.directory, self.state, time.time(), self.display, os.getpid(), self.diagnostic
            )
        except (OSError, ValueError, KeyError):
            log.warning("Device pairing status could not be written.")

    def _banner_if_due(self) -> None:
        state = self.state
        if self.display != pd.WAITING or state is None:
            return
        now = time.monotonic()
        code = state["user_code"]
        if self._banner is not None:
            last_code, last_at = self._banner
            if last_code == code and now - last_at < BANNER_EVERY_S:
                return
        self._banner = (code, now)
        minutes = max(int((state["deadline_mono"] - self.clock().mono) // 60), 0)
        log.warning(
            "Pair this robot: enter code %s at %s. Compare the key fingerprint: %s. "
            "The code expires in %d min; a new one appears automatically.",
            code,
            state["verification_uri"],
            pd.format_fingerprint(state["public_key_sha256"]),
            minutes,
        )


def _display(step: pd.Step) -> str:
    """Map a persisted state to its status-file display state."""
    state = step.state
    if state["state"] in (pd.STOPPED_DENIED, pd.STOPPED_CONFLICT, pd.ENROLLED):
        return state["state"]
    if state["state"] == pd.WAITING:
        # A pending code stays usable through poll backoff (until it expires).
        # A conflict-recovery poll is for an already-approved request: no code.
        return "backoff" if state.get("recovering") else pd.WAITING
    return "backoff" if state.get("failures", 0) > 0 else state["state"]


def _with_reply_diagnostic(outcome: pd.Outcome, reply: http.Reply) -> pd.Outcome:
    """Carry the client's fixed diagnostic (e.g. a refused proxy) into the step."""
    if outcome.diagnostic is None and reply.diagnostic is not None:
        return dataclasses.replace(outcome, diagnostic=reply.diagnostic)
    return outcome


def _activate_streams() -> bool:
    try:
        return asyncio.run(pairing.activate())
    except Exception:
        return False


_WORKER: DeviceWorker | None = None


def start_background() -> DeviceWorker | None:
    """Start the worker thread when ``FLEET_PAIRING_DEVICE_ENABLED``; otherwise do nothing."""
    global _WORKER  # noqa: PLW0603 -- one device-pairing worker per server process
    from bagel_mcp.settings import settings

    if not settings.FLEET_PAIRING_DEVICE_ENABLED or _WORKER is not None:
        return _WORKER
    if not settings.FLEET_ENROLL_URL:
        log.warning("Device pairing is enabled but FLEET_ENROLL_URL is not set.")
        return None
    directory = pathlib.Path(settings.FLEET_IDENTITY_DIRECTORY)
    if identity.is_enrolled(directory):
        log.info("Device pairing not started: this robot is already enrolled.")
        return None
    worker = DeviceWorker(directory, settings.FLEET_ENROLL_URL)
    threading.Thread(target=worker.run, name="device-pairing", daemon=True).start()
    _WORKER = worker
    return worker
