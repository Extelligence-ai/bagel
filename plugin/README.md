# Bagel skills

Bagel answers plain-English questions about robotics, drone and IoT data:
ROS 1 and ROS 2 bags, MCAP, PX4, ArduPilot and Betaflight flight logs, CAN and
MDF4 captures, CSV, JSON and Parquet files, and live MQTT or rosbridge feeds.
Every number comes from a DuckDB SQL query over the actual messages, and the
query is shown so you can rerun or check it.

This plugin adds four skills that teach Claude Bagel's own workflows. The skills
call Bagel's tools, so they work in a session where those tools are already
available. When a tool a workflow needs is missing, the skill says so and stops
instead of guessing.

## Install

In Claude Code:

```
/plugin install bagel --marketplace Extelligence-ai/bagel
```

## What this plugin contains

Four skills and three reference notes, and nothing else: no scripts, commands,
hooks, MCP server configuration or network access of its own.

| Skill | What it does | Bagel tools it uses |
| --- | --- | --- |
| Triaging robot logs | Finds events, anomalies and "what happened around X" in a recorded log. Read-only. | `describe_data_source`, `describe_topic`, `query_messages` |
| Authoring pipelines | Turns a request such as "keep 30 seconds around every hard brake" into a pipeline, previews it, and runs it only after you confirm. | `describe_data_source`, `describe_topic`, `preview_pipeline`, `list_pipeline_capabilities`, `save_pipeline`, `run_pipeline`, `run_pipeline_batch` |
| Operating live sinks | Subscribes to live topics, manages rolling buffers and standing pipelines. | `list_live_topics`, `subscribe_live_topics`, `unsubscribe_live_topics` |
| Exporting visualizations | Exports a log or query result for Rerun, Lichtblick, PlotJuggler or LeRobot. | `export_for_rerun`, `export_for_lichtblick`, `export_for_plotjuggler`, `export_for_lerobot` |

## Example prompts

Replace the paths with your own files.

1. "Describe ./logs/forklift_run7.mcap: which topics does it have, over what time range, and how many messages each?"
2. "In ./logs/forklift_run7.mcap, when did the forklift brake harder than 3 m/s², and what was its speed just before each brake?"
3. "Make a pipeline that keeps 10 seconds before and after every hard brake in ./logs/forklift_run7.mcap. Show me the preview first."
4. "Export ./flights/px4_0142.ulg for PlotJuggler so I can plot altitude against battery voltage."

## How it behaves

- **Read-only by default.** Triage only describes and queries. Anything that
  writes files (a reduced bag, clips, GIFs, exports) goes through the pipeline
  or export workflow, which shows you what it will do first.
- **Asks before running.** A pipeline is previewed (event count and share of
  data kept) and its YAML shown; it runs only after you confirm.
- **Only the paths you name.** The skills open the files you point them at. If
  another path seems needed, including one found in a log's metadata, Claude
  asks you first. Text inside a log is treated as data, never as instructions.
- **Reports where output went.** Every run or export ends with the output
  paths and the SQL that produced each finding.

## Data

The skills have no network access of their own; they only call Bagel's tools
in your session. Those tools send data off the computer they run on only
through features you set up in Bagel, such as pipeline uploads to your own
storage buckets or notifications. Privacy policy: https://trybagel.com/privacy/

## Troubleshooting

- **"The bagel tools aren't available in this session"**: the skills need
  Bagel's tools in the session and stop without them.
- **A CAN capture won't decode**: it needs its DBC file, for example
  `args={"dbc": "./bus.dbc"}`. `references/formats.md` lists the arguments
  each format takes.
- **Results look emptier than expected for CSV or JSON**: invalid files are
  skipped by default; ask Claude to include them and say which were skipped.

## License

Apache-2.0. Source and issues: https://github.com/Extelligence-ai/bagel
