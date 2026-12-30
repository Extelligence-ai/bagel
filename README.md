<p align="center">
  <img src="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/bagel_logo_light_mode.png" width="560">
</p>

<p align="center">
  <strong>Bits to atoms.<br>Atoms to bits.</strong>
</p>

<p align="center">
  <em>If you still have a script called <code>parse_bag_final_v7.py</code>, we need to talk.</em>
</p>

<h1 align="center">
  <a href="https://github.com/Extelligence-ai/bagel/blob/main/LICENSE">
    <img src="https://img.shields.io/badge/License-Apache%202.0-blue?style=flat-square">
  </a>
  <a href="https://pypi.org/project/bagel-mcp/">
    <img src="https://img.shields.io/pypi/v/bagel-mcp?label=PyPI&style=flat-square">
  </a>
  <a href="https://pypi.org/project/bagel-mcp/">
    <img src="https://img.shields.io/badge/python-3.10%E2%80%933.12-blue?style=flat-square">
  </a>
  <a href="https://github.com/Extelligence-ai/bagel/actions/workflows/test.yaml">
    <img src="https://img.shields.io/github/actions/workflow/status/Extelligence-ai/bagel/test.yaml?event=pull_request&label=tests&style=flat-square">
  </a>
  <a href="https://github.com/Extelligence-ai/bagel/actions/workflows/publish.yaml">
    <img src="https://img.shields.io/github/actions/workflow/status/Extelligence-ai/bagel/publish.yaml?branch=main&label=publish&style=flat-square">
  </a>
  <a href="https://discord.gg/QJDwuDGJsH">
    <img src="https://img.shields.io/discord/1392632504908906506?label=Discord&style=flat-square">
  </a>
</h1>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/hero_dark_mode.png">
    <img src="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/hero_light_mode.png" width="100%">
  </picture>
</p>

Bagel by Extelligence lets you ask questions about robotics, drone, and IoT data in plain English.
Every calculation over your message data is DuckDB SQL, not model guesswork, and
Bagel shows you the query so you can audit it.

> Is my IMU sensor overheating?

Bagel also has an intelligent edge data reduction pipeline: describe an event and
Bagel runs the detection on the robot, keeping the windows that matter and dropping
the rest. An MCP server puts all of it in your LLM's hands: Claude Code, Gemini,
Cursor, or a fully local model.

Bagel was the first MCP server to ship a real analysis toolkit for robotics data,
and it keeps the LLM where it belongs: in front of your logs, never in your robot's
control loop.

## 📦 Install

