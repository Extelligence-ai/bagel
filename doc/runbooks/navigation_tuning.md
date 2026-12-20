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
finalists    the best few again, several repeats on new seeds (3 by default; the TurtleBot3 sample's
             printed command uses 5, see section 3)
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
  finalist. That is the point, and it is also how a flaky simulator hurts: see the runtime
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
- gVisor `runsc`: the driver container always runs under it. The TurtleBot3 simulator runs
  under `runc`, on every architecture (see below).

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
tries three top speeds on two routes (twenty trials with five repeats).

### A fast first run: the toy simulator

`setup-sample --toy` builds the toy simulator (a seeded unicycle with a pure-pursuit
controller; three knobs; a trial takes seconds, not minutes). It is for trying the loop and
the files, not a model of any robot. It needs the same two root steps and a 512 MiB scratch.
On a clean Linux box with Docker and `runsc` installed the toy study finishes in minutes,
and the TurtleBot3 one can be started straight after.

### Things that will surprise you on the TurtleBot3 sample

- **The simulator runs under `runc`, not `runsc`, on amd64 and arm64 alike; the driver stays
  under `runsc`.** On GitHub's 4-vCPU runners the stock stack did not keep real time under
  gVisor: on amd64, 0 of 10 check trials reached the goal (real-time factor 0.58 to 0.87); on
  arm64 the real-time factor was about 0.5. The cause is CPU starvation of the host (it ran
  96 to 97% busy with 15 to 16 runnable tasks on 4 vCPUs), not the container's quota, and the
  robot then acted on velocity commands up to 2 s old. Under `runc` the same trial reached the
  goal 10 of 10 times at a real-time factor of 1.00. One earlier amd64 pass under `runsc` was
  not repeatable. `setup-sample` writes `runtimes.operator_sut: runc` into the profile; the
  rest of the isolation is the same. A bigger machine may well keep real time under `runsc`;
  that has not been tried.
- **Finalists repeat 5 times, not 3.** Under `runc` on amd64 the same-seed spread was 0.5 to
  11% over five runs, past the 10% bar once. The `tune` command `setup-sample` prints carries
  `--repeats 5`.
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

### What it did when run for real

Random search (seed 0), six candidates, two finalists with three repeats, a held-out set of
four routes, in the `nav-sim` workflow on GitHub's 4-vCPU runners. Lower objective is better.

**arm64 (simulator under `runc`).** Two full runs, same command, same candidates:

| | run 1 (before the held-out fix) | run 2 (with it) |
| --- | --- | --- |
| Baseline objective, finalists | 2.198 | 2.145 |
| Best on the dev routes | `c0004`: 1.467 | `c0006`: 1.471 |
| Time to goal, through-the-pillars | 53.8 s to 15.0 s | 56.3 s to 25.0 s |
| Time to goal, south-to-east | 35.7 s to 12.8 s | 35.6 s to 19.5 s |
| Best knobs | `max_vel_x` 0.275, `max_vel_theta` 1.40, `acc_lim_x` 1.66 | `max_vel_x` 0.175, `max_vel_theta` 1.40, `acc_lim_x` 2.95 |
| Held-out validation | not possible: the baseline missed a held-out goal and the comparison then had no value for it (fixed since) | the baseline missed a requirement; **so did the best candidate** on at least one of its twelve held-out trials |
| Decision | `kept: no reliable improvement` | `kept: no reliable improvement` |

Plainly: **on the routes it searched, the loop found settings between 1.8 and 3.6 times
faster than the timid start, every time. In neither run did a candidate pass the held-out check, so nothing
was accepted and no `best_params.yaml` was written.** In run 1 the check could not run (a
defect, since fixed); in run 2 it ran and refused: the chosen candidate was a slow one
(0.175 m/s) and the held-out routes are longer than the dev routes, so at least one of its
trials did not reach its goal inside the 90 s limit. That is the held-out check doing its
job, and also a reminder that the dev routes are short. In a separate single-trial check
(not a study), `c0004` reached all four held-out routes in 17 to 21 s while the timid
baseline needed 51 to 82 s on three of them and never reached the fourth. The two runs picked
different finalists from the same candidate list because the explore pass is one repeat
and a run is not bit-for-bit repeatable.

A milder start (0.18 m/s, 0.8 rad/s, 1.0 m/s², chosen before any result) was tried too, and
the loop kept it: no candidate beat the baseline on the dev routes (1.52 against 1.54 for the
best). The objective penalises path deviation and localisation error as well as time, and
a modest speed is where it is happiest. That start is not in the repository.

**x86_64 (`runsc`): not achieved.** No study could start. With the timid baseline the study refused ("the baseline cannot
produce what the objective needs"): neither dev route was reached (recoveries and a
collision stop). Thirty single trials under `runsc` on the same image (two runs; dev routes, and in the
first also held-out routes) reached no goal at all, across nine different settings: the timid
start, a mild start (0.18 m/s), 0.15 and 0.20 m/s, the best candidates of the arm64 runs, and
**the sample's own baseline values (0.26 m/s, 1.0 rad/s, 2.5 m/s²), twice**. A control run of the unmodified sample's acceptance check on the same
day gave the same answer: the baseline reached 0 of 2 goals, at real-time factors of 0.75
and 0.68, where the run that first passed the table had 0.96 and 1.01. So the failure is
not the timid values: under `runsc` on amd64 the simulator was too slow and too erratic on
those runners to drive a robot, whatever its parameters. Nothing was learned about the loop
on amd64, and the numbers above are all arm64 under `runc`. Do not read the arm64 results
as a statement about gVisor.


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

Known limits worth knowing before you rely on it:

- A study refuses to start if its baseline cannot produce a score the objective needs. A
  baseline that never reaches a goal on a dev route has no `time_to_goal_s`, so the study
  stops with "the baseline cannot produce what the objective needs". A robot that is stuck is
  the natural starting point, and this is an open design question; today, first change the
  baseline until it reaches its goals, or drop `time_to_goal_s` from the objective.
- The held-out routes inherit the dev routes' time limit (90 s in the sample). A slow
  candidate that is fine on short dev routes can run out of time on a long held-out one.

What does not exist yet: tuning against a real robot, parallel trials, and the model-based
searchers (random and grid are what ships).
