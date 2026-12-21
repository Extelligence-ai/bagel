# Setting up Claude Code

This runbook connects Bagel to Claude Code. Pick one of two ways to run Bagel:

- **uvx (no Docker)** for recorded data: ROS 1 `.bag` and ROS 2 `.db3` /
  `.mcap` bags, flight logs (PX4, ArduPilot, Betaflight), CAN / MDF4, CSV /
  JSON / Parquet, ROS text logs. Claude Code starts Bagel itself when a session
  opens, so there is nothing to keep running.
- **Docker** for live ROS robots (rosbridge), edge deployments, and
  distro-specific ROS setups.

## 🛠️ Install Claude Code

> [!NOTE]
> Claude Code requires a paid subscription from Anthropic.

Install Claude Code by following the
[Claude Code quickstart](https://code.claude.com/docs/en/quickstart), then
check it runs:

```bash
claude --version
```

## 🔗 Connect Bagel with uvx (no Docker)

Install [uv](https://docs.astral.sh/uv/getting-started/installation/)
(`curl -LsSf https://astral.sh/uv/install.sh | sh` on macOS and Linux).

Download and cache Bagel once:

```bash
uvx --from "bagel-mcp[ros]" bagel-mcp --help
```

This first run fetches about 1 GB of packages and can take 30 seconds or more.
Do it before the next step: Claude Code gives an MCP server 30 seconds to
connect, and a first launch from an empty cache can take longer, so the server
would show as failed until the session after.

Then register Bagel:

```bash
claude mcp add bagel -- uvx --from "bagel-mcp[ros]" bagel-mcp --transport stdio
```

The `ros` extra reads ROS 1 and ROS 2 bags. Without it, a `.db3` or `.bag` file
returns an error that names the missing extra. Other formats have their own
extras; list every one you need, for example `bagel-mcp[ros,px4]` (`ros`, `px4`,
`ardupilot`, `betaflight`, `automotive`, `iot`, `viz`, `upload`, `cloudini`,
`tactile`; MCAP and CSV need none). Use the same list in the warm-up command.

Add `--scope user` to `claude mcp add` to use Bagel in every project, not only
the current folder.

## 🐳 Or connect Bagel running in Docker

Start the Docker service for your stack as described in the
[⚡️ Quickstart](../../../README.md#️-quickstart), then check it is up by opening
[http://localhost:8000/sse](http://localhost:8000/sse) in a browser. You should
see output like:

```
event: endpoint
data: /messages/?session_id=d3daa0110c1041dead46bc6646dc4dc7
```

Register it:

```bash
claude mcp add --transport sse bagel http://localhost:8000/sse
```

The container sees only the folders mounted into it. To analyze your own
files, uncomment `volumes` under your service in `compose.yaml` before
starting it, and use the paths as the container sees them.

## ✅ Confirm the connection

```bash
claude mcp get bagel
```

The output should include `Status: ✔ Connected`. If it shows a failed
connection right after a uvx setup, run the warm-up command above and start a
new session.

For more on MCP servers in Claude Code, see the
[Claude Code MCP docs](https://code.claude.com/docs/en/mcp).

## 🥯 Add the Bagel skills (optional)

The Bagel plugin adds four skills that teach Claude Bagel's workflows: log
triage, pipeline authoring, live sinks and visualization export.

```
/plugin marketplace add Extelligence-ai/bagel
/plugin install bagel@bagel
```

On Claude Code v2.1.275 or later, `/plugin install bagel --marketplace
Extelligence-ai/bagel` does both in one step.

The plugin carries the skills only, not the server. Connect the server with
one of the commands above first; without it, the skills report that the Bagel
tools aren't available and stop.

## 💬 First question

Ask about one of your own files, by its path:

> Describe ~/logs/run_42.mcap: which topics does it have, over what time range,
> and how many messages each?

On the Docker path, use the path inside the container.

### 🪄 Configure Claude Code

Bagel MCP tools may generate large outputs. If Claude Code reports token limit errors,
increase the limit with:

```bash
export MAX_MCP_OUTPUT_TOKENS=250000
```

For more details on setting token size, see the
[Claude Code MCP docs](https://code.claude.com/docs/en/mcp).

## 🎉 Congrats! You are all set.

Still having trouble? 🤦 It’s not your fault. [File a ticket](https://github.com/Extelligence-ai/bagel/issues) and let us know.
