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

```
python scripts/stage_nav_sim.py toy OUTPUT_DIR     # OUTPUT_DIR/driver and OUTPUT_DIR/sut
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
under gVisor `runsc`.
