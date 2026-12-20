# Navigation simulator images

Images for tuning a robot's navigation parameters against simulated routes. A study
(`python -m bagel_mcp.nav tune`) runs one trial per candidate and scenario on the
experiment runner's local backend: a **driver** image and a **simulator** image, each in
its own sandbox, joined by one declared HTTP port.

| Folder | Image | What it is |
|---|---|---|
| `driver/` | driver | `driver.py`, standard library only. Holds the knob catalogue (`/bagel/trial-params.schema.json`, `/bagel/nav-knobs.json`) and `/out`. |
| `shim/` | (in the simulator image) | `shim.py`: patches the baseline params, launches the simulator, serves the recording. |
| `toy/` | simulator | A seeded unicycle with drifting odometry, a pure-pursuit controller and a simple localizer, writing a real ROS 2 MCAP. Three knobs: `max_vel_x`, `lookahead`, `correction_gain`. For tests, loop development and a 30-second demo; not a model of any robot. |
| `tb3/` | simulator | The sample: ROS 2 Jazzy, Gazebo Harmonic (headless, software rendering), a TurtleBot3 Waffle in the sandbox world, Nav2 with AMCL and DWB, and a recorder on sim time. 19 knobs (`tb3/knobs.yaml`): controller limits and critic weights, goal tolerances, inflation, AMCL noise and update thresholds, velocity smoother feedback, collision-monitor stop radius. |

## The protocol

```
driver                                              shim (http://sut:8080)
  GET  /health   ───────────────────────────────►   {ready, baseline_sha256, catalogue_digest}
  POST /run {overrides, world, route, seed,
             time_limit, goal_tolerance,
             perturbations}  ───────────────────►   patch the baseline, launch, 202
  GET  /status   (polled each second)  ─────────►   {state: idle|starting|running|done|failed,
                                                      detail, result}
  GET  /recording  ─────────────────────────────►   MCAP bytes
  write /out/recording.mcap and /out/result.json; exit 0 (done) or 1 (failed)
```

- The driver turns the trial's flat params into overrides with `nav-knobs.json` (knob to YAML
  paths, type, render) and refuses to start if the shim's `catalogue_digest` differs from its own.
- The shim refuses an override that does not name exactly one scalar of the baseline, or
  that changes its type (it uses `yamlpath.py`, the same resolver the host uses).
- `result.json` holds `{state, baseline_sha256, overrides_applied, sim_seconds, wall_seconds,
  shim_version}`, plus a `detail` on failure. It never names a scenario.
- Times are the recording's own clock, so a slow host changes wall time, not scores.

## Building

`python -m bagel_mcp.nav setup-sample --tb3 --dir DIR` (or `--toy`) stages both images,
builds them for this host, pushes them to a local registry (`127.0.0.1:5017`, started if
needed; never a public one), and writes a ready study folder: `profile.json`, the study
files, the pinned images in `sample.json`, and a held-out set. `--dry-run` writes the files
and prints the engine commands without running them. By hand:

```
python scripts/stage_nav_sim.py toy|tb3 OUTPUT_DIR     # OUTPUT_DIR/driver and OUTPUT_DIR/sut
docker build -t bagel-nav-driver OUTPUT_DIR/driver
docker build -t bagel-nav-toy-sut OUTPUT_DIR/sut
```

The staging copies the shim and `yamlpath.py` next to the images' files and generates the
knob catalogue from `toy/knobs.yaml` (`python -m bagel_mcp.nav.catalogue`). Both images carry
the same catalogue, so build the pair from one staging. `toy/space.yaml`, `objective.yaml`
and `scenarios.yaml` are a ready study for them.

Tests: `test/nav/test_nav_protocol.py` runs driver and shim as plain processes;
`test/nav/test_nav_toy_study.py` runs a whole study over the toy in-process;
`test/nav/test_nav_toy_engine.py` (opt in with `BAGEL_TEST_TRIAL_ENGINE=1`, run by the
`trial-isolation` CI job on amd64 and arm64) runs the same study through the built images
under gVisor `runsc`. `test/nav/test_nav_tb3_engine.py` (opt in with `BAGEL_TEST_NAV_TB3=1`,
run by the nightly `nav-sim` workflow on amd64 and arm64) applies the TurtleBot3 sample's
acceptance checks and runs a three-candidate study (under `runsc`; on arm64 the simulator
runs under `runc`, see below).

## The TurtleBot3 sample

Nothing from Nav2, Gazebo or the TurtleBot3 simulation package is kept in this repository:
they are installed from the ROS apt repository in the image, and `tb3/make_assets.py`
writes the world and robot variants from the installed files while the image builds (the
Waffle without its depth camera, plus a ground-truth odometry publisher on
`/ground_truth/odom`). The map is the one `nav2_bringup` installs; `setup-sample` copies it
out of the built image to draw held-out routes. The baseline params
(`tb3/config/nav2_params.yaml`) and the catalogue are ours.

One trial (`tb3/run_sample.py`, started by the shim): launch the stack with the robot at the
route's first pose (AMCL is given that pose through `set_initial_pose`), wait until Nav2 is
active and AMCL has published `map -> odom`, start `ros2 bag record --use-sim-time` with the
navigation topics and the hidden action topics, send each goal through `NavigateToPose`
(cancelled at the scenario's `time_limit`, in sim seconds), stop the recorder. It reports
`sim_seconds` and `wall_seconds`; their ratio is the simulator's real-time factor.

Clocks. The recorder runs on sim time, so message times, header stamps and the scores are
all in the simulator's clock: a slow host or a strict sandbox (real-time factor below 1)
changes how long a trial takes, not its scores. A recording made without
`--use-sim-time` would have log times on the wall clock while stamps are sim time; the
scores then map one onto the other, which holds only while the real-time factor is 1.

**Runtime.** On amd64 the simulator runs as a candidate under gVisor `runsc`, as the driver
does. On arm64 the sample takes fallback F1 of its acceptance table: on GitHub's 4-vCPU arm64
runners under `runsc`, the baseline missed its goal at a real-time factor of about 0.5 with
the lidar at about 3 Hz of sim time, so `setup-sample` writes `runtimes.operator_sut: runc`
into the profile there and the simulator, an image we build, runs as operator software
under `runc`. The driver stays under `runsc`. The rest of the isolation is the same.

On amd64 under `runsc` the table passes (real-time factor about 1, lidar at 5 Hz), but in one
nightly study 5 of 12 finalist trials ended against a wall or pillar, with the same
parameters that passed in the trials around them: the robot kept moving on commands up to
2 s old, which points at contention in the sandbox, not at the candidate. The study records
those trials as missed goals, and with `aggregate: repeats: worst` they can sink a
finalist. On arm64 under `runc` all 20 trials of the same study were scored.

Under the trial isolation (no devices, read-only root, `noexec` `/tmp`, no network but the
driver's port, all capabilities dropped): Gazebo renders the lidar in software (Mesa
llvmpipe over EGL, `--headless-rendering`); Fast DDS keeps its default transports
(shared memory and UDP on loopback; with UDP alone, lifecycle service replies timed out in our runs). The
image sets `GZ_PARTITION`: Gazebo's transport otherwise names its partition after the user, and the
runner's sandbox uid has no account in the image, so the server and its clients never found each other
and the trial failed with no `/clock`. The baseline raises `bt_navigator`'s `default_server_timeout`
from Nav2's 20 ms to 1000 ms: under gVisor the controller took longer than 20 ms to acknowledge a goal
and the navigator aborted every goal at once. A trial uses about 300 threads and 700 MiB.
