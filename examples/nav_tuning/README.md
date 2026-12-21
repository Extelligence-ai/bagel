# Nav2 tuning example

A small study for the TurtleBot3 + Nav2 + Gazebo sample in
[`docker/nav-sim/tb3`](../../docker/nav-sim/tb3): it tries three top speeds for the DWB
controller on two routes through the `tb3_sandbox` world and keeps a speed only if it also
wins on routes the search never saw.

| File | What it says |
| --- | --- |
| `space.yaml` | the knob to search (`max_vel_x`, 0.18 to 0.34 m/s in steps of 0.08) and the baseline parameters it changes |
| `objective.yaml` | every goal must be reached; then minimise time to goal, path deviation and localisation error |
| `scenarios.dev.yaml` | the two routes the search scores candidates on |

Every knob the sample offers is in [`knobs.yaml`](../../docker/nav-sim/tb3/knobs.yaml).
Add more to `space.yaml` with a range inside the catalogue's; `tune` refuses a space that
does not fit.

## Running it

Needs Linux, Docker, a source checkout and root for two one-off steps.

```sh
uv run python -m bagel_mcp.nav setup-sample --tb3 --dir ~/nav-study
```

This builds the driver and simulator images, pushes them to a registry on
`127.0.0.1:5017` (started if none answers; nothing goes to a public registry), writes the
runner profile and copies of these study files into `~/nav-study`, and makes a held-out
set of routes outside the folder (`$BAGEL_NAV_HOLDOUT_DIR`). It then prints what it does
not do itself: making and mounting the trial scratch filesystem (no larger than the
profile's limit), installing gVisor `runsc`, and the `tune` command to run. Add
`--dry-run` to write the files without building anything, or `--toy` for the toy simulator,
which runs a trial in seconds. The TurtleBot3 simulator runs under `runc` (it cannot keep
real time under gVisor), and its profile admits only the simulator image `setup-sample`
built. Under this profile every simulator image the profile admits runs under `runc`, so
use a `runsc` profile (no `operator_sut`) for a simulator you did not build.

A TurtleBot3 trial takes about half a minute of wall time per route at a real-time factor
of 1 and needs about 700 MiB and four CPUs. `report.md` in the study folder says what was
tried, what each candidate scored and whether the best one held up on the held-out routes.
