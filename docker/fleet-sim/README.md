# Simulated fleet robots

Each live robot is one compose project of three services:

| Service | Image | What it does |
|---|---|---|
| `sim` | `docker/fleet-sim/Dockerfile` | The TurtleBot3 sample from `docker/nav-sim/tb3` (Gazebo Harmonic headless, Nav2 with AMCL, the same baseline params), patrolling between four waypoints without end (`live_robot.py`), recording MCAP, with rosbridge on port 9090. |
| `bagel` | `docker/Dockerfile.ros2` (jazzy), built from this tree | Real Bagel: subscribes to the robot's rosbridge (`bagel/startup.yaml`), streams `/odom` and a collision-stop event once paired, and reads the recordings (mounted read-only at `/home/ubuntu/data/recordings`). |
| `volume-init` | the Bagel image, as root, once | Gives the Bagel volumes to uid 1000 and creates the identity directory, mode 0700. |

Both images are built for `linux/amd64` by default; the published `ros2-jazzy` Bagel image
exists for amd64 only. `FLEET_SIM_PLATFORM=linux/arm64` builds both natively on an arm64
host instead.

## Start robots

```bash
docker/fleet-sim/fleet.sh build                     # once
FLEET_ENROLL_URL=https://fleet.example.com docker/fleet-sim/fleet.sh up 10   # robots 1-10
docker/fleet-sim/fleet.sh up 5 11                   # robots 11-15
docker/fleet-sim/fleet.sh ps
docker/fleet-sim/fleet.sh code 3                    # robot 3's pairing code
docker/fleet-sim/fleet.sh down 15                   # stop robots 1-15, keep their volumes
```

Robot N is compose project `tb3fleet-NNN`, named `sim-tb3-NNN`, seeded with N (its start
waypoint and goal order), with its MCP endpoint on `127.0.0.1:8100+N`. Starts are
`FLEET_SIM_STAGGER_S` seconds apart (default 20): the fleet service admits about five
pairing starts per minute per address, and each simulator's startup is CPU-heavy.

## Pairing and identity

