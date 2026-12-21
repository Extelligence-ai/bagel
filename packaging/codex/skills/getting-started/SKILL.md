---
name: getting-started
description: Use right after the Bagel plugin is installed, or when the user asks how to set up or start using Bagel in Codex. Checks that Bagel is connected, walks the user through the one setup command if it isn't, then describes a first log of the user's choosing.
---

# Getting started with Bagel

Get the user from a fresh install to a first answer about their own data.

## 1. Check the connection

Look for the bagel tools in this session (`describe_data_source`,
`describe_topic`, `query_messages`). If they're there, go to step 3.

## 2. Connect Bagel (only if the tools are missing)

1. Ask the user what kind of data they have (ROS bags, PX4 or ArduPilot
   flight logs, CAN, MCAP, CSV, ...), and pick the extras from the setup
   section below.
2. Check that `uvx` is on the PATH (`uvx --version`). If it isn't, point the
   user to https://docs.astral.sh/uv/getting-started/installation/ and wait.
3. Propose this one command, with their extras, and run it only once the user
   approves it. It downloads Bagel from PyPI (so it needs network access
   outside the sandbox) and adds Bagel to the user's Codex configuration. The
   first half fetches Bagel ahead of time so the server's first start doesn't
   hit Codex's startup limit:

   ```bash
   uvx --from "bagel-mcp[ros,px4]" bagel-mcp --help && codex mcp add bagel -- uvx --from "bagel-mcp[ros,px4]" bagel-mcp --transport stdio
   ```

4. Tell the user to start a new session in Codex (the tools load when a session
   starts) and ask there: "Set up Bagel" or a question about their log. Stop
   here for this session.

If the user works with live ROS robots, give them the Docker instructions
from the setup section below instead, and don't run them yourself.

## 3. First answer

1. Ask the user for the path to one of their logs (a file or a bag folder).
   Only open the path they name.
2. Call `describe_data_source` on it. If the error asks for arguments (a CAN
   capture needs `args={"dbc": "./path/to/bus.dbc"}`), fix the arguments
   rather than retrying blindly. If it names a missing extra (for example
   `ardupilot`), propose rerunning the section 2 command with that extra added:
   `bagel-mcp[ros,px4]` becomes `bagel-mcp[ros,px4,ardupilot]`, and
   `codex mcp add bagel` replaces the earlier entry. Run it once the user
   approves, then tell them to start a new session in Codex and ask again
   there.
3. Report the topics, the time range and the message counts.
4. Suggest two next questions about that log, for example "When did the speed
   exceed 2 m/s?" or "Keep 10 seconds around every hard brake", which the
   other Bagel skills handle.
