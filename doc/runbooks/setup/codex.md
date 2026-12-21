# Setting up Codex

This runbook explains how to connect your Bagel MCP server to Codex.

## ✅ Verify Bagel Is Running

If you run Bagel in Docker, first make sure the Bagel MCP server is already
running in a separate terminal. (With `uvx`, below, Codex starts it for you.)

If not, follow the [⚡️ Quickstart](../../../README.md#️-quickstart) guide to start it.

You can check it is running:

```bash
curl -si http://localhost:8000/mcp -X POST \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}' | head -1
```

You should see `HTTP/1.1 200 OK`.

## 🛠️ Install Codex

> [!NOTE]
> Codex requires a paid subscription from OpenAI.

Install Codex:

```bash
npm install -g @openai/codex
```

Verify the installation:

```bash
codex --version
```

Visit the [Codex CLI doc](https://developers.openai.com/codex/cli/) for more details.

## 🔗 Connect Bagel

The plugin (from the OpenAI Plugins Directory, or from `/plugins` when you run
Codex inside this repository, which carries the marketplace entry) carries the
skills only, so also connect the server once.

**Recorded data and live MQTT (no Docker).** Codex launches Bagel over stdio with
[uv](https://docs.astral.sh/uv/getting-started/installation/). Pick the extras
for your data: `ros` for ROS 1 `.bag` and ROS 2 `.db3` bags, `px4`, `ardupilot`,
`betaflight`, `automotive` for CAN and MDF4, `iot` for live MQTT (MCAP, CSV,
JSON and Parquet need none):

```bash
codex mcp add bagel -- uvx --from "bagel-mcp[ros,px4]" bagel-mcp --transport stdio
```

The first start downloads Bagel, which can take longer than Codex's default
10-second MCP startup timeout. Fetch it ahead of time with
`uvx --from "bagel-mcp[ros,px4]" bagel-mcp --help`, or raise the timeout in
`~/.codex/config.toml`:

```toml
[mcp_servers.bagel]
startup_timeout_sec = 120
```

Start a new Codex session afterwards; the tools load when a session starts.
You don't need the "Verify Bagel is running" step above for this path.

**Docker (live robots).** Codex speaks MCP's streamable HTTP transport
natively, and Bagel serves it at `/mcp` by default: no proxy or adapter needed.
Connect with `codex mcp add bagel --url http://localhost:8000/mcp`, or open
`~/.codex/config.toml` and add:

```toml
[mcp_servers.bagel]
url = "http://localhost:8000/mcp"
```

If you changed `MCP_SERVER_PORT` (for example because another service holds
8000), use that port in the URL.

Now confirm the connection. Launch Codex and run:

```
/mcp list
```

You should see the `bagel` server with its tools.

For more details on connecting MCP servers to Codex, see the
[Codex on GitHub](https://github.com/openai/codex/blob/main/docs/config.md#mcp_servers).

## 🎉 Congrats! You are all set.

Still having trouble? 🤦 It's not your fault. [File a ticket](https://github.com/Extelligence-ai/bagel/issues) and let us know.
