# Bagel for agents

Instructions for AI agents asked to set up, use, or develop Bagel.

## Set up Bagel for a user

Two paths. The data decides:

- **No Docker (pip / uvx)** for recorded data: ROS 1 `.bag` and ROS 2 `.db3` /
  `.mcap` bags (the `ros` extra, pure Python), flight logs (PX4, ArduPilot,
  Betaflight), CAN / MDF4, CSV / JSON / Parquet, and ROS text logs. Needs [uv](https://docs.astral.sh/uv/) on PATH; the MCP client
  launches the server over stdio, so nothing runs in the background. Claude
  Code: `claude mcp add bagel -- uvx bagel-mcp --transport stdio`. Other
  clients: `{"command": "uvx", "args": ["bagel-mcp", "--transport", "stdio"]}`.
  Add format extras with `uvx --from "bagel-mcp[ros,px4]" bagel-mcp
  --transport stdio` (`ros`, `px4`, `ardupilot`, `betaflight`, `automotive`,
  `iot`, `viz`, `upload`, `cloudini`, `tactile`; MCAP and CSV need none). Live rosbridge
  or a fleet/edge deployment needs the Docker path; without the `ros` extra a
  `.db3` or `.bag` file gets an error naming the extra and the image.
- **Docker** for everything else, and for every ROS distro-specific setup:

1. Requires Docker. Pick the service matching their stack (see the table in
   README Quickstart): `ros2-kilted`, `ros2-jazzy`, `ros2-jazzy-jev`, `ros2-jazzy-tactile`, `ros2-iron`, `ros2-humble`,
   `ros1-noetic`, `ros1-noetic-cv`, `px4`, `ardupilot`, `betaflight`, or `iot`.
2. Start it: `docker compose run --service-ports <service>` and wait for
   `Uvicorn running on http://0.0.0.0:8000`.
   - Port 8000 taken? `MCP_SERVER_PORT=8100 docker compose run --service-ports
     <service>` and use 8100 below.
3. Connect the MCP client to `http://localhost:8000/sse` (SSE transport).
   Claude Code: `claude mcp add --transport sse bagel http://localhost:8000/sse`
4. Verify with a smoke test on bundled data:
   "Summarize the metadata of the ROS2 bag ./data/sample/ros2/mcap".
5. To analyze the user's own files, mount them: uncomment `volumes` under the
   chosen service in `compose.yaml` before starting.

## Use Bagel well

- Answers come from DuckDB SQL over real messages. Do not do the math yourself;
  ask Bagel and show the user the generated query.
- Call `describe_data_source` first, and `describe_topic` before writing predicates
  (field paths and units vary by source).
- Reduction etiquette: `preview_pipeline` first, report detected events and
  kept seconds, get user confirmation, then `run_pipeline`.
- Output artifacts are written under the artifacts directory; tools return the
  paths.
- Anomaly detection (beta): `bagel_mcp.pipeline.gates.anomaly` + `snippet.mcap` +
  `write_annotations` + an `upload.*` task keeps only anomalous slices with a JSON
  label. Calibrate with `preview_anomalies` first (rates and errors as `signals`,
  never positions or orientations); the `compose/anomaly_pipeline` capability walks
  the steps. Needs `TYPESAFE_API_KEY`; see `doc/runbooks/anomaly_detection.md`.
- Navigation (Nav2 and similar): `score_navigation` scores a recording (goals reached, time,
  path deviation, freezes, localisation error); each score says `ok`, `degraded` or
  `unavailable`, never zero for a score it could not compute. Tuning a robot's params
  against a simulator is `python -m bagel_mcp.nav` (`score`, `setup-sample`, `tune`, `show`,
  `holdout new`); it needs Docker, gVisor and root for two steps that `setup-sample` prints
  and does not run. To draft an objective from plain English use the `compose/nav_objective`
  capability. Report a study's decision sentence as it is: "kept" means no reliable
  improvement. See `doc/runbooks/navigation_tuning.md`.

## Develop on Bagel

- ROS bag files go through one interface, `bagel_mcp.bags`, with two backends:
  the pure-Python `rosbags` library (the `ros` extra; the default everywhere,
  images included) and the native `rosbag` / `rosbag2_py` stack of the images
  (`BAG_BACKEND=native`). `test/pipeline/integration/test_bag_backend_parity.py`
  holds the two to the same topics, counts, timestamps, bytes and decoded values
  inside the ROS images; keep both backends when touching bag I/O.
- The code is the `bagel_mcp` package (PyPI distribution `bagel-mcp`; the
  `bagel` name belongs to an unrelated project). `uv sync` installs it
  editable, so `uv run bagel-mcp` starts the server and
  `uv run bagel-run <pipeline.yaml>` runs a pipeline. Pipeline configs name
  tasks and gates by import path (`bagel_mcp.pipeline.tasks...`); the pre-2.5
  `src.` spelling still loads, with a deprecation warning.
- Runtime-independent tests run on the host: `uv sync` then
  `uv run pytest test/*.py test/pipeline test/sink` (full list in
  `.github/workflows/test.yaml`, job `host-tests`).
- Service-bound tests run inside the images:
  `docker compose build <service> --build-arg DEV_MODE=true` then
  `docker compose run --rm <service> uv run pytest ./test`.
- Every test file must be reachable by CI: `test/test_ci_reachability.py`
  fails the build otherwise (add new paths to `host-tests` or a Dockerfile).
- Navigation commands (`python -m bagel_mcp.nav ...`) and the simulator images live in
  `bagel_mcp/nav` and `docker/nav-sim`. Tests under `test/nav` run on the host; the ones that
  build the images (`test_nav_toy_engine.py`, `test_nav_tb3_engine.py`) are opt-in and run in
  CI (`trial-isolation`, and the nightly `nav-sim` workflow, which can also run one example
  study on request). Command blocks in the runbook marked `sh offline` are run by
  `test/nav/test_nav_runbook.py`.
- Lint: `uv run ruff check` and `uv run ruff format` before committing.
- Boundary rule: Bagel never names a specific fleet product; say "fleet
  broker" / "fleet service". `scripts/check_boundary.sh` enforces it in CI.
- Versioning: image tags and `server.json` follow `pyproject.toml`; published
  semver image tags are immutable (bump the version instead of retagging).
  This makes a bump MANDATORY whenever a change alters what an image *is* —
  its contents or its platforms — not just when the Python code changes:
  `publish.yaml` skips any semver tag that already exists, so without a bump
  the rebuilt image never reaches the tag `server.json` pins and the MCP
  registry keeps serving the old one. (This is exactly what nearly sank the
  arm64 rollout: 2.4.0 was already published amd64-only, so the multi-arch
  manifest would have been skipped until 2.4.1.)
  Integration branches that publish no images (for example
  feat/fleet-delivery-dec9; publish.yaml runs only on main) do not bump per
  PR. The PR that merges the branch into main bumps once, above main's
  current version, and syncs image tags and server.json.
- `ros2-kilted` publishes as a multi-arch (amd64 + arm64) manifest via the
  dedicated `kilted-amd64` / `publish-arm64` / `merge-manifests` jobs; the
  other services are amd64-only from the `docker` matrix. Those three jobs are
  the only place `ros2-kilted`'s user-facing tags are created — the per-arch
  legs push run-scoped staging tags and nothing else. When setting a user up on
  an arm64 host, steer them to `ros2-kilted`: the amd64-only services need
  emulation, which Docker Desktop provides but plain Docker Engine on arm64
  Linux (Raspberry Pi, Jetson, Graviton) does not — there they fail outright
  with `exec format error` until `docker run --privileged --rm
  tonistiigi/binfmt --install amd64` has been run.
