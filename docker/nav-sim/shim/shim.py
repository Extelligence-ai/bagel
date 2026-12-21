"""The simulator shim: the one HTTP port a navigation simulator image offers its driver.

    GET  /health     {"ready": true, "baseline_sha256": ..., "catalogue_digest": ...}
    POST /run        {overrides, world, route, seed, time_limit, goal_tolerance, perturbations}
                     patch the baseline, launch the simulator; 202, or 400 with the reason
    GET  /status     {"state": "idle|starting|running|done|failed", "detail": ..., "result": ...}
    GET  /recording  the MCAP, once the state is ``done``

It does one run per process. The simulator is whatever ``BAGEL_NAV_LAUNCH`` names, started
as ``<launch> --params=FILE --world=W --route=R --seed=S --time-limit=T --goal-tolerance=G
--out=RECORDING [--<perturbation>=V ...]`` (one token each, since a value may start with ``-``).
It exits 0 with the recording written, and may print one JSON line with ``sim_seconds`` and
``wall_seconds`` (how long the run took on each clock; their ratio is the simulator's
real-time factor).

An override must name exactly one scalar in the baseline (the same resolver the host uses,
``yamlpath.py`` copied next to this file) and keep that scalar's type, so a typo or a unit
slip is refused here, not tuned silently.

Standard library and PyYAML.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml
import yamlpath

VERSION = 1
PORT = int(os.environ.get("BAGEL_NAV_PORT", "8080"))
BASELINE = Path(os.environ.get("BAGEL_NAV_BASELINE", "/opt/bagel-nav/baseline.yaml"))
KNOBS = Path(os.environ.get("BAGEL_NAV_KNOBS", "/opt/bagel-nav/nav-knobs.json"))
LAUNCH = shlex.split(os.environ.get("BAGEL_NAV_LAUNCH", "python /opt/bagel-nav/toy_sim.py"))
WORK = Path(os.environ.get("BAGEL_NAV_WORK", "/tmp/nav"))  # noqa: S108 -- the sandbox's /tmp
LOG_TAIL = 2048
MAX_BODY = 64 * 1024
MAX_OVERRIDES = 64
MAX_TEXT = 256
CHUNK = 1 << 20
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SCENARIO_TEXT = ("world", "route")
_SCENARIO_NUMBERS = ("seed", "time_limit", "goal_tolerance")


class RefusedError(ValueError):
    """The request cannot be run as asked."""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _scalar(value: object) -> bool:
    return isinstance(value, bool | int | float | str) and (
        not isinstance(value, float) or (value == value and abs(value) != float("inf"))  # noqa: PLR0124
    )


def _check_scenario(request: dict) -> None:
    allowed = {*_SCENARIO_TEXT, *_SCENARIO_NUMBERS, "overrides", "perturbations"}
    if not isinstance(request, dict) or set(request) - allowed:
        raise RefusedError("the request has fields this shim does not know")
    for name in _SCENARIO_TEXT:
        if not isinstance(request.get(name), str) or not 0 < len(request[name]) <= MAX_TEXT:
            raise RefusedError(f"{name} must be a short text")
    for name in _SCENARIO_NUMBERS:
        value = request.get(name)
        if isinstance(value, bool) or not isinstance(value, int | float) or value != value:  # noqa: PLR0124
            raise RefusedError(f"{name} must be a number")
    if request["time_limit"] <= 0 or request["goal_tolerance"] <= 0:
        raise RefusedError("time_limit and goal_tolerance must be positive")


def _check(request: dict) -> tuple[dict, dict]:
    """Return the request's ``(overrides, perturbations)``, or refuse the request."""
    _check_scenario(request)
    overrides = request.get("overrides", {})
    perturbations = request.get("perturbations", {})
    for what, mapping in (("overrides", overrides), ("perturbations", perturbations)):
        if not isinstance(mapping, dict) or len(mapping) > MAX_OVERRIDES:
            raise RefusedError(f"{what} must be an object of at most {MAX_OVERRIDES} entries")
    if not all(_scalar(v) for v in (*overrides.values(), *perturbations.values())):
        raise RefusedError("override and perturbation values must be numbers, booleans or text")
    if not all(_NAME.fullmatch(name) for name in perturbations):
        raise RefusedError("perturbation names are lowercase words joined by underscores")
    return overrides, perturbations


