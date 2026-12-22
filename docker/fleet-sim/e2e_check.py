"""Check a running live robot (compose project from e2e_live.sh) end to end.

    python docker/fleet-sim/e2e_check.py recordings|bagel|identity-before|identity-after

``recordings``: closed segments have zero-padded names, the recorder cap held (the total
is at most the cap plus one segment, and segments were deleted), and the robot's own
topics are in a closed segment, whose channels are written to ``OUT/channels.json``
(including whether the NavigateToPose status channel has a schema).
``bagel``: the robot's Bagel, over its MCP endpoint, describes a closed segment and
decodes ``/fleet_sim/source`` and ``/fleet_sim/nav_event`` from the recordings.
``identity-before`` / ``identity-after``: a marker written into the identity directory
before ``down`` is still there after ``up``, and the directory stays Bagel's, 0700; the
pairing show command runs (no enroll URL is configured, so it reports no status, exit 3).

Environment: FLEET_SIM_E2E_OUT (output folder), FLEET_SIM_MCP_PORT,
FLEET_SIM_RECORD_MAX_BYTES, COMPOSE_PROJECT_NAME and FLEET_SIM_ROBOT as e2e_live.sh sets.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import subprocess
import sys
import time

COMPOSE = ["docker", "compose", "-f", "docker/fleet-sim/compose.yaml"]
OUT = pathlib.Path(os.environ.get("FLEET_SIM_E2E_OUT", "fleet-sim-out"))
PADDED = re.compile(r"_[0-9]{5}\.mcap$")
IDENTITY = "/home/ubuntu/.bagel/identity"
MARKER = f"{IDENTITY}/e2e-marker"
CONTAINER_RECORDINGS = "/home/ubuntu/data/recordings"


def need(condition: object, message: str) -> None:
    """Fail the check with ``message`` unless ``condition`` holds."""
    if not condition:
        raise SystemExit(f"FAILED: {message}")


def say(message: str) -> None:
    """Report a passed check."""
    sys.stdout.write(message + "\n")


def compose(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run ``docker compose`` for this project."""
    return subprocess.run([*COMPOSE, *args], capture_output=True, text=True, check=check)  # noqa: S603


def segments() -> list[tuple[int, str]]:
    """Return (size, path) of every MCAP segment in the sim container."""
    listing = compose(
        "exec", "-T", "sim", "find", "/recordings", "-name", "*.mcap", "-printf", "%s %p\\n"
    ).stdout
    found = []
    for line in listing.splitlines():
        size, path = line.split(" ", 1)
        found.append((int(size), path))
    return sorted(found, key=lambda item: item[1])


def closed_segments() -> list[str]:
    """Return closed segments (padded names), oldest first."""
    return [path for _, path in segments() if PADDED.search(path)]


def check_recordings() -> None:
    """Names, the cap, and the topics of a closed segment."""
    cap = int(os.environ["FLEET_SIM_RECORD_MAX_BYTES"])
    found = segments()
    sizes = [size for size, _ in found]
    total = sum(sizes)
    need(found, "no MCAP segments")
    need(total <= cap + max(sizes), f"recordings {total} B over the cap {cap} B")
    logs = compose("logs", "--no-color", "sim").stdout
    need("over the recording cap" in logs, "no segment was ever deleted")
    closed = closed_segments()
    need(closed, "no closed segment with a zero-padded name")
    # Housekeeping renames a closed segment within 5 s of the split: allow that much.
    for _ in range(3):
        unpadded = [p for _, p in segments() if not PADDED.search(p)]
        if len(unpadded) <= 1:
            break
        time.sleep(6)
    need(len(unpadded) <= 1, f"more than the open segment unpadded: {unpadded}")
    local = OUT / pathlib.Path(closed[-1]).name
    compose("cp", f"sim:{closed[-1]}", str(local))
    from mcap.reader import make_reader

    with local.open("rb") as stream:
        summary = make_reader(stream).get_summary()
    channels = {
        channel.topic: {
            "message_encoding": channel.message_encoding,
            "schema": summary.schemas[channel.schema_id].name
            if channel.schema_id in summary.schemas
            else None,
            "schema_bytes": len(summary.schemas[channel.schema_id].data)
            if channel.schema_id in summary.schemas
            else 0,
            "messages": summary.statistics.channel_message_counts.get(channel_id, 0),
        }
        for channel_id, channel in summary.channels.items()
    }
    (OUT / "channels.json").write_text(json.dumps(channels, indent=2, sort_keys=True))
    for topic in ("/scan", "/odom", "/clock", "/fleet_sim/source"):
        need(channels.get(topic, {}).get("messages"), f"{topic} not recorded in {local.name}")
    say(f"recordings ok: {len(found)} segments, {total} B (cap {cap} B), checked {local.name}")


