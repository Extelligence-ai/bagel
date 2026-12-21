"""The driver and the shim, run as plain processes on localhost (no container engine)."""

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from bagel_mcp.nav import scores as nav_scores
from scripts import stage_nav_sim
from test.nav import toy

DEADLINE_S = 60
TRIAL = toy.scenario_params() | {"lookahead": 0.6}


@pytest.fixture(scope="module")
def staged(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    return stage_nav_sim.stage("toy", tmp_path_factory.mktemp("stage"))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Shim:
    """A shim process on its own port, working in its own folder."""

    def __init__(self, sut: Path, tmp_path: Path, env: dict[str, str]) -> None:
        self.port = free_port()
        launch = f"{sys.executable} {sut / 'toy_sim.py'}"
        self.process = subprocess.Popen(  # noqa: S603
            [sys.executable, str(sut / "shim.py")],
            env={
                **os.environ,
                "BAGEL_NAV_PORT": str(self.port),
                "BAGEL_NAV_BASELINE": str(sut / "baseline.yaml"),
                "BAGEL_NAV_KNOBS": str(sut / "nav-knobs.json"),
                "BAGEL_NAV_LAUNCH": launch,
                "BAGEL_NAV_WORK": str(tmp_path / "work"),
                **env,
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.address = f"127.0.0.1:{self.port}"
        deadline = time.monotonic() + 15
        while True:
            try:
                self.get("/health")
                return
            except OSError:
                assert time.monotonic() < deadline, "the shim did not start"
                time.sleep(0.1)

    def get(self, path: str) -> dict:
        with urllib.request.urlopen(f"http://{self.address}{path}", timeout=5) as response:
            return json.loads(response.read())

    def post(self, path: str, body: object) -> tuple[int, dict]:
        request = urllib.request.Request(
            f"http://{self.address}{path}", data=json.dumps(body).encode(), method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def finished(self) -> dict:
        deadline = time.monotonic() + DEADLINE_S
        while (status := self.get("/status"))["state"] not in ("done", "failed"):
            assert time.monotonic() < deadline, status
            time.sleep(0.1)
        return status


@pytest.fixture
def shim(staged: tuple[Path, Path], tmp_path: Path) -> Iterator[Callable[..., Shim]]:
    started: list[Shim] = []

    def start(**env: str) -> Shim:
        started.append(Shim(staged[1], tmp_path, env))
        return started[-1]

    yield start
    for each in started:
        each.process.kill()
        each.process.wait()


def request(**changes: object) -> dict:
    scenario = {k: TRIAL[k] for k in ("world", "route", "seed", "time_limit", "goal_tolerance")}
    return {"overrides": {"controller.lookahead": 0.6}, **scenario} | changes


def drive(
    driver: Path, tmp_path: Path, address: str, params: dict | None = None, **env: str
) -> tuple[int, dict]:
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(driver / "driver.py")],
        env={
            **os.environ,
            "BAGEL_TRIAL_PARAMS": json.dumps(TRIAL if params is None else params),
            "BAGEL_TRIAL_SUT": address,
            "BAGEL_NAV_OUT": str(out),
            "BAGEL_NAV_KNOBS": str(driver / "nav-knobs.json"),
            "BAGEL_NAV_STARTUP_S": "20",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=DEADLINE_S * 2,
        check=False,
    )
    return done.returncode, json.loads((out / "result.json").read_text())


def test_a_trial_carries_a_scorable_recording_home(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    code, result = drive(staged[0], tmp_path, shim().address)
    assert code == 0, result
    assert set(result) == {
        "state", "baseline_sha256", "overrides_applied", "sim_seconds", "wall_seconds",
        "shim_version",
    }  # fmt: skip
    assert result["wall_seconds"] is None  # the toy does not say
    assert result["state"] == "done"
    assert result["overrides_applied"] == {"controller.lookahead": 0.6}
    baseline = (staged[1] / "baseline.yaml").read_bytes()
    assert result["baseline_sha256"] == hashlib.sha256(baseline).hexdigest()
    recording = tmp_path / "out" / "recording.mcap"
    scored = nav_scores.score(recording, nav_scores.NavConfig())
    assert scored["scores"]["goals_reached_fraction"]["value"] == 1.0
    assert result["sim_seconds"] == pytest.approx(scored["source"]["duration_s"], abs=0.1)


def test_the_recording_equals_an_in_process_run(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    assert drive(staged[0], tmp_path, shim().address)[0] == 0
    local = toy.run(tmp_path / "local", {"lookahead": 0.6})
    assert (tmp_path / "out" / "recording.mcap").read_bytes() == local.read_bytes()


def test_result_json_names_no_scenario(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    drive(staged[0], tmp_path, shim().address)
    text = (tmp_path / "out" / "result.json").read_text()
    for word in ("scenario", "dogleg", TRIAL["route"]):
        assert word not in text


def test_a_perturbation_reaches_the_simulator(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    drive(staged[0], tmp_path / "plain", shim().address)
    code, _ = drive(staged[0], tmp_path / "drifty", shim().address, TRIAL | {"odom_drift": 0.1})
    assert code == 0
    plain = (tmp_path / "plain" / "out" / "recording.mcap").read_bytes()
    drifty = (tmp_path / "drifty" / "out" / "recording.mcap").read_bytes()
    assert plain != drifty


def test_a_float_knob_the_runner_wrote_as_an_integer_is_a_float_override(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    code, result = drive(staged[0], tmp_path, shim().address, TRIAL | {"max_vel_x": 1})
    assert code == 0, result
    assert result["overrides_applied"]["controller.max_vel_x"] == 1.0
    assert isinstance(result["overrides_applied"]["controller.max_vel_x"], float)


# -- each failure --------------------------------------------------------------------------


def test_an_override_that_names_nothing_is_refused_by_the_shim(
    shim: Callable[..., Shim],
) -> None:
    code, body = shim().post("/run", request(overrides={"controller.lookahed": 1.0}))
    assert code == 400
    assert "matches no scalar" in body["error"]


def test_an_override_of_the_wrong_type_is_refused_by_the_shim(shim: Callable[..., Shim]) -> None:
    code, body = shim().post("/run", request(overrides={"controller.lookahead": 1}))
    assert code == 400
    assert "holds a float" in body["error"]


@pytest.mark.parametrize(
    "change",
    [
        {"route": ""},
        {"seed": "1"},
        {"time_limit": 0},
        {"overrides": []},
        {"perturbations": {"Bad": 1}},
        {"surprise": 1},
        {"overrides": {"controller.lookahead": [1.0]}},
    ],
)
def test_a_malformed_request_is_refused_by_the_shim(
    change: dict, shim: Callable[..., Shim]
) -> None:
    running = shim()
    assert running.post("/run", request(**change))[0] == 400
    assert running.get("/status")["state"] == "idle"


def test_the_driver_reports_a_refused_override(
    staged: tuple[Path, Path], tmp_path: Path, shim: Callable[..., Shim]
) -> None:
    """Host and image catalogues agree on the digest, but a path no longer resolves."""
    for folder in staged:
        mapping = json.loads((folder / "nav-knobs.json").read_text())
        mapping["lookahead"]["paths"] = ["controller.lookahed"]
        (tmp_path / folder.name).mkdir()
        (tmp_path / folder.name / "nav-knobs.json").write_text(json.dumps(mapping))
    running = shim(BAGEL_NAV_KNOBS=str(tmp_path / "sut" / "nav-knobs.json"))
    code, result = drive(
        staged[0], tmp_path, running.address,
        BAGEL_NAV_KNOBS=str(tmp_path / "driver" / "nav-knobs.json"),
    )  # fmt: skip
    assert code == 1
    assert result["state"] == "failed"
    assert "matches no scalar" in result["detail"]
    assert not (tmp_path / "out" / "recording.mcap").exists()


def test_a_catalogue_that_differs_between_the_images_fails_the_trial(
    staged: tuple[Path, Path], tmp_path: Path, shim: Callable[..., Shim]
) -> None:
    other = tmp_path / "other.json"
    mapping = json.loads((staged[1] / "nav-knobs.json").read_text())
    mapping["lookahead"]["type"] = "int"
    other.write_text(json.dumps(mapping))
    code, result = drive(staged[0], tmp_path, shim().address, BAGEL_NAV_KNOBS=str(other))
    assert code == 1
    assert "different knob catalogues" in result["detail"]


def test_a_simulator_that_never_comes_up_fails_the_trial(
    staged: tuple[Path, Path], tmp_path: Path
) -> None:
    code, result = drive(staged[0], tmp_path, f"127.0.0.1:{free_port()}", BAGEL_NAV_STARTUP_S="2")
    assert code == 1
    assert result["state"] == "failed"
    assert "not ready in 2 s" in result["detail"]


def test_the_simulators_clocks_reach_the_result(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    # A simulator that says how long the run took on each clock: their ratio is its
    # real-time factor, which a slow host or a strict sandbox lowers.
    script = tmp_path / "timed.py"
    script.write_text(
        "import json, subprocess, sys\n"
        f"subprocess.run([sys.executable, {str(staged[1] / 'toy_sim.py')!r}, *sys.argv[1:]],"
        " check=True, stdout=subprocess.DEVNULL)\n"
        "print('noise {not json')\n"
        "print(json.dumps({'sim_seconds': 30.5, 'wall_seconds': 61.0, 'goals': ['succeeded']}))\n"
    )
    launch = f"{sys.executable} {script}"
    code, result = drive(staged[0], tmp_path, shim(BAGEL_NAV_LAUNCH=launch).address)
    assert code == 0, result
    assert (result["sim_seconds"], result["wall_seconds"]) == (30.5, 61.0)


def test_a_route_that_starts_at_negative_coordinates_reaches_the_simulator(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    # "-2.0,-0.5,0.0;..." must arrive as the route, not be taken for a flag.
    route = "-2.0,-0.5,0.0;1.5,0.5,0.0"
    code, result = drive(staged[0], tmp_path, shim().address, TRIAL | {"route": route})
    assert code == 0, result


def test_a_simulator_that_fails_to_run_fails_the_trial_and_says_why(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    broken = f"{sys.executable} -c 'import sys; sys.stderr.write(\"engine blew up\"); sys.exit(3)'"
    code, result = drive(staged[0], tmp_path, shim(BAGEL_NAV_LAUNCH=broken).address)
    assert code == 1
    assert "exited 3" in result["detail"]
    assert "engine blew up" in result["detail"]


def test_a_simulator_that_writes_no_recording_fails_the_trial(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    quiet = f"{sys.executable} -c pass"
    code, result = drive(staged[0], tmp_path, shim(BAGEL_NAV_LAUNCH=quiet).address)
    assert code == 1
    assert result["state"] == "failed"


def test_a_recording_over_the_cap_fails_the_trial_and_leaves_none(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    code, result = drive(staged[0], tmp_path, shim().address, BAGEL_NAV_MAX_RECORDING="1000")
    assert code == 1
    assert "over 1000 bytes" in result["detail"]
    assert not (tmp_path / "out" / "recording.mcap").exists()


def test_a_run_that_overruns_its_wall_allowance_fails_the_trial(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    slow = f"{sys.executable} -c 'import time; time.sleep(30)'"
    code, result = drive(
        staged[0], tmp_path, shim(BAGEL_NAV_LAUNCH=slow).address,
        TRIAL | {"time_limit": 1}, BAGEL_NAV_STARTUP_S="1", BAGEL_NAV_WALL_PER_SIM_S="1",
    )  # fmt: skip
    assert code == 1
    assert "did not finish in time" in result["detail"]


def test_a_missing_trial_param_is_a_failed_trial(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    params = {k: v for k, v in TRIAL.items() if k != "route"}
    code, result = drive(staged[0], tmp_path, shim().address, params)
    assert code == 1
    assert "no route" in result["detail"]


def test_the_driver_writes_a_result_even_without_a_trial(
    staged: tuple[Path, Path], tmp_path: Path
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("BAGEL_TRIAL")}
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(staged[0] / "driver.py")],
        env=env | {"BAGEL_NAV_OUT": str(out)}, capture_output=True, check=False,
    )  # fmt: skip
    assert done.returncode == 1
    assert json.loads((out / "result.json").read_text())["state"] == "failed"


# -- the shim's own surface ----------------------------------------------------------------


def test_the_recording_is_not_served_before_a_run_is_done(shim: Callable[..., Shim]) -> None:
    running = shim()
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(f"http://{running.address}/recording", timeout=5)
    assert caught.value.code == 409
    with pytest.raises(urllib.error.HTTPError) as unknown:
        urllib.request.urlopen(f"http://{running.address}/nowhere", timeout=5)
    assert unknown.value.code == 404


def test_a_shim_runs_once(shim: Callable[..., Shim]) -> None:
    running = shim()
    assert running.post("/run", request())[0] == 202
    assert running.finished()["state"] == "done"
    code, body = running.post("/run", request())
    assert code == 400
    assert "already run" in body["error"]


def test_health_names_the_baseline_and_the_catalogue(
    staged: tuple[Path, Path], shim: Callable[..., Shim]
) -> None:
    health = shim().get("/health")
    assert health["ready"] is True
    assert (
        health["baseline_sha256"]
        == hashlib.sha256((staged[1] / "baseline.yaml").read_bytes()).hexdigest()
    )
    assert (
        health["catalogue_digest"]
        == hashlib.sha256((staged[0] / "nav-knobs.json").read_bytes()).hexdigest()
    )


def test_both_images_carry_the_same_catalogue(staged: tuple[Path, Path]) -> None:
    assert (staged[0] / "nav-knobs.json").read_bytes() == (
        staged[1] / "nav-knobs.json"
    ).read_bytes()
    assert (staged[0] / "trial-params.schema.json").is_file()
    assert not (staged[1] / "trial-params.schema.json").exists()


# -- a misbehaving shim, and a second request -----------------------------------------------


def _load_driver(staged: tuple[Path, Path]) -> object:
    import importlib.util

    spec = importlib.util.spec_from_file_location("nav_driver", staged[0] / "driver.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _short_server(declared: int, sent: bytes) -> tuple[socket.socket, str]:
    """A server that promises ``declared`` bytes, sends ``sent`` and hangs up."""
    import threading

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)

    def serve() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            conn.recv(4096)
            head = f"HTTP/1.1 200 OK\r\nContent-Length: {declared}\r\n\r\n".encode()
            conn.sendall(head + sent)
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    return listener, f"http://127.0.0.1:{listener.getsockname()[1]}"


def test_a_truncated_recording_fails_the_trial(staged: tuple[Path, Path], tmp_path: Path) -> None:
    driver = _load_driver(staged)
    listener, base = _short_server(100, b"abc")
    try:
        with pytest.raises(driver.TrialError, match="3 of 100"):
            driver.fetch_recording(base, str(tmp_path / "recording.mcap"))
    finally:
        listener.close()


def test_a_response_cut_short_is_a_failed_trial_not_a_crash(
    staged: tuple[Path, Path], tmp_path: Path
) -> None:
    driver = _load_driver(staged)
    listener, base = _short_server(100, b'{"ready"')
    try:
        with pytest.raises(driver.TrialError, match="/health"):
            driver._call(base, "/health")
    finally:
        listener.close()


def test_a_rejected_second_run_cannot_change_the_first_runs_params(
    shim: Callable[..., Shim], tmp_path: Path
) -> None:
    slow = f"{sys.executable} -c 'import time; time.sleep(5)'"
    running = shim(BAGEL_NAV_LAUNCH=slow)
    assert running.post("/run", request())[0] == 202
    params = tmp_path / "work" / "params.yaml"
    before = params.read_text()
    code, _ = running.post("/run", request(overrides={"controller.lookahead": 2.0}))
    assert code == 400
    assert params.read_text() == before


def test_a_refused_request_leaves_the_shim_free_for_a_good_one(shim: Callable[..., Shim]) -> None:
    running = shim()
    assert running.post("/run", request(overrides={"controller.lookahed": 1.0}))[0] == 400
    assert running.post("/run", request())[0] == 202
    assert running.finished()["state"] == "done"


def test_a_route_that_starts_at_a_negative_coordinate_runs(
    staged: tuple[Path, Path], shim: Callable[..., Shim], tmp_path: Path
) -> None:
    """Passed as ``--route -1,...`` argparse would read the value as an option."""
    route = "-1,-1,0.5;3,-1,0;3,2,1.5"
    code, result = drive(staged[0], tmp_path, shim().address, TRIAL | {"route": route})
    assert code == 0, result
    scored = nav_scores.score(tmp_path / "out" / "recording.mcap", nav_scores.NavConfig())
    assert scored["scores"]["goals_reached_fraction"]["value"] == 1.0