class Run:
    """The one run this process does."""

    def __init__(self) -> None:
        """Start idle."""
        self.lock = threading.Lock()
        self.state = "idle"
        self.detail = ""
        self.result: dict | None = None
        self.recording = WORK / "recording.mcap"

    def snapshot(self) -> dict:
        """Return the status document."""
        with self.lock:
            return {"state": self.state, "detail": self.detail, "result": self.result}

    def start(self, request: dict) -> None:
        """Check the request, take the one run, patch the baseline and launch the simulator."""
        _check(request)
        with self.lock:
            if self.state != "idle":
                raise RefusedError("this shim has already run once")
            self.state = "starting"  # taken before anything is written: a second request stops here
        try:
            overrides, command = self._prepare(request)
        except RefusedError:
            with self.lock:
                self.state = "idle"
            raise
        threading.Thread(target=self._launch, args=(command, overrides), daemon=True).start()

    def _prepare(self, request: dict) -> tuple[dict, list[str]]:
        overrides, perturbations = _check(request)
        baseline = yaml.safe_load(BASELINE.read_text(encoding="utf-8"))
        patched = self._patch(baseline, overrides)
        WORK.mkdir(parents=True, exist_ok=True)
        params = WORK / "params.yaml"
        params.write_text(yaml.safe_dump(patched, sort_keys=False), encoding="utf-8")
        command = [*LAUNCH, f"--params={params}"]
        for flag, value in (
            ("world", request["world"]),
            ("route", request["route"]),
            ("seed", int(request["seed"])),
            ("time-limit", request["time_limit"]),
            ("goal-tolerance", request["goal_tolerance"]),
            ("out", self.recording),
        ):
            command.append(f"--{flag}={value}")  # one token: a value may start with "-"
        for name, value in sorted(perturbations.items()):
            command.append(f"--{name.replace('_', '-')}={value}")
        return overrides, command

    @staticmethod
    def _patch(baseline: dict, overrides: dict) -> dict:
        try:
            for path, value in overrides.items():
                old = yamlpath.get(baseline, path)
                if type(old) is not type(value):
                    raise RefusedError(
                        f"{path!r} holds a {type(old).__name__}; got a {type(value).__name__}"
                    )
            return yamlpath.patch(baseline, overrides)
        except yamlpath.PathError as error:
            raise RefusedError(str(error)) from None

    def _launch(self, command: list[str], overrides: dict) -> None:
        log = WORK / "launch.log"
        try:
            with log.open("wb") as stream:
                process = subprocess.Popen(  # noqa: S603 -- the launch command is baked in
                    command, stdout=stream, stderr=subprocess.STDOUT
                )
                with self.lock:
                    self.state = "running"
                code = process.wait()
        except OSError as error:
            self._finish("failed", f"could not start the simulator: {error}", None)
            return
        tail = log.read_bytes()[-LOG_TAIL:].decode("utf-8", "replace")
        if code != 0 or not self.recording.is_file():
            self._finish("failed", f"the simulator exited {code}: {tail}", None)
            return
        self._finish("done", "", {**self._summary(tail), "overrides_applied": overrides})

    @staticmethod
    def _summary(tail: str) -> dict:
        lines = [line for line in tail.splitlines() if line.startswith("{")]
        try:
            said = json.loads(lines[-1]) if lines else {}
        except ValueError:
            said = {}
        said = said if isinstance(said, dict) else {}
        times = {
            name: value if isinstance(value, int | float) and not isinstance(value, bool) else None
            for name in ("sim_seconds", "wall_seconds")
            for value in [said.get(name)]
        }
        return {"baseline_sha256": _sha256(BASELINE), **times, "shim_version": VERSION}

    def _finish(self, state: str, detail: str, result: dict | None) -> None:
        with self.lock:
            self.state, self.detail, self.result = state, detail, result


class Handler(BaseHTTPRequestHandler):
    """Serve the four endpoints."""

    run: Run
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: object) -> None:
        """Say nothing: a trial's container has no log driver."""

    def _json(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        """Answer /health, /status and /recording."""
        if self.path == "/health":
            self._json(
                200,
                {
                    "ready": True,
                    "baseline_sha256": _sha256(BASELINE),
                    "catalogue_digest": _sha256(KNOBS),
                },
            )
        elif self.path == "/status":
            self._json(200, self.run.snapshot())
        elif self.path == "/recording":
            self._recording()
        else:
            self._json(404, {"error": "not found"})

    def _recording(self) -> None:
        if self.run.snapshot()["state"] != "done":
            self._json(409, {"error": "there is no finished recording"})
            return
        size = self.run.recording.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with self.run.recording.open("rb") as stream:
            while chunk := stream.read(CHUNK):
                self.wfile.write(chunk)

    def do_POST(self) -> None:
        """Answer /run."""
        if self.path != "/run":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
            if not 0 <= length <= MAX_BODY:
                raise RefusedError("the request body is missing or too large")
            self.run.start(json.loads(self.rfile.read(length)))
        except (RefusedError, ValueError) as error:
            self._json(400, {"error": str(error)})
            return
        self._json(202, {"state": "starting"})


def main() -> int:
    """Serve until the container is stopped."""
    Handler.run = Run()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)  # noqa: S104 -- the declared port
    server.daemon_threads = True
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
