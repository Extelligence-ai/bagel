## If the bagel tools are missing (Codex)

If the bagel tools (`describe_data_source` and the rest) aren't in this
session, Bagel isn't connected to Codex yet. Don't try to read the files
another way. Tell the user how to connect it; it takes one command and needs
[uv](https://docs.astral.sh/uv/getting-started/installation/).

1. Pick the extras for the user's data: `ros` for ROS 1 `.bag` and ROS 2
   `.db3` bags, `px4` for `.ulg`, `ardupilot` for `.bin`, `betaflight` for
   `.bbl`/`.bfl`, `automotive` for CAN (`.blf`, `.asc`) and MDF4 (`.mf4`),
   `iot` for live MQTT. MCAP, CSV, JSON and Parquet need none. If unsure, use `ros,px4`.
2. Connect Bagel, replacing the extras as needed:

   ```bash
   codex mcp add bagel -- uvx --from "bagel-mcp[ros,px4]" bagel-mcp --transport stdio
   ```

3. The first start downloads Bagel, which can take longer than Codex's
   10-second server startup limit. Either run `uvx --from
   "bagel-mcp[ros,px4]" bagel-mcp --help` once before the new session, or add
   `startup_timeout_sec = 120` under `[mcp_servers.bagel]` in
   `~/.codex/config.toml`.
4. Start a new session in Codex, then ask the question again.

Live ROS robots (rosbridge) need the Docker image instead. Docker sees only
the folders you mount, so mount the data folder with `-v` and use paths under
`/data`:

```bash
docker run --rm -p 127.0.0.1:8000:8000 -e MCP_SERVER_HOST=0.0.0.0 \
  -v "$PWD:/data" ghcr.io/extelligence-ai/bagel/ros2-kilted:latest
codex mcp add bagel --url http://localhost:8000/mcp
```