Bagel runs device-code pairing (method A): `FLEET_PAIRING_DEVICE_ENABLED` (default `true`;
set it to `false` in the environment to hold pairing off),
`FLEET_ENROLL_URL` from the environment, `FLEET_IDENTITY_DIRECTORY=/home/ubuntu/.bagel/identity`.
The code is shown by `python -m bagel_mcp.sink.publish.pairing_device --show`
(`fleet.sh code N` runs it in the robot's Bagel container); it is also logged as a WARNING
banner. The robot's name is the Bagel container's hostname, which pairing sends in its
discovery. Without `FLEET_ENROLL_URL` the pairing worker logs a warning and does nothing.

Identity, delivery and capture state live in the volume `tb3fleet-NNN_state`; the fleet
spool in `tb3fleet-NNN_cache`. Both survive `down`/`up` and image rebuilds, so a paired
robot stays paired. `docker compose -p tb3fleet-NNN -f docker/fleet-sim/compose.yaml down -v`
deletes them: the robot then has to pair again.

## Recordings

The recorder writes on sim time into the volume `tb3fleet-NNN_recordings`, one folder per
start, `/recordings/<robot>-<UTC start>/`, split into segments of `FLEET_SIM_SEGMENT_S`
seconds (default 300). Closed segments are renamed `<folder>_<nnnnn>.mcap` (five digits,
so names sort in recording order) and rosbag2's `metadata.yaml` is removed when the
recorder stops; each segment is a self-contained MCAP. Recording without end is about
17 GB per robot per day, so the oldest segments are deleted while the robot's recordings
exceed `FLEET_SIM_RECORD_MAX_BYTES` (default 4 GiB, about five and a half hours); the
segment being written is never deleted.

Topics: those the TurtleBot3 sample records (`TOPICS` in `docker/nav-sim/tb3/run_sample.py`)
plus two of the robot's own, both `std_msgs/msg/String` holding one JSON object:

- `/fleet_sim/source` (`bagel.fleet_sim.source.v1`), once a sim second: `mode` ("live"),
  `robot`, `session` (the recording folder), `source_recording` and `loop` (null on a live
  robot), and `utc_ns` with `sim_ns` read together, so every segment holds paired UTC and
  sim-time anchors.
- `/fleet_sim/nav_event` (`bagel.fleet_sim.nav_event.v1`): `event` "accepted" for each
  accepted goal and exactly one `event` "terminal" for every goal sent, with `result`
  succeeded, aborted, canceled (after 120 sim seconds) or rejected. Both carry `goal_id`
  (the action goal UUID, 32 hex), `robot`, `session`, `waypoint`, `goal` [x, y, yaw],
  `sim_ns` and `utc_ns`; terminal events add `sim_started_ns`.

## Replay robots

A replay robot plays recorded MCAP (one file, or a folder such as a live robot's
recording folder, in name order) through rosbridge in a loop, with real Bagel as a fleet
robot of its own (`compose.replay.yaml`, `replay_robot.py`). It records nothing.

```bash
docker/fleet-sim/fleet.sh replay 2 /path/to/sim-tb3-001-20261222T090507Z   # replays 1-2
docker/fleet-sim/fleet.sh replay-code 1
docker/fleet-sim/fleet.sh replay-down 2
```

Replay robot N is project `tb3replay-NNN` with its MCP endpoint on `127.0.0.1:8500+N`. It
is labelled replay everywhere it speaks:

- its name is `replay-tb3-NNN` (`replay_robot.py` refuses a name without the `replay-`
  prefix), which its Bagel reports as the hostname when it pairs, with
  `BAGEL_BUILD_ID=fleet-sim-replay` as the build id;
- it publishes its own `/fleet_sim/source` with `mode` "replay", `source_recording` (the
  file being played, relative to the replay folder, or a single file's own name, which
  `fleet.sh` passes as `FLEET_SIM_REPLAY_NAME`), `loop` (from 1) and paired `utc_ns`
  and `sim_ns` (the replayed clock), once a wall second;
- the recorded `/fleet_sim/source` and `/fleet_sim/nav_event` are remapped to
  `/fleet_sim/recorded/source` and `/fleet_sim/recorded/nav_event`, so the live robot's
  labels never appear on the replay's own topics;
- its Bagel streams `/fleet_sim/source` (the `data` field, every 5 s) next to `/odom`, and
  its event is named `replay_collision_stop` (`bagel/startup.replay.yaml`).

Everything else is played as recorded: message bodies, including the stamps inside
`/rosout` and the recorded `/clock`, are the original ones. The same goal appears in every
loop; (`source_recording`, `loop`, `goal_id`) tells them apart.

## Limits

- Bagel subscribes to rosbridge once, at boot; compose starts it only when the simulator is
  healthy. If a robot's `sim` container restarts, restart its `bagel` too
  (`docker compose -p tb3fleet-NNN -f docker/fleet-sim/compose.yaml restart bagel`).
- One TurtleBot3 trial uses about 300 threads and 700 MiB (`docker/nav-sim/README.md`);
  how many live robots a host keeps at a real-time factor near 1 has not been measured.

## Checks

`test/test_fleet_sim_live.py` (host tests) covers the recording cap, segment names, the
robot's messages, the compose wiring, the startup manifest and `fleet.sh`.
`e2e_live.sh`, run by the `fleet-sim` workflow on amd64, builds both images, runs one
robot (project `tb3fleet-e2e`, no enroll URL), and checks that segments rotate under a
small cap, that the identity volume survives `down` and `up`, and that Bagel reads the
recordings and decodes the robot's messages over MCP. It then replays one closed segment
(project `tb3replay-e2e`) and checks the replay's labels: its own and the recorded source
topic, its Bagel's hostname and build id, the topics Bagel sees through rosbridge, and
that Bagel describes the replayed file. `test/test_fleet_sim_replay.py` covers the replay's
naming rule, file order, remaps, compose wiring, manifest and `fleet.sh replay`.