async def _bagel() -> dict:
    from mcp import ClientSession
    from mcp.client.sse import sse_client

    port = os.environ["FLEET_SIM_MCP_PORT"]
    closed = closed_segments()
    robot = os.environ["FLEET_SIM_ROBOT"]
    async with sse_client(f"http://127.0.0.1:{port}/sse") as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            async def call(tool: str, **arguments: object) -> object:
                result = await session.call_tool(tool, arguments)
                need(not result.isError, f"{tool}: {result.content}")
                if result.structuredContent is not None:
                    return result.structuredContent.get("result", result.structuredContent)
                return [json.loads(c.text) for c in result.content]

            report = {"segments": len(closed), "nav_events": [], "by_segment": {}}
            path = closed[-1].replace("/recordings", CONTAINER_RECORDINGS, 1)
            description = json.dumps(await call("describe_data_source", path=path))
            for topic in ("/scan", "/fleet_sim/source"):
                need(topic in description, f"Bagel does not list {topic}")
            rows = await call(
                "query_messages",
                path=path,
                topic="/fleet_sim/source",
                sql_statement='SELECT "/fleet_sim/source".data AS data FROM "/fleet_sim/source"',
            )
            sources = [json.loads(row["data"]) for row in rows]
            need(sources, "no /fleet_sim/source messages")
            need(
                {s["mode"] for s in sources} == {"live"},
                "check failed: {s['mode'] for s in sources} == {'live'}",
            )
            need(
                {s["robot"] for s in sources} == {robot},
                "check failed: {s['robot'] for s in sources} == {robot}",
            )
            need(
                all(s["utc_ns"] > 0 and s["sim_ns"] > 0 for s in sources),
                "check failed: all(s['utc_ns'] > 0 and s['sim_ns'] > 0 for s in sources)",
            )
            report["source_messages"] = len(sources)
            for segment in closed:
                path = segment.replace("/recordings", CONTAINER_RECORDINGS, 1)
                description = json.dumps(await call("describe_data_source", path=path))
                if "/fleet_sim/nav_event" not in description:
                    continue
                rows = await call(
                    "query_messages",
                    path=path,
                    topic="/fleet_sim/nav_event",
                    sql_statement=(
                        'SELECT "/fleet_sim/nav_event".data AS data FROM "/fleet_sim/nav_event"'
                    ),
                )
                found = [json.loads(row["data"]) for row in rows]
                report["nav_events"].extend(found)
                report["by_segment"][pathlib.Path(segment).name] = found
            report["stream_status"] = await call("describe_stream_status")
            return report


def check_bagel() -> None:
    """Bagel reads the recordings over MCP."""
    report = asyncio.run(_bagel())
    events = report["nav_events"]
    need(events, "Bagel found no /fleet_sim/nav_event in the closed segments")
    terminal = [e for e in events if e["event"] == "terminal"]
    for event in events:
        need(
            event["schema"] == "bagel.fleet_sim.nav_event.v1",
            "check failed: event['schema'] == 'bagel.fleet_sim.nav_event.v1'",
        )
        need(
            re.fullmatch(r"[0-9a-f]{32}", event["goal_id"]),
            "check failed: re.fullmatch(r'[0-9a-f]{32}', event['goal_id'])",
        )
    # The newest session's first segment opens with its first goal's accepted event:
    # the recorder held the robot's topics before the first goal was sent.
    newest = sorted(n for n in report["by_segment"] if n.endswith("_00000.mcap"))
    need(newest, "no first segment of a session among the closed segments")
    first = sorted(report["by_segment"][newest[-1]], key=lambda e: e["sim_ns"])
    need(
        first and first[0]["event"] == "accepted",
        f"{newest[-1]} does not open with an accepted goal: {first[:1]}",
    )
    ids = [e["goal_id"] for e in terminal]
    need(len(ids) == len(set(ids)), "a goal has two terminal events")
    (OUT / "bagel.json").write_text(json.dumps(report, indent=2, sort_keys=True, default=str))
    say(
        f"bagel ok: {report['source_messages']} source messages in the newest closed segment, "
        f"{len(events)} nav events ({len(terminal)} terminal) in {report['segments']} segments"
    )


def check_identity(phase: str) -> None:
    """Check that the identity directory survives down and up."""
    if phase == "before":
        compose("exec", "-T", "bagel", "sh", "-c", f"echo e2e > {MARKER}")
    marker = compose("exec", "-T", "bagel", "cat", MARKER).stdout.strip()
    need(marker == "e2e", f"identity marker {marker!r}")
    owner = compose("exec", "-T", "bagel", "stat", "-c", "%U %a", IDENTITY).stdout.split()
    need(owner == ["ubuntu", "700"], f"identity directory {owner}")
    show = compose(
        "exec", "-T", "bagel", "uv", "run", "--no-sync", "python", "-m",
        "bagel_mcp.sink.publish.pairing_device", "--show", "--json",
        check=False,
    )  # fmt: skip
    need(show.returncode == 3, f"--show exited {show.returncode}: {show.stderr[-300:]}")  # noqa: PLR2004
    need(
        json.loads(show.stdout)["state"] == "none",
        "check failed: json.loads(show.stdout)['state'] == 'none'",
    )
    say(f"identity ok ({phase})")


def main() -> int:
    """Run one check."""
    OUT.mkdir(parents=True, exist_ok=True)
    what = sys.argv[1] if len(sys.argv) == 2 else ""  # noqa: PLR2004
    checks = {
        "recordings": check_recordings,
        "bagel": check_bagel,
        "identity-before": lambda: check_identity("before"),
        "identity-after": lambda: check_identity("after"),
    }
    if what not in checks:
        sys.stderr.write(__doc__)
        return 2
    checks[what]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
