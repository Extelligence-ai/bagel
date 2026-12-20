# Setting up Claude Desktop

This runbook connects Bagel to the Claude Desktop app with uvx, for recorded
data: ROS 1 `.bag` and ROS 2 `.db3` / `.mcap` bags, flight logs (PX4,
ArduPilot, Betaflight), CAN / MDF4, CSV / JSON / Parquet and ROS text logs.
Claude Desktop starts Bagel itself when it opens; there is no Docker and
nothing to keep running. Live ROS robots (rosbridge) need the Docker setup in
the [⚡️ Quickstart](../../../README.md#️-quickstart).

## 1. Install uv and cache Bagel

Install [uv](https://docs.astral.sh/uv/getting-started/installation/)
(`curl -LsSf https://astral.sh/uv/install.sh | sh` on macOS and Linux), then
download and cache Bagel once in a terminal:

```bash
uvx --from "bagel-mcp[ros]" bagel-mcp --help
```

The first run fetches about 1 GB of packages and can take 30 seconds or more.
Doing it here means Claude Desktop does not have to wait for that download when
it first starts Bagel.

Find the full path of `uvx`; Claude Desktop may not see the `PATH` your
terminal uses:

```bash
which uvx
```

## 2. Add Bagel to the Claude Desktop config

In Claude Desktop, open **Settings**, then **Developer**, then **Edit Config**.
This opens `claude_desktop_config.json`:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

Add Bagel under `mcpServers`, with the `uvx` path from step 1 as the command:

```json
{
  "mcpServers": {
    "bagel": {
      "command": "/Users/you/.local/bin/uvx",
      "args": ["--from", "bagel-mcp[ros]", "bagel-mcp", "--transport", "stdio"]
    }
  }
}
```

The `ros` extra reads ROS 1 and ROS 2 bags. Other formats have their own
extras; list every one you need, for example `bagel-mcp[ros,px4]` (`ros`, `px4`,
`ardupilot`, `betaflight`, `automotive`, `iot`, `viz`, `upload`, `cloudini`,
`tactile`; MCAP and CSV need none). Use the same list in the step 1 command.

Quit Claude Desktop completely and open it again.

## 3. First question

Give each file by its full path (or a `~/` path): Claude Desktop does not
start Bagel in your project folder, so a relative path such as `./logs/run.mcap`
will not be found.

> Describe ~/logs/run_42.mcap: which topics does it have, over what time range,
> and how many messages each?

## Troubleshooting

- **Bagel doesn't appear in Claude Desktop**: check the JSON syntax and that
  the `command` path exists, then quit and reopen the app. MCP logs are in
  `~/Library/Logs/Claude` on macOS and `%APPDATA%\Claude\logs` on Windows.
- **A `.db3` or `.bag` file returns an error naming an extra**: add that extra
  to both commands and restart Claude Desktop.
- **Large results are cut off**: narrow the question to one topic or a time
  range; Bagel answers with SQL, so it doesn't need to return every message.

Still having trouble? [File a ticket](https://github.com/Extelligence-ai/bagel/issues) and let us know.
