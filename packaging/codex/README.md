# Bagel for Codex

Bagel answers plain-English questions about robotics, drone and IoT data:
ROS 1 and ROS 2 bags, MCAP, PX4, ArduPilot and Betaflight flight logs, CAN and
MDF4 captures, CSV, JSON and Parquet files, and live MQTT or rosbridge feeds.
Every number comes from a DuckDB SQL query over the actual messages, and the
query is shown so you can rerun or check it.

## Setup

Bagel runs on your computer and reads your files there, so the plugin needs a
local install of Bagel. It works in Codex in the ChatGPT desktop app and the
Codex CLI, not in ChatGPT on the web or mobile. With
[uv](https://docs.astral.sh/uv/getting-started/installation/) installed, run
this, picking the extras for your data: `ros` for ROS bags, `px4`,
`ardupilot`, `betaflight`, `automotive` for CAN and MDF4, `iot` for live MQTT
(MCAP, CSV and Parquet need none):

```bash
uvx --from "bagel-mcp[ros,px4]" bagel-mcp --help && codex mcp add bagel -- uvx --from "bagel-mcp[ros,px4]" bagel-mcp --transport stdio
```

The first half downloads Bagel ahead of time: the first download can take
longer than Codex's 10-second startup limit for a server. Then start a new
session in Codex. Or just ask Codex to "set up Bagel": the
getting-started skill checks the connection and walks you through it.

## Skills

| Skill | What it does |
| --- | --- |
| Getting started | Checks that Bagel is connected, helps you connect it, then describes a first log of your choosing. |
| Triaging robot logs | Finds events, anomalies and "what happened around X" in a recorded log. Read-only. |
| Authoring pipelines | Turns "keep 30 seconds around every hard brake" into a pipeline, previews it, and runs it only after you confirm. |
| Operating live sinks | Subscribes to live topics and manages rolling buffers and standing pipelines. |
| Exporting visualizations | Exports a log or query result for Rerun, Lichtblick, PlotJuggler or LeRobot. |

## Example prompts

1. "Set up Bagel and describe my first robot log."
2. "Describe ./logs/forklift_run7.mcap: which topics, over what time range, and how many messages each?"
3. "In ./logs/forklift_run7.mcap, when did the forklift brake harder than 3 m/s², and what was its speed just before?"
4. "Export ./flights/px4_0142.ulg for PlotJuggler so I can plot altitude against battery voltage."

## Data

The skills only call Bagel's tools, which read the files you name on your
computer. Bagel sends data elsewhere only through features you set up, such as
pipeline uploads to your own storage buckets. Privacy policy:
https://trybagel.com/privacy/

Apache-2.0. Source and issues: https://github.com/Extelligence-ai/bagel
