"""The Smithery MCPB tool catalog must match the server's actual tools/list.

`packaging/smithery/tools.json` (full schemas, sent to Smithery's release API)
and `packaging/smithery/bundle/manifest.json` (name + description summaries,
shown by MCPB clients such as Claude Desktop) are hand-refreshed snapshots.
They drifted once: six shipped tools were missing and seven tools that main
never had were listed. These tests fail as soon as a tool is added, removed,
renamed or re-described without refreshing the catalog
(`uv run python scripts/export_tool_catalog.py`).
"""

import asyncio
import json
import pathlib

from bagel_mcp.server import server

SMITHERY = pathlib.Path("packaging/smithery")


def _server_tools() -> list[dict]:
    tools = asyncio.run(server.list_tools())
    return [tool.model_dump(mode="json") for tool in tools]


def _catalog() -> list[dict]:
    return json.loads((SMITHERY / "tools.json").read_text())


def _manifest() -> dict:
    return json.loads((SMITHERY / "bundle/manifest.json").read_text())


def test_catalog_lists_exactly_the_server_tools() -> None:
    assert [t["name"] for t in _catalog()] == [t["name"] for t in _server_tools()]


def test_catalog_schemas_match_the_server() -> None:
    server_by_name = {t["name"]: t for t in _server_tools()}
    for entry in _catalog():
        live = server_by_name[entry["name"]]
        assert entry["description"] == live["description"], entry["name"]
        assert entry["inputSchema"] == live["inputSchema"], entry["name"]


def test_manifest_summaries_match_the_catalog() -> None:
    # publish.mjs refuses to publish unless these agree exactly.
    summaries = [{"name": t["name"], "description": t["description"]} for t in _catalog()]
    assert _manifest()["tools"] == summaries
