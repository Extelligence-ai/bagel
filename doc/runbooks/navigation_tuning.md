# Navigation scoring and tuning

Bagel can score how well a robot navigated (from a recording), and it can search a
navigation stack's parameters against simulated routes and tell you whether any setting
is reliably better than the one you have. Both use the same scores.

| You have | Use | Needs |
| --- | --- | --- |
| A recording of a Nav2 run (ROS 2 bag or MCAP) | [`score`](#1-score-a-recording): is it getting there, staying on the plan, knowing where it is? | Nothing but Bagel |
| A params file and a simulator | [`tune`](#3-tune-the-turtlebot3-sample): which values make the scores better, and does it hold up on routes the search never saw? | Linux, Docker, gVisor, a source checkout |

Commands below run from a checkout of this repository (`uv sync`), as `uv run python -m
bagel_mcp.nav ...`. Blocks marked as such in the tests run against the committed fixtures,
so what you read here is what runs.

## 1. Score a recording

```sh offline
printf 'robot_radius: 0.22\n' > nav_config.yaml
python -m bagel_mcp.nav score test/nav/fixtures/run_06.mcap --config nav_config.yaml
```

The same report comes from the `score_navigation` tool: ask "how did the robot navigate in
`./run_06.mcap`?" and the agent calls it with the path (and the same `config` fields).
`run_06.mcap` is a synthetic run in which the robot spent three seconds in recovery; its
report holds, among nineteen scores, `goals_reached_fraction` 1.0, `freeze_count` 1, and
an event `{"kind": "freeze", "t0": 6.0, "t1": 9.0, "cause": "recovery"}`.

Every score has a `status`:

- `ok`: computed from the preferred inputs.
- `degraded`: computed from a documented fallback; `note` says which.
- `unavailable`: `value` is null and `missing` lists what would fix it. A score that cannot
  be computed is never zero.

What the scores are made from, and where they lie:

| Scores | Made from | Read with care |
| --- | --- | --- |
| `goal_reached`, `goals_reached_fraction`, `time_to_goal_s` | Nav2's action status and, in simulation, the true final pose | A goal counts only if the true position is within `goal_tolerance` (0.25 m) of it. A robot that believes it arrived 0.3 m away is a miss, labelled `believed_success`. |
| `path_dev_*`, `path_length_ratio` | `/plan` against the robot's pose | Replans are followed, so a planner that goes around an obstacle is not punished; the ratio catches wandering. |
| `freeze_*`, `collision_stop_*`, `recovery_count` | Speed, the collision monitor, recovery behaviour | Each freeze event carries a `cause`: `collision_monitor`, `recovery`, `controller`, `not_moving` or `unknown`. |
| `loc_jump_*`, `loc_correction_per_m` | Steps in `map` to `odom` | A jump is a *correction*: a correct loop closure after drift also jumps. |
| `loc_error_*` | The localiser's pose against `/ground_truth/odom` | Simulation only. It is the only honest localisation number. **It reports `degraded` before AMCL has published its first `map` to `odom` transform**: a short degraded stretch at the start of a run is the localiser warming up, not a fault. The sample waits for that transform before it records, and the scores tolerate up to `localizer_start_s` (5 s by default) of it. |
| `min_obstacle_distance_m` | `/scan` minus `robot_radius` | Needs `robot_radius` in the config, as above; without it the score is `unavailable`. |

Record on **sim time** (`ros2 bag record --use-sim-time`) and with
`--include-hidden-topics`. The scores treat a recording's log times and its header stamps as
one clock. A simulator that runs slower than real time (a real-time factor below 1) and a
recording made on the wall clock misalign the windows. Jazzy's recorder also writes the
action status and feedback topics as hidden topics with an empty schema; the scores decode
them with the definitions they know, but only if they were recorded.

## 2. A tuning study, in the order things happen

A study is three files you write and a loop Bagel runs:

```
space.yaml         which values may move, and how far (the baseline params file is read, never written)
objective.yaml     what good means: hard requirements, then a weighted sum to minimise
scenarios.dev.yaml the routes it drives
```

```
preflight    check the files against the simulator's catalogue; a typo can never tune nothing
baseline     the params as they stand (candidate c0000) on every route
explore      each proposed candidate on every route, once
finalists    the best few again, three repeats on new seeds
holdout      the baseline and the best candidate on routes the search never saw
decide       "accepted" only if the held-out gain beats both 5% and the baseline's own spread
```

Everything it writes goes under the study folder. Three things worth knowing before you
write an objective:

- `require` is hard (a candidate that breaks it on any run is infeasible); `minimize` is
  soft (`weight` times value over `scale`, summed; lower is better). Candidates rank
  feasible first, then by objective.
- A trial that crashes, times out or ends against a wall is not retried: settings that
  break the stack are bad settings, and they count against the candidate.
- With `aggregate: {scenarios: mean, repeats: worst}`, one bad repeat counts against a
  finalist. That is the point, and it is also how a flaky simulator hurts: see the amd64
  note in section 3.

Do not want to write the objective yourself? Describe what you want to an agent that has
Bagel connected ("never gets stuck, gets there quickly, smooth, not hugging walls") and it
uses the `compose/nav_objective` capability: it drafts `objective.yaml` and `space.yaml`,
shows which of your words became which line (never gets stuck: `require freeze_count max 0`),
marks every number it chose, and stops for your OK. The numbers in a study always come from
scores, never from the agent.

## 3. Tune the TurtleBot3 sample

The sample is a TurtleBot3 Waffle driving the Nav2 sandbox world in Gazebo, with AMCL for
localisation and Nav2's DWB controller. Nothing from Nav2, Gazebo or TurtleBot3 is copied
into this repository: the images install them from the ROS apt repository and generate the
world and robot variants while building.

### What you need

- Linux with Docker, root, and a **source checkout** (`setup-sample` builds from
  `docker/nav-sim`; it is not in the PyPI package).
- About 4 CPUs and 4 GiB of memory free. A trial takes about half a minute of wall time per
  route at a real-time factor of 1 and uses about 700 MiB.
- gVisor `runsc`: the driver container always runs under it, and so does the simulator on
  amd64.

### Set it up

```sh
uv run python -m bagel_mcp.nav setup-sample --tb3 --dir ~/nav-study
```

This builds both images for **this host's architecture**, pushes them only to a throwaway
registry on `127.0.0.1:5017` (started if nothing answers; nothing goes to a public registry,
and the sample images are not published anywhere), writes `profile.json` and copies of the
study files into `~/nav-study`, and draws a held-out set of routes on the map, outside the
folder. Try it without building anything:

```sh offline
python -m bagel_mcp.nav setup-sample --tb3 --dir ~/nav-study --dry-run
```

`setup-sample` then **prints two root steps and does not run them**:

```sh
# a loop-mounted ext4 scratch no larger than the profile's scratch_max_bytes (2 GiB for the sample)
sudo truncate -s 2G /var/lib/bagel-trial-scratch.img && sudo mkfs.ext4 -q -F /var/lib/bagel-trial-scratch.img
sudo mkdir -p /mnt/bagel-trial-scratch && sudo mount -o loop /var/lib/bagel-trial-scratch.img /mnt/bagel-trial-scratch
# gVisor: install runsc (https://gvisor.dev/docs/user_guide/install/), then
sudo runsc install -- --platform=systrap && sudo systemctl restart docker
```

The runner refuses a scratch bigger than the profile allows. Then run the `tune` command it
printed, as root (the runner drives the container engine as root):

```sh
sudo env "PATH=$PATH" python -m bagel_mcp.nav tune --study ~/nav-study/study ...   # as printed
```

and read `~/nav-study/study/report.md` ([how](#5-reading-reportmd)). The study that ships
tries three top speeds on two routes and takes about twenty trials.

### A fast first run: the toy simulator

`setup-sample --toy` builds the toy simulator (a seeded unicycle with a pure-pursuit
controller; three knobs; a trial takes seconds, not minutes). It is for trying the loop and
the files, not a model of any robot. It needs the same two root steps and a 512 MiB scratch.
On a clean Linux box with Docker and `runsc` installed the toy study finishes in minutes,
and the TurtleBot3 one can be started straight after.

### Things that will surprise you on the TurtleBot3 sample

- **arm64 runs the simulator under `runc`, not `runsc`.** On GitHub's 4-vCPU arm64 runners
  under gVisor the baseline missed its goal at a real-time factor near 0.5 and the lidar
  published at 2.7 to 3.2 Hz of sim time. On arm64, `setup-sample` writes
  `runtimes.operator_sut: runc` into the profile and the simulator (an image we build) runs
  under `runc`; the driver stays under `runsc`. The rest of the isolation is the same. On
  amd64 both run under `runsc`.
- **On amd64 under `runsc`, expect to lose a few trials to actuation lag.** In one nightly
  run, 5 of 20 trials ended against a wall or pillar with parameters that passed in the trials
  around them: the robot kept moving on velocity commands up to 2 s old, which points at
  contention in the sandbox, not at the candidate. A trial that ends in contact scores as a
  missed goal, and `repeats: worst` lets it sink a finalist.
- **Goal tolerance against the scorer's 0.25 m.** The controller stops on where it *believes*
  it is; the scorer judges the *true* pose against 0.25 m. The sample's baseline uses a goal
  checker of 0.15 m for that reason (at 0.25 m, true misses landed at 0.20 to 0.24 m and
  some arrivals scored as `believed_success`). The `xy_goal_tolerance` knob is allowed up to
  0.5 m; anything near or above 0.25 m will be scored as misses.
- **`localizer_start_s` is 5 s.** AMCL stamps `map` to `odom` ahead by its transform
  tolerance, and the first transform has landed up to 4 s into a recording.
- Gazebo's lidar renders in software under the isolation (Mesa llvmpipe); Fast DDS keeps its
  default transports; the image sets `GZ_PARTITION` (otherwise the simulator's processes never
  find each other under the runner's sandbox user).

### Not run, and open

- The sample has not been run on a small arm64 board (Raspberry Pi or Jetson class): only
  GitHub's 4-vCPU arm64 runners, and Apple-silicon Docker Desktop under `runc` only.
- `runsc` is Linux only. Every number from it in this repository comes from CI.
- A study over the sample *with* a held-out set has been run in CI (section 4); the
  three-candidate acceptance study runs without one.
- Whether to publish the sample images is open; today you build them.

## 4. Starting from a poor configuration: `timid_start`

The shipped study (`examples/nav_tuning`) starts from a reasonable baseline and, as it
happens, keeps it. To see the loop move something, `examples/nav_tuning/timid_start` starts
from a deliberately timid controller: top speed 0.10 m/s (the Waffle's is 0.26), top turn
rate 0.4 rad/s, forward acceleration 0.3 m/s². Everything else in its `nav2_params.yaml` is
the sample's. The space lets three knobs move (`max_vel_x` 0.10 to 0.40, `max_vel_theta`
0.4 to 1.5, `acc_lim_x` 0.3 to 3.0), the objective is the shipped one (every goal reached,
then fast, on the plan, well localised), and the routes are the same two.

The simulator image carries the baseline the study starts from, so a study with its own
params is built with its own folder:

```sh
uv run python -m bagel_mcp.nav setup-sample --tb3 --dir ~/nav-timid --study examples/nav_tuning/timid_start
```

RESULTS_PLACEHOLDER

## 5. Reading `report.md`

```
# Navigation tuning study <id>

**Decision:** accepted: on held-out scenarios the objective went from 1.9 to 1.2   (or "kept: ...")

Best candidate on the dev scenarios: `c0004` {"max_vel_x": 0.31, ...}
Held out (4 scenarios x 3 repeats, rounded to 0.05): baseline 1.9, best 1.2.

| candidate | knobs | explore | feasible | finalist |
```

- **Decision** comes first. *accepted* means the best candidate beat the baseline on the
  held-out routes by more than 5% of the baseline's value **and** by more than the
  baseline's own spread across repeats. *kept: no reliable improvement* means it did not,
  and the report still lists the best dev candidate with its numbers. *kept: the baseline
  is still best on the dev scenarios* means nothing beat c0000 before the held-out routes
  were used. *kept: not validated on held-out scenarios* means the study ran with
  `--no-holdout`; such a study is never accepted.
- The table has one row per candidate: its knobs, its objective on the explore pass (one
  repeat), whether it met every requirement, and its finalist objective (repeats, worst of
  them). Lower objective is better; `-` means it was not run or not scored.
- *Recordings to open* lists the baseline's and the best candidate's finalist recordings:
  open them in a viewer (see [Rerun](./rerun.md) or [Lichtblick](./lichtblick.md)).
- Only on *accepted* are `best_params.yaml` (the baseline with the winning values patched
  in; comments are lost) and `best.diff` (exactly the values that changed) written. Nothing
  is written outside the study folder. `python -m bagel_mcp.nav show <study>` prints the
  table again from `attempts.jsonl`, the ledger with one line per trial.
- Held-out numbers are rounded to 0.05 and counted, never routes: the study folder holds
  no coordinates of the held-out routes.

## 6. The held-out set

A search that has seen only its own routes learns those routes. The held-out routes are
drawn on the world's map from a private seed, rejected if they are within 1 m of any
development start or goal, kept in `$BAGEL_NAV_HOLDOUT_DIR` (default
`~/.bagel-eval/nav-holdout/<set>/`), and run only after the best candidate is chosen, in a
runner root inside that store. A set allows **three evaluations** across all studies; make a
new one when it is spent:

```sh offline
BAGEL_NAV_HOLDOUT_DIR=./holdout python -m bagel_mcp.nav holdout new --world tb3_sandbox --count 4 --bounds=-2,-2,2,2 --dev examples/nav_tuning/scenarios.dev.yaml
```

The caveat, plainly: the store belongs to the same OS user that runs the loop, so "kept out
of the loop" is a convention on a developer machine. A grid or random search is code and
cannot look; before an *agent* is allowed to propose candidates, move the store under
another OS user or deny it in the agent's permissions. Rounding and the evaluation budget
reduce overfitting to the held-out routes; they do not remove it.

## 7. Your own robot's parameters

What works today:

1. **Score your recordings** (section 1). No simulator is needed.
2. **Write a space and an objective for your params file.** `params_file` is the baseline;
   each knob names the dotted path to one existing value in it (a path that matches nothing,
   or more than one value, is refused before anything runs) and a range. The agent
   capability above helps draft both.
3. **Run it against a simulator image that speaks Bagel's protocol.** `docker/nav-sim/README.md`
   describes the driver and the shim the simulator exposes; the TurtleBot3 and toy images are
   the two worked examples, and a study's knobs must exist, with the same paths and types, in
   the image's catalogue. Generating that layer from a space file for your own robot is not
   built yet.

What does not exist yet: tuning against a real robot, parallel trials, and the model-based
searchers (random and grid are what ships).