Bagel is on PyPI as [`bagel-mcp`](https://pypi.org/project/bagel-mcp/). No Docker
and no ROS install needed for recorded data.

**Claude Code** (needs [uv](https://docs.astral.sh/uv/getting-started/installation/)):

```bash
uvx --from "bagel-mcp[ros]" bagel-mcp --help
claude mcp add bagel -- uvx --from "bagel-mcp[ros]" bagel-mcp --transport stdio
```

The first line downloads and caches Bagel once (about 1 GB, 30 seconds or
more). Without it, the first launch can outlast Claude Code's 30-second MCP
connection timeout and the server shows as failed until the next session.

**pip**, into any Python 3.10 to 3.12 environment:

```bash
pip install "bagel-mcp[ros]"
```

Then point your MCP client at the `bagel-mcp` command it installed (setup for
Claude Desktop, Cursor and Codex is in the [Quickstart](#%EF%B8%8F-quickstart);
Claude Desktop has [its own runbook](./doc/runbooks/setup/claude_desktop.md)).
Open your agent and ask:

> Summarize the bag "~/logs/run_42.mcap".

The `ros` extra reads ROS 1 and ROS 2 bags. Flight logs, CAN / MDF4, live MQTT
and the rest are [extras too](#-install-with-uvx-or-pip-no-docker). Live ROS
robots (rosbridge) and fleet/edge pipelines run in [Docker](#-run-with-docker-live-robots-fleet-and-edge-distro-specific-ros).

### 🥯 Key Features

- **Ask in plain language**: No deep domain expertise needed.
- **Transparent calculations**: Deterministic SQL queries. No black-box LLM math.
- **Natural-language pipelines**: "Keep 10s around every hard brake, drop the rest":
  one sentence becomes an auditable [pipeline](./doc/runbooks/pipelines.md): previewed
  before a byte is written, then run once, across a fleet, or standing at the edge.
- **Broad LLM support**: Claude Code, Gemini, Cursor, Codex, Grok Build, Grok Bot, and more.
- **Installs your way**: `pip` / `uvx` for recorded data, Docker images for live robots and the edge.
- **Extensible capabilities**: Bagel can learn [new tricks](#-teach-bagel-a-new-trick).
- **Fleet streaming (beta)**: publish live channels, events, and heartbeats from the
  edge to your own fleet broker ([runbook](./doc/runbooks/fleet_streaming.md)). On in
  the `iot` and ROS 2 images; opt out at build time with `BAGEL_FLEET=false`, or at
  runtime with `FLEET_ENABLED=0`.
- **Wide format coverage**: Missing your data format? [Open a ticket](https://github.com/Extelligence-ai/bagel/issues).

## 🥯 Try it in 60 seconds

No MCP client, no LLM, no config: run the same deterministic checks against a
bundled sample log and get a robot-health report card straight to your
terminal.

```bash
docker run -it --rm ghcr.io/extelligence-ai/bagel/px4:latest demo
```

```
sample.ulg - 41.5s, 2018 messages, 77 topics

Power      ⚠️  min 21.07V, largest drop 2.37V at ~t=+4.8s, end 23.45V (battery_status_0)
IMU        ✅  accel_z stddev 1.6x the log baseline at ~t=+36.8s (sensor_combined_0)
GPS        —  skipped: no GPS topic
Data gaps  ✅  no gap > 1.05x median interval (checked battery_status_0, sensor_combined_0)
...
```

The ROS2 images (`ros2-kilted`, `ros2-jazzy`, `ros2-iron`, `ros2-humble`) run
`demo` the same way, against a lighter bundled sample (`px4` is the one that
ships with a flight log rich enough to show every check). Point it at your
own log with `demo /path/to/log` (mount it with `-v` first), or keep reading
for the full MCP setup below.

## ⚡️ Quickstart

Two ways to run Bagel. Pick by data:

| You have | Run Bagel with |
| --- | --- |
| Recorded data: ROS 1 `.bag` and ROS 2 `.db3` / `.mcap` bags, flight logs (PX4, ArduPilot, Betaflight), CAN / MDF4, CSV / JSON / Parquet, ROS text logs; live MQTT robots | **`uvx` or `pip`**, below: no Docker, no ROS install |
| Live ROS robots (rosbridge), fleet and edge deployments | **Docker**, further down: the images carry the ROS stacks and the standing-pipeline runtime |

### 🐍 Install with uvx or pip (no Docker)

Your MCP client launches the server itself over stdio, so there is nothing to
start or keep running. Pick `uvx` (nothing to manage: it fetches and caches
Bagel on first use) or `pip` (a normal install you control).

**With uvx.** Install [uv](https://docs.astral.sh/uv/getting-started/installation/)
(`curl -LsSf https://astral.sh/uv/install.sh | sh` on macOS and Linux), then:

Claude Code:

```bash
claude mcp add bagel -- uvx --from "bagel-mcp[ros]" bagel-mcp --transport stdio
```

Any client that takes a JSON MCP config (Claude Desktop, Cursor, Codex, ...):

```json
{
  "mcpServers": {
    "bagel": {
      "command": "uvx",
      "args": ["--from", "bagel-mcp[ros]", "bagel-mcp", "--transport", "stdio"]
    }
  }
}
```

**With pip.** Python 3.10 to 3.12; a virtual environment keeps it tidy:

```bash
python3 -m venv ~/.bagel-venv
~/.bagel-venv/bin/pip install "bagel-mcp[ros]"
claude mcp add bagel -- ~/.bagel-venv/bin/bagel-mcp --transport stdio
```

For a JSON config, use the full path as the command:
`"command": "/Users/you/.bagel-venv/bin/bagel-mcp", "args": ["--transport", "stdio"]`.

**Apple Silicon Macs:** use an ARM Python, not an Intel Python running through
Rosetta. Check with `python3 -c "import platform; print(platform.machine())"`;
it should print `arm64`. If it prints `x86_64`, create a separate native environment:

```bash
uv venv --seed --python cpython-3.12-macos-aarch64-none ~/.bagel-arm-venv
~/.bagel-arm-venv/bin/python -m pip install "bagel-mcp[ros]"
claude mcp add bagel -- ~/.bagel-arm-venv/bin/bagel-mcp --transport stdio
```

This avoids the `cryptography` source build: [upstream removed Intel macOS
support in version 49](https://cryptography.io/en/49.0.0/changelog/).
Fresh installs currently select MCP 1.30.0, whose dependency chain is
`bagel-mcp` → `mcp` → `pyjwt[crypto]` → `cryptography`. This applies to the
base package and `bagel-mcp[ros]`, even without the `upload` extra.
On an Intel Mac, if installation fails while building `cryptography`, use the
Docker path below. Do not downgrade cryptography to restore an old wheel;
its older releases miss security fixes.

Format support comes as extras, so that a PX4 user never downloads the
automotive parsers. List the ones you need, comma-separated:
`uvx --from "bagel-mcp[ros,px4,automotive]" bagel-mcp --transport stdio`, or
`pip install "bagel-mcp[ros,px4,automotive]"`. If you ask about a format whose
extra is missing, Bagel's error names the exact command to add it.

| Extra | Adds |
| --- | --- |
| `ros` | ROS 1 `.bag` and ROS 2 `.db3` bags (reading, and the reduce / snippet writers), in pure Python |
| `px4` | PX4 `.ulg` |
| `ardupilot` | ArduPilot `.bin` |
| `betaflight` | Betaflight `.bbl` / `.bfl` |
| `automotive` | CAN captures (`.blf`, `.asc` + DBC) and ASAM MDF4 |
| `iot` | Live MQTT (incl. Sparkplug B) and InfluxDB sources |
| `viz` | Rerun export |
| `upload` | GCS and Azure Blob upload tasks |
| `cloudini` | Cloudini point-cloud tasks |

MCAP, CSV / JSON / Parquet, ROS text logs, PlotJuggler / Lichtblick / LeRobot
exports and S3 upload need no extra.

PX4 log parsing does not require Git. Git and network access are used only for
optional field descriptions; pass `download_description: false` in the tool's
`args` to skip fetching those descriptions.

To upgrade, repeat the extras you installed with, so their dependencies
update too. `uvx` picks up new releases on its own (force it with
`uvx --refresh --from "bagel-mcp[ros,px4]" bagel-mcp --help`); with pip, run
`pip install -U "bagel-mcp[ros,px4]"`, using your own list of extras.

Then prompt, pointing at your own file:

> Summarize the metadata of the MCAP bag "~/logs/run_42.mcap".

> [!NOTE]
> No ROS installation is needed for bag files: the `ros` extra reads and writes
> them with the pure-Python [rosbags](https://pypi.org/project/rosbags/) library
> (sqlite3 and MCAP storage, zstd / bz2 / lz4 compression, message types from the
> bag itself or from the bundled interface definitions of every distro from Humble
> on). Live ROS topics (rosbridge) and the fleet/edge runtime stay with Docker.

### 🐳 Run with Docker (live robots, fleet and edge, distro-specific ROS)

> [!TIP]
> **Already have Claude Code?** Just paste the link to this repo and tell Claude
> what environment you want:
>
> > Set up https://github.com/Extelligence-ai/bagel for ROS2 Kilted.
>
> Claude will clone the repo, start Docker, and wire up the MCP connection for you.

#### 📋 Prerequisites

Install [Docker Desktop](https://docs.docker.com/get-started/get-docker/) and
[Claude Code](https://docs.claude.com/en/docs/claude-code/quickstart) (or another MCP-enabled LLM).

> [!NOTE]
> **arm64 hosts (Apple Silicon, Raspberry Pi, Jetson, Graviton):** `ros2-kilted`
> — the default service, and the one `server.json` pins — ships as a multi-arch
> image, so Docker pulls a native arm64 build. No extra setup.
>
> The other services are published for **amd64 only**. Docker Desktop emulates
> them automatically, so they run on Apple Silicon (slower, but they work). On
> arm64 **Linux** with plain Docker Engine there is no emulation by default and
> they fail immediately with `exec format error` — install QEMU/binfmt first:
>
> ```bash
> docker run --privileged --rm tonistiigi/binfmt --install amd64
> ```

#### 1. Clone and start Bagel

```bash
git clone https://github.com/Extelligence-ai/bagel.git && cd bagel
docker compose run --service-ports ros2-kilted
```

For enrolled fleet operation, provision persistent state and add
`-f compose.yaml -f compose.fleet.yaml` as described in the
[fleet storage runbook](doc/runbooks/fleet_state_storage.md).

> [!TIP]
> Port 8000 already in use? Set `MCP_SERVER_PORT` to something else, for example
> `MCP_SERVER_PORT=8100 docker compose run --service-ports ros2-kilted`, and use
> that port in step 2.

Pick the service that matches your environment:

| Service           | Use case                |
| ----------------- | ----------------------- |
| `ros2-kilted`     | ROS2 Kilted (latest)    |
| `ros2-jazzy`      | ROS2 Jazzy              |
| `ros2-jazzy-jev`  | ROS2 Jazzy + on-robot decision model (GPU, beta) |
| `ros2-jazzy-tactile` | ROS2 Jazzy + tactile sensors (GelSight Mini, DIGIT) |
| `ros2-iron`       | ROS2 Iron               |
| `ros2-humble`     | ROS2 Humble             |
| `ros1-noetic`     | ROS1 Noetic             |
| `ros1-noetic-cv`  | ROS1 Noetic + CV        |
| `px4`             | PX4 flight logs         |
| `ardupilot`       | ArduPilot flight logs   |
| `betaflight`      | Betaflight flight logs  |
| `iot`             | IoT / MQTT (live)       |

The `-jev` image *(beta)* adds PyTorch for running a decision model on the robot
(`backend: local` in the [anomaly gate](./doc/runbooks/anomaly_detection.md)). Build any
other service the same way with `--build-arg JEV_MODE=true`. CPU-only robots don't need
it: the hosted Jev backend works in every image.

> [!TIP]
> To give Bagel access to your local files, edit `compose.yaml` before starting Docker:
> uncomment and update the `volumes` section under your chosen service.

Wait for this output:

```
INFO:     Uvicorn running on http://0.0.0.0:8000 (Press CTRL+C to quit)
```

#### 2. Connect Claude Code

In a new terminal:

```bash
claude mcp add --transport sse bagel http://localhost:8000/sse
```

> [!NOTE]
> The MCP endpoint is bound to `localhost` only (not exposed to the LAN) for security.
> To share it with other machines, drop the `127.0.0.1` prefix in `compose.yaml` and
> put an authenticated proxy in front: see [SECURITY.md](./SECURITY.md).

#### 3. Prompt

```bash
claude
```

> Summarize the metadata of the ROS2 bag "./data/sample/ros2/mcap".

That’s it: you’re chatting with your data.

#### 🔒 Prefer fully offline?

Swap step 2 for a local model: your data *and* your LLM stay on the machine:

```bash
brew install ollama && ollama serve &                                  # or ollama.com
ollama pull qwen3:8b
uvx ollmcp --mcp-server-url http://localhost:8000/sse --model qwen3:8b
```

Model picks, expectations, and troubleshooting: [Local LLMs guide](./doc/runbooks/local_llm.md).

<details>
  <summary>📚 Using a different LLM?</summary>

Bagel works with any MCP-enabled LLM. Setup runbooks for tested alternatives:

- [Claude Code](./doc/runbooks/setup/claude_code.md) (detailed guide)
- [Claude Desktop](./doc/runbooks/setup/claude_desktop.md)
- [Gemini CLI](./doc/runbooks/setup/gemini_cli.md)
- [Codex](./doc/runbooks/setup/codex.md)
- [Cursor](./doc/runbooks/setup/cursor.md)
- [Grok Build](./doc/runbooks/setup/grok_build.md)
- [Grok Bot](./doc/runbooks/setup/grok_bot.md) (runs on Grok's cloud computer)
- [Copilot](./doc/runbooks/setup/copilot.md)

Can’t find your LLM? [Open a ticket](https://github.com/Extelligence-ai/bagel/issues).

</details>

## 🔌 Agent plugins (Claude Code, Codex and Grok Build)

Bagel ships an agent plugin: four skills that teach the agent when and how
to drive the server (log triage, pipeline authoring, live sinks, visualization
export). The same `plugin/` directory serves Claude Code, OpenAI Codex, Cursor
and xAI Grok Build.

In Claude Code, install the four Bagel skills from the marketplace:

```
/plugin marketplace add Extelligence-ai/bagel
/plugin install bagel@bagel
```

The plugin carries the skills only, not the Bagel server, so connect the
server to Claude Code as well: one command, in the
[Claude Code runbook](./doc/runbooks/setup/claude_code.md). Without it, the
skills say the Bagel tools aren't available and stop. See the
[plugin README](./plugin/README.md) for what each skill does and the tools it
uses.

Codex users: install bagel from the
[OpenAI Plugins Directory](https://chatgpt.com/plugins/plugins_6a8623a0fe288191833ee0ca3fa883e7)
(one click), or clone the repo and add it as a plugin marketplace (the repo
carries `.agents/plugins/marketplace.json`). Directory installs bundle the
skills only (the directory accepts only public HTTPS MCP servers, and
Bagel's runs on your machine), so also connect the server once with
`codex mcp add bagel -- uvx --from "bagel-mcp[ros,px4]" bagel-mcp --transport stdio`
(extras by format, as above), or for Docker
`codex mcp add bagel --url http://localhost:8000/mcp`. See the
[Codex runbook](./doc/runbooks/setup/codex.md) for the first-start timeout. Repo-marketplace Codex
and Cursor installs carry the skills only too: connect the server once the same
way (Cursor: add it to `~/.cursor/mcp.json`, see the
[Cursor runbook](./doc/runbooks/setup/cursor.md)).

Grok Build users install straight from this repo and connect the server once:

```
grok plugin install Extelligence-ai/bagel#plugin
```

Maintainers build the OpenAI directory ZIP with
`uv run python scripts/package_codex_directory.py`.

Any other MCP client can discover the same workflows server-side via the
`list_agent_capabilities` tool.

## Keep what matters, drop the rest

A robot records more data than you can afford to move. Bagel turns a question into
a detector, runs it where the data is recorded, and ships only the windows around
real events.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/edge_reduce_dark_mode.svg">
    <img src="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/edge_reduce_light_mode.svg" width="80%">
  </picture>
</p>

Here it is in one conversation:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/nl_reduction_dark_mode.gif">
    <img src="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/nl_reduction_light_mode.gif" width="80%">
  </picture>
</p>

Don't know the event in advance? The [anomaly gate](./doc/runbooks/anomaly_detection.md)
*(beta)* learns what normal looks like on the robot, asks
[Jev](https://docs.typesafe.ai/models) to name whatever isn't, and keeps only those
slices, each with a JSON label, for any bucket: S3, GCS, Azure, MinIO or R2.

The session above: a 20-minute (1,200 s) recording and the prompt *"keep 10 seconds
before and after every deceleration harder than −10 m/s²"*. The preview detects
7 events, merges them into 4 windows, and keeps 92 s of the 1,200 (7.6%); the run
writes a 2.1 GB bag down to 161 MB. These figures are illustrative demo output, not
a measured benchmark: the ratio is event-window duration over total duration, so it
depends entirely on your workload.

### Tactile data (beta)

**The whole tactile modality is in beta**: camera and taxel sensors, their tasks, the
dry run, and the tune-on-your-own-data commands.

Vision-based tactile sensors (GelSight Mini, DIGIT) are a supported modality, in beta. Bagel
reads their image topics (`sensor_msgs/Image` or `CompressedImage`) from MCAP, ROS 1
`.bag` or ROS 2 `.db3` recordings, calibrates each unit against a no-contact
reference, detects contact (noise-scaled difference with hysteresis; for marker
gels in ambient light, against a reference re-taken while the gel is idle) and slip
(optical flow inside the contact), and keeps only the frames around those events.
Ask for it in plain words: *"keep contact and slip events, drop idle frames"*.
Detection is deterministic and every threshold is in config; no learned model is
involved.

Try it from a clean checkout, no download (the sample is a small **synthetic**
fixture: rendered gel frames, not sensor data):

```bash
git clone https://github.com/Extelligence-ai/bagel.git && cd bagel
uv sync --extra tactile                                                    # or the ros2-jazzy-tactile image
uv run python -m bagel_mcp.tactile preview pipelines/tactile_reduce.yaml   # dry run: writes nothing
uv run bagel-run pipelines/tactile_reduce.yaml --verbose                   # reduced log + 3 Parquet tables
ls ~/.bagel/artifacts/pipeline=tactile_reduce/task=reduce_tactile/*/*/*/*/
```

The reduced log keeps the input's format, topics, message types and bytes, so it
opens in the same viewers. For your own sensor (finding the topic, mapping it to
`sensor_model` + `sensor_id`, checking the calibration, tuning) see
[Bring your own tactile sensor](./doc/runbooks/tactile_sensors.md). Thresholds depend
on the gel, the lighting and the unit, so the walkthrough ends with an optional
**tune on your own data** step (beta, camera sensors): `python -m bagel_mcp.tactile
pick-clips` picks a dozen short clips from your recording, you label contact and slip
in a local page (about 10-15 minutes), and `python -m bagel_mcp.tactile tune` writes
per-`sensor_id` overrides into your pipeline file, only where they beat today's values
on held-out clips (`--dry-run` shows the comparison first). Bagel's bundled defaults
are never changed by it. Thresholds, how
each default was chosen, and the known failure modes are in
[bagel_mcp/tactile/NOTES.md](./bagel_mcp/tactile/NOTES.md).

**Benchmark** (beta detector; script output, copied from
[benchmarks/results/tactile_reduction.md](./benchmarks/results/tactile_reduction.md);
reproduce with `uv run --with gdown python benchmarks/tactile_reduction.py`). Input is
raw `sensor_msgs/Image` rgb8 in MCAP; every byte number is that encoding.

| Dataset | Sensor | Split | Logs | Frames | Idle (detector) | Idle (labels) | Frame red. | Raw MCAP in → out | Raw red. | zstd MCAP in → out | zstd red. | H.264 full → kept | H.264 red. | Recall | Precision | Frames/s |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- | ---: | --- | ---: | ---: | ---: | ---: |
| touch_and_go | gelsight_markers | test | 12 | 38,225 | 39.2 % | 80.8 % | 31.4 % | 35,234.9 MB → 24,171.7 MB | 31.4 % | 9,419.9 MB → 7,336.2 MB | 22.1 % | 60.9 MB → 52.2 MB | 14.2 % | 100.0 % ⚠ | 75.8 % ⚠ | 40.4 |
| ycb_slide | digit | all | 10 | 36,599 | 2.5 % | n/a | 2.2 % | 8,437.1 MB → 8,252.2 MB | 2.2 % | 6,058.6 MB → 5,926.4 MB | 2.2 % | 9.6 MB → 9.5 MB | 1.4 % | n/a | n/a | 110.0 |

⚠ touch_and_go (test): recall/precision are degenerate, not evidence of good detection: detector idle 39.2% vs label idle 80.8%. Against labels: 302 detected contact events for 266 labelled touches, 11 spanning several touches and 73 overlapping none; frame precision 31.2 %, frame recall 98.9 %.

**This is the sixth run on the Touch and Go test split, and runs 3 onward are test-informed.**
- **Run 1** had a bug: a partly pressed gel could become the reference, so its lift
  read as a contact that never ended.
- **Run 2** fixed the bug with a guard that also blocked re-referencing after drift,
  and it regressed on the long trials.
- **Run 3:** the guard was redesigned to look only inside the last contact's region,
  **after seeing run 2 on the test split**.
- **Run 4** adds a review fix that did not move the dev numbers.
- **Run 5** (2.5.18) changes only how the calibration window is chosen, decided on
  the dev split and the synthetic fixture. Every test trial kept its window and its
  results, so run 5 equals run 4 on the test split. On YCB-Slide the window moved in
  2 of 10 logs that start touched, and detector idle went from 3.8 % to 3.6 %.
- **Run 6** (2.5.18, `aa75792`) replaces run 5's camera rule, after review, with the
  earliest window within 50 % of the least variance, decided on the dev split alone;
  nothing was chosen from run 6's numbers. The window moved earlier in 10 of 12 test
  trials, with every first contact frame unchanged: idle 39.0 % to 39.2 %, events
  outside the labels 74 to 73. On YCB-Slide it moved earlier in all 10 logs and
  detector idle went from 3.6 % to 2.5 % (3.8 % at 2.5.17), mostly from one log whose
  first contact moved from frame 694 to 248; YCB-Slide has no labels to say which is
  right. A first attempt at run 6, from the same commit, aborted when the disk
  filled, after per-trial lines for the YCB-Slide logs and 6 of the 12 test trials;
  nothing was chosen from it.
- **Frames/s.** Run 5's figures were taken under heavy machine load (load average
  50-150), which is the likely cause of its drop from 40.7 to 29.6. Run 6 ran at a
  load average of about 10 (40.4 frames/s on the test split); its run note first
  repeated the heavy-load sentence, written before the run, and was corrected after
  the run (no numbers changed). An
  interleaved timing on the 4 dev trials (10,253 frames; main `3e81feb`, then this
  branch, twice, load average 10-24) gave 52.1 and 52.0 frames/s on main and 50.1
  and 51.3 on this branch, analysis time 196.7 / 197.3 s against 204.6 / 199.9 s:
  1-4 % slower, within run-to-run noise on this shared machine.

So runs 3 to 6 are not unbiased held-out estimates. Thresholds were tuned on the
dev split only ([tactile_reduction.dev.md](./benchmarks/results/tactile_reduction.dev.md)),
and each run is reported as it came out. Earlier runs' output is in
[benchmarks/results/history](./benchmarks/results/history/). All current result
files come from a clean tree at one commit, with git tree hashes and the sha256 of
every input.

**Clean check** ([tactile_reduction.holdout.md](./benchmarks/results/tactile_reduction.holdout.md)):
one labelled trial outside the dev and test sample, which no decision looked at (436
frames; run three times, at `0450826`, `638e050` and `aa75792`, with the same results):
- idle 43.6 % (labels 60.3 %);
- all 6 labelled touches found, in 5 contact events, none outside the labels;
- frame precision 58.5 %, frame recall 83.2 %.

It is one short trial and says nothing about the long walking trials.

Read the idle fractions first. **The detector does not yet deliver the
edge-reduce win on long in-the-wild GelSight recordings:**

| Touch and Go test trials | Frames | Static reference | Run 1 (bug) | Run 2 | Run 3 (test-informed) | Run 4 (test-informed) | Run 5 (test-informed) | Run 6 (this code, test-informed) | Labels |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 6 short | 2,225 | 11.6 % idle | 53.3 % | 53.3 % | 53.3 % | 53.3 % | 53.3 % | 53.5 % | 59.6 % |
| 6 long (walking, first 6,000 frames) | 36,000 | 1.0 % | 46.3 % | 13.4 % | 38.1 % | 38.2 % | 38.2 % | 38.3 % | 82.1 % |
| all 12 | 38,225 | 1.6 % | 46.7 % | 15.8 % | 39.0 % | 39.0 % | 39.0 % | 39.2 % | 80.8 % |

- **Touch and Go** (GelSight with printed markers, handheld outdoors, run as
  `gelsight_markers`): label idle is an **upper bound**, because the labels mark
  touches annotated with a material and are not exhaustive. On the short trials
  the detector finds one contact event per labelled touch. On the long trials,
  walking with the sensor moves the gel and changes its light, which reads as
  extra touches (most of the 73 events outside the labels), and one trial still
  never re-references.
- **What changed.** A static reference only held for about 10 s on these gels (light
  and marker offset drift; dev-split diagnostic in NOTES.md). `gelsight_markers` now
  uses a **time-local baseline**: a frame-to-frame motion cue marks press and
  release, the reference is re-taken from the gel's quiet idle frames after every
  touch unless the gel is still pressed where that touch was, and a high-pass removes
  ambient-light gradients. On the 4 dev trials idle went from 2.4 % to 60.3 %
  (labels 74.9 %).
- **YCB-Slide** (DIGIT, real logs) is one long sliding contact per log after a short
  approach, so there is little idle data to drop (2.5 % idle at 2.5.18; see run 6 above). `digit`
  and `gelsight_mini` keep the static reference by default; the time-local baseline
  raised YCB-Slide's idle to 33 % because its slow slides start no motion onset.
- Details and the open problems are in
  [NOTES.md](./bagel_mcp/tactile/NOTES.md#benchmark-findings).

Taxel sensors (**XELA uSkin**, **Contactile PapillArray**; beta) use their own task,
`bagel_mcp.pipeline.tasks.reduce.tactile_taxels`, with the same calibration by
`sensor_id`, events table and reduction, and a `tactile_taxel_frames` table. It needs
no extra and reads MCAP, ROS 1 `.bag` and ROS 2 `.db3` through the same readers: the
vendors' custom message types decode from the definitions stored in the log. Each
taxel gets its own no-contact baseline; contact is a noise-scaled normal threshold
with hysteresis, slip the rate of change of shear on the contact taxels, and the sensor's own contact and slip flags are recorded beside Bagel's. See
`pipelines/tactile_taxels_reduce.yaml` (runs on a **synthetic** fixture) and the taxel
section of the notes. The taxel thresholds are provisional, and no taxel reduction
numbers exist yet: the benchmark above covers the camera sensors, and one on real
taxel recordings is pending.

### ✅ Supported Data Formats

| Industry     | Formats                        |
| ------------ | ------------------------------ |
| **Robotics** | ROS1, ROS2, MCAP (any profile), [Copper](./doc/runbooks/copper.md) (via MCAP export), ROS text logs (`~/.ros/log`) |
| **Robot learning** | [Gantry Bench](https://github.com/ShaikZaidHaaris/gantry) evidence bundles — a dataset verdict's working (per-clip signal checks, robot-test ladder, findings) as queryable tables |
| **Drones**   | PX4, ArduPilot, Betaflight     |
| **Automotive** | ASAM MDF4 (`.mf4`), CAN captures (`.blf`/`.asc` + DBC) · *beta* |
| **IoT**      | MQTT (live, Sparkplug B), PostgreSQL / TimescaleDB, InfluxDB 3 |
| **Hardware state** | [WaffleForm](./doc/runbooks/waffle.md) snapshots (`.waffleform.yaml`), auto-detected via waffle-iron · *beta* |

## 🆚 Bagel vs. the Tools You Already Use

You already have `ros2 *`, PlotJuggler, and grep. Bagel doesn't replace them: it
answers the questions they make you work for, then hands off to them:

| You do this today | Ask Bagel instead |
| --- | --- |
| `ros2 bag info` for metadata | *"Summarize this bag"*: same prompt works on PX4, ArduPilot, MCAP, MQTT, Postgres |
| `ros2 topic echo /imu` and eyeball raw values | *"What's the peak z-deceleration in /imu? Running average over 5 s?"* · real SQL underneath: peaks, running averages, percentiles, cross-topic correlations |
| Scrub PlotJuggler timelines hunting for the event | *"Find every deceleration under −10 m/s² and cut ±30 s snippets"*: then open the result in PlotJuggler with a [pre-framed layout](./doc/runbooks/plotjuggler.md) |
| `rqt_console`, or grep `~/.ros/log` | *"Read the ERRORs from ~/.ros/log and tell me what went wrong"*: tracebacks included, [no bag needed](./doc/runbooks/ros_text_logs.md) |
| Echo two topics in two terminals, correlate in a spreadsheet | *"What's the correlation between current and voltage?"*: topics live in one SQL relation, so joins and `corr()` are one question |
| `ros2 bag record -a` and babysit the disk | A [standing edge pipeline](./doc/runbooks/data_reduction.md): record continuously, keep only event windows, drop the rest |
| A bash loop over 200 bags | *"Run this pipeline on every bag in the folder"*: [one pipeline, whole fleet](./doc/runbooks/data_reduction.md), with a combined report |
| `scp`/`aws s3 sync` scripts to ship data off the robot | Upload to S3, GCS, or Azure as a pipeline step, checksum-skipping files already there |
| A different viewer per format: FlightPlot for PX4, MAVExplorer for ArduPilot, Blackbox Explorer for Betaflight | The same conversation for all of them, and ROS, MCAP, MQTT, Postgres, InfluxDB |
| Write a one-off pandas script per question | Ask the question; Bagel writes and runs the query |

One sentence of plain language, one answer, instead of a pipeline of commands and
a script you'll delete tomorrow.

## 💬 What Can I Prompt?

You can ask Bagel almost anything. For example:

> What’s the correlation between current and voltage in the `/spot/status/battery_states` topic?

> I think the robot hit a pothole. Can you check for sudden deceleration on the z-axis to confirm?

> Every time the drone decelerates harder than -10 m/s², keep 10 seconds before and after. Drop everything else.

> Did anything change on this robot since last week?

> Did an unapproved program show up on this robot's motion topics, and what did the robot do around then? *(needs [Lox](https://github.com/Extelligence-ai/lox-security))*

Time to put Bagel to the test: can it catch a drone doing barrel rolls? Spoiler: 🎉 It totally can.

<p align="center">
  <picture>
    <img src="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/drone_rolls.gif" width="80%">
  </picture>
</p>

## 💡 How Bagel Works

When you ask a question, Bagel analyzes your data source’s **metadata** and **topics** to
build a high-level understanding.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/high_level_dark_mode.png">
    <img src="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/high_level_light_mode.png" width="80%">
  </picture>
</p>

Based on your prompt, if further inspection is needed, Bagel identifies the most relevant topics
and **interprets their meaning and structure**. Bagel then writes the relevant topic messages
to an **Apache Arrow file** and uses **DuckDB** to generate and execute queries against it.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/llm_math_dark_mode.png">
    <img src="https://raw.githubusercontent.com/Extelligence-ai/bagel/main/doc/assets/llm_math_light_mode.png" width="80%">
  </picture>
</p>

This process is repeated as needed, running new queries until Bagel finds the best answer
to your question.

LLMs excel at language but struggle with math. Bagel overcomes this by generating **deterministic**
DuckDB SQL queries. These queries are displayed for you to **audit**, and you can guide Bagel to
correct any errors.

## 🐶 Teach Bagel a New Trick

Bagel learns new capabilities through [POML](https://microsoft.github.io/poml/latest/)
files: a structured set of instructions that describe a “trick,”
such as [computing latency statistics](./bagel_mcp/agent/diagnose/latency.poml).

#### ✍️ Create a .poml file

For example, let’s define `./bagel_mcp/agent/examples/woof.poml`.

```poml
<poml>
    <task>
        Count the topics in the data source.
        If the count is odd, say "woof", else say "meow".
    </task>

    <output-format>
        Return the sound, the topic count, and a few cute emojis. Nothing else.
    </output-format>
</poml>
```

#### 🗣️ Use the capability

Prompt Bagel:

> Run the POML capability "./bagel_mcp/agent/examples/woof.poml" on the ROS2 bag "./data/sample/ros2/mcap".

Result:

```
meow 🐱 4 topics 🐱💤🎯
```

### Teach it your own tricks (no rebuild)

Bagel discovers your own capabilities from `~/.bagel/capabilities/`:

- **In conversation:** do a workflow once, then say *"save that as a
  capability called battery-triage"* — Claude calls `save_agent_capability`
  and it's reusable in any future session.
- **As a file:** drop a markdown file with your steps (or a
  [POML](https://github.com/microsoft/poml) file, if you want parameterized
  templates — see `bagel_mcp/agent/compose/pipeline.poml` for the house style)
  into `~/.bagel/capabilities/`.

Either way it shows up in `list_agent_capabilities` as `user/<name>` and runs
with `run_poml_capability` — from Claude Code, Claude Desktop, or any MCP
client. Teams: keep the directory in your own git repo and sync it to every
robot; it's just files. On Linux, run `mkdir -p ~/.bagel/capabilities` once
before starting the container so the mount is owned by you, not root.

## 📚 Guides

- [Natural-language pipelines](./doc/runbooks/pipelines.md) · the model: a cadence, gates,
  and tasks; preview → run → save → batch → standing at the edge
- [Event-driven data reduction](./doc/runbooks/data_reduction.md) · detect events, keep
  windows around them (snippets or one reduced bag), batch across fleets, upload to the cloud
- [Anomaly detection with Jev](./doc/runbooks/anomaly_detection.md) *(beta)* · learn normal on
  the robot, ask Jev to label what isn't, upload only those slices with a JSON label;
  `preview_anomalies` dry-runs the screen first
- [Live ROS2 robots over rosbridge](./doc/tutorials/live_ros2_bridge.md) · a step-by-step tutorial
- [ROS text logs](./doc/runbooks/ros_text_logs.md) · inspect `~/.ros/log` errors and warnings without opening a bag
- [MQTT](./doc/runbooks/iot_mqtt.md) · live IoT topics, Sparkplug B, edge recording
- [PostgreSQL / TimescaleDB](./doc/runbooks/iot_postgres.md) · every table is a topic
- [InfluxDB 3](./doc/runbooks/iot_influxdb.md) · every measurement is a topic
- [Automotive MDF4 & CAN](./doc/runbooks/automotive_mdf.md) *(beta)* · channel groups and DBC messages are topics; units ride along
- [Local LLMs](./doc/runbooks/local_llm.md) · fully offline with Ollama: your data and your model never leave the machine

## 📦 Integrations

- [Rerun](./doc/runbooks/rerun.md) · "show me that event in Rerun": any time window as a ready-to-open recording
- [Lichtblick / Foxglove](./doc/runbooks/lichtblick.md) · event windows as MCAP + pre-framed layouts for either viewer
- [PlotJuggler](./doc/runbooks/plotjuggler.md) · open Bagel's MCAP outputs directly; one-sentence pre-framed sessions, flattened CSV/Parquet exports
- [Cloudini](./doc/runbooks/cloudini.md) · decode cloudini-compressed pointclouds, or compress a bag's PointCloud2 topics into CompressedPointCloud2
- [Slack](./doc/runbooks/pipelines.md) · pipelines post to your ops channel when they fire: "🚨 hard brake on {asset}"
- [LeRobot](./doc/runbooks/lerobot.md) *(beta)* · detected events become training episodes: a LeRobotDataset v3.0
- [Lox](https://github.com/Extelligence-ai/lox-security) *(beta)* · "who could command this robot?": ask about the findings and release checks recorded by Lox, a separate robot security tool, through its `lox-bagel` add-on

## 🚧 Limitations

Rough edges we know about, so you don't find them the hard way:

- **Two formats are beta.** The automotive MDF4/CAN readers are verified against
  files we generate with the same libraries that read them (`asammdf`, `python-can`);
  real CANape/INCA/Vector-produced captures haven't crossed our test bench yet.
  LeRobot exports load-test clean with the real `lerobot` package, but no policy
  has been trained from a Bagel export yet.
- **The Jev integration is beta, and stays beta while we learn from real
  deployments.** That covers the `anomaly` and `decide` gates (recorded logs and live
  subscriptions), `preview_anomalies`, the on-robot `local` backend and the
  `ros2-jazzy-jev` image. Its Jev backend has been run against live Jev through Vercel
  AI Gateway on a real drive, a synthetic fault log and a live MQTT stream; a direct
  TypeSafe key is not yet exercised, and detection quality has not been measured on
  logs with known incidents. On a live subscription the flagged window is kept as
  Parquet (`write_topics_to_file`); MCAP/rosbag snippets need a recorded log and are
  refused there. The baseline is learned per run and restarts with the
  process, so in screen mode the first minutes of each run are never flagged. Labels,
  settings and defaults may change between releases.
- **Reduction ratios are workload-dependent, and unbenchmarked.** The ratio is
  event-window duration over total duration: quiet recordings reduce dramatically,
  eventful ones much less. The figures in this README are illustrative demo output,
  not a measured benchmark.
- **No authentication on the MCP endpoint.** By design it binds to localhost only;
  treat it like a database socket and see [SECURITY.md](./SECURITY.md) before
  sharing it beyond your machine.
- **Small local models struggle with multi-step pipelines.** A 4-8B model handles
  tool selection and simple SQL; event-windowed reduction and multi-topic joins
  want a bigger model. See the [Local LLMs guide](./doc/runbooks/local_llm.md).
- **Live-database end-to-end tests run outside CI.** The InfluxDB and Postgres
  suites' pure tests run in CI; their live end-to-end cases only execute against
  an instance you point them at. Everything else, including the ROS bag write
  paths, runs in CI.

## 🫶 Contributing

We’d love your help! The easiest way to support the project is by giving it a ⭐ on GitHub.

Other great ways to contribute:

- Request new features
- Report bugs
- Improve documentation
- Add new capabilities

Before contributing, please review the [guidelines](./CONTRIBUTING.md).

Join the conversation in our [Discord server](https://discord.com/invite/QJDwuDGJsH).
We hang out there regularly.

## 📄 License

Bagel is open source under the [Apache License 2.0](./LICENSE).

## Agent discovery and reproducible workflows

For maintainers: [discovery audits and evaluation](./docs/agent-discovery/README.md),
[listing maintenance](./docs/agent-discovery/listings.md), and
[reproducible user reports](./docs/agent-discovery/community.md).

