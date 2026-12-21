"""The navigation driver: a ROS-free conductor between the trial runner and a simulator.

It reads the trial params, splits them into knobs, scenario and perturbations, asks the
simulator's shim to run (``shim.py``'s four endpoints), and carries the recording back into
``/out``. It exits 0 if the run finished and the recording was saved, 1 otherwise, and
either way writes ``/out/result.json`` so a failed trial explains itself.

Standard library only.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request

PARAMS = "BAGEL_TRIAL_PARAMS"
SUT = "BAGEL_TRIAL_SUT"
OUT = os.environ.get("BAGEL_NAV_OUT", "/out")
KNOBS = os.environ.get("BAGEL_NAV_KNOBS", "/bagel/nav-knobs.json")
STARTUP_S = float(os.environ.get("BAGEL_NAV_STARTUP_S", "120"))
WALL_PER_SIM_S = float(os.environ.get("BAGEL_NAV_WALL_PER_SIM_S", "2"))
MAX_RECORDING = int(os.environ.get("BAGEL_NAV_MAX_RECORDING", str(256 * 1024 * 1024)))
POLL_S = 1.0
REQUEST_S = 10.0
CHUNK = 1 << 20
SCENARIO = ("world", "route", "seed", "time_limit", "goal_tolerance")
RECORDING = "recording.mcap"
RESULT = "result.json"


class TrialError(RuntimeError):
    """The run cannot finish; the message goes into ``result.json``."""


def _call(base: str, path: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data=data)  # noqa: S310 -- our own sut host
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_S) as response:  # noqa: S310
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        reason = error.read(512).decode("utf-8", "replace")
        raise TrialError(f"{path}: HTTP {error.code}: {reason}") from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise TrialError(f"{path}: {type(error).__name__}: {error}") from None


def split(params: dict, catalogue: dict) -> tuple[dict, dict, dict]:
    """Return ``(overrides, scenario, perturbations)`` for the trial's params."""
    overrides: dict = {}
    scenario: dict = {}
    perturbations: dict = {}
    for name, value in params.items():
        if name in catalogue:
            entry = catalogue[name]
            if entry["type"] == "float":
                value = float(value)  # noqa: PLW2901 -- the runner writes 1.0 as 1
            if entry.get("render") == "string":
                value = str(value)  # noqa: PLW2901
            for path in entry["paths"]:
                overrides[path] = value
        elif name in SCENARIO:
            scenario[name] = value
        else:
            perturbations[name] = value
    missing = [name for name in SCENARIO if name not in scenario]
    if missing:
        raise TrialError(f"the trial has no {', '.join(missing)}")
    return overrides, scenario, perturbations


def wait_ready(base: str, catalogue_digest: str) -> dict:
    """Wait for the shim, and check it carries the same catalogue as this image."""
    deadline = time.monotonic() + STARTUP_S
    last = "no answer"
    while time.monotonic() < deadline:
        try:
            health = _call(base, "/health")
        except TrialError as error:
            last = str(error)
            time.sleep(POLL_S)
            continue
        if health.get("ready") is True:
            if health.get("catalogue_digest") != catalogue_digest:
                raise TrialError("the simulator and the driver carry different knob catalogues")
            return health
        time.sleep(POLL_S)
    raise TrialError(f"the simulator was not ready in {STARTUP_S:g} s ({last})")


def wait_done(base: str, time_limit: float) -> dict:
    """Poll until the run is done; return the status."""
    deadline = time.monotonic() + STARTUP_S + WALL_PER_SIM_S * time_limit
    while time.monotonic() < deadline:
        status = _call(base, "/status")
        if status.get("state") == "done":
            return status
        if status.get("state") == "failed":
            raise TrialError(f"the simulator failed: {status.get('detail', '')}")
        time.sleep(POLL_S)
    raise TrialError("the simulator did not finish in time")


def fetch_recording(base: str, destination: str) -> str:
    """Stream the recording into ``destination``, within the size cap; return its sha256."""
    digest = hashlib.sha256()
    size = 0
    try:
        with urllib.request.urlopen(base + "/recording", timeout=REQUEST_S) as response:  # noqa: S310
            declared = int(response.headers.get("Content-Length", "-1"))
            if declared > MAX_RECORDING:
                raise TrialError(f"the recording is over {MAX_RECORDING} bytes")
            with open(destination, "wb") as stream:
                while chunk := response.read(CHUNK):
                    size += len(chunk)
                    if size > MAX_RECORDING:
                        raise TrialError(f"the recording is over {MAX_RECORDING} bytes")
                    digest.update(chunk)
                    stream.write(chunk)
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise TrialError(f"/recording: {type(error).__name__}: {error}") from None
    if declared >= 0 and size != declared:
        raise TrialError(f"the recording stopped at {size} of {declared} bytes")
    if size == 0:
        raise TrialError("the recording is empty")
    return digest.hexdigest()


def _write_result(result: dict) -> None:
    with open(os.path.join(OUT, RESULT), "w", encoding="utf-8") as stream:
        json.dump(result, stream, sort_keys=True)


def drive(params: dict, base: str, catalogue: dict, catalogue_digest: str) -> dict:
    """Run one trial; return what ``result.json`` holds."""
    overrides, scenario, perturbations = split(params, catalogue)
    health = wait_ready(base, catalogue_digest)
    _call(base, "/run", {"overrides": overrides, **scenario, "perturbations": perturbations})
    status = wait_done(base, float(scenario["time_limit"]))
    fetch_recording(base, os.path.join(OUT, RECORDING))
    result = status.get("result") or {}
    return {
        "state": "done",
        "baseline_sha256": result.get("baseline_sha256", health.get("baseline_sha256")),
        "overrides_applied": result.get("overrides_applied", overrides),
        "sim_seconds": result.get("sim_seconds"),
        "wall_seconds": result.get("wall_seconds"),
        "shim_version": result.get("shim_version"),
    }


def main() -> int:
    """Run the trial the environment describes."""
    failed = {
        "state": "failed",
        "baseline_sha256": None,
        "overrides_applied": {},
        "sim_seconds": None,
        "wall_seconds": None,
        "shim_version": None,
    }
    try:
        params = json.loads(os.environ[PARAMS])
        base = "http://" + os.environ[SUT]
        with open(KNOBS, "rb") as stream:
            raw = stream.read()
        result = drive(params, base, json.loads(raw), hashlib.sha256(raw).hexdigest())
    except (TrialError, KeyError, ValueError, OSError) as error:
        failed["detail"] = f"{type(error).__name__}: {error}"[:2048]
        try:
            os.remove(os.path.join(OUT, RECORDING))
        except OSError:
            pass
        _write_result(failed)
        return 1
    _write_result(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
