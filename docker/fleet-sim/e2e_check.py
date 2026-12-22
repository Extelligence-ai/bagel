"""Check a running live robot (compose project from e2e_live.sh) end to end.

    python docker/fleet-sim/e2e_check.py recordings|bagel|identity-before|identity-after|replay

``recordings``: closed segments have zero-padded names, the recorder cap held (the total
is at most the cap plus one segment, and segments were deleted), and the robot's own
topics are in a closed segment, whose channels are written to ``OUT/channels.json``
(including whether the NavigateToPose status channel has a schema).
``bagel``: the robot's Bagel, over its MCP endpoint, describes a closed segment and
decodes ``/fleet_sim/source`` and ``/fleet_sim/nav_event`` from the recordings.
``identity-before`` / ``identity-after``: a marker written into the identity directory
before ``down`` is still there after ``up``, and the directory stays Bagel's, 0700; the
pairing show command runs (no enroll URL is configured, so it reports no status, exit 3).

``replay`` (with FLEET_SIM_COMPOSE_FILE=docker/fleet-sim/compose.replay.yaml): the replay's
own ``/fleet_sim/source`` says replay, names the played file and counts loops; the recorded
one arrives as ``/fleet_sim/recorded/source`` and still says live; the replay's Bagel has the
replay-... hostname and the replay build id, sees those topics through rosbridge, and
describes the replayed file.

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

COMPOSE = [
    "docker",
    "compose",
    "-f",
    os.environ.get("FLEET_SIM_COMPOSE_FILE", "docker/fleet-sim/compose.yaml"),
]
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


SQL = {
    topic: f'SELECT "{topic}".data AS data FROM "{topic}"'  # noqa: S608 - constant topics
    for topic in ("/fleet_sim/source", "/fleet_sim/nav_event")
}


class _Segments:
    """MCP reads of closed segments that the recording cap may prune mid-check."""

    def __init__(self, session: object) -> None:
        self.session = session

    async def call(self, tool: str, segment: str | None = None, **arguments: object) -> object:
        """Call a tool; None if it read ``segment`` and housekeeping pruned that file."""
        if segment is not None:
            arguments["path"] = segment.replace("/recordings", CONTAINER_RECORDINGS, 1)
        result = await self.session.call_tool(tool, arguments)
        if result.isError and segment and segment not in {p for _, p in segments()}:
            return None
        need(not result.isError, f"{tool}: {result.content}")
        if result.structuredContent is not None:
            return result.structuredContent.get("result", result.structuredContent)
        return [json.loads(c.text) for c in result.content]

    async def messages(self, segment: str, topic: str, required: tuple = ()) -> list | None:
        """Return decoded ``topic`` messages; None if pruned or ``topic`` is absent."""
        description = await self.call("describe_data_source", segment)
        if description is None:
            return None
        description = json.dumps(description)
        for listed in required:
            need(listed in description, f"Bagel does not list {listed}")
        if topic not in description:
            return None
        rows = await self.call("query_messages", segment, topic=topic, sql_statement=SQL[topic])
        return None if rows is None else [json.loads(row["data"]) for row in rows]


async def _bagel() -> dict:
    from mcp import ClientSession
    from mcp.client.sse import sse_client

    port = os.environ["FLEET_SIM_MCP_PORT"]
    closed = closed_segments()
    robot = os.environ["FLEET_SIM_ROBOT"]
    async with sse_client(f"http://127.0.0.1:{port}/sse") as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            reader = _Segments(session)
            report = {"segments": len(closed), "nav_events": [], "by_segment": {}}
            # The cap keeps pruning while this runs: skip segments deleted after the listing.
            sources = None
            required = ("/scan", "/fleet_sim/source")
            for segment in reversed(closed):
                sources = await reader.messages(segment, "/fleet_sim/source", required)
                if sources is not None:
                    break
            need(sources, "no /fleet_sim/source messages in any closed segment")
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
                found = await reader.messages(segment, "/fleet_sim/nav_event")
                if found is None:
                    continue
                report["nav_events"].extend(found)
                report["by_segment"][pathlib.Path(segment).name] = found
            report["stream_status"] = await reader.call("describe_stream_status")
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


def _echo_once(topic: str) -> dict:
    """Return the JSON in one ``std_msgs/msg/String`` message on ``topic`` (replay container)."""
    import yaml

    shell = (
        "source /opt/ros/jazzy/setup.bash && "
        f"timeout 30 ros2 topic echo --once --full-length {topic} std_msgs/msg/String"
    )
    echoed = compose("exec", "-T", "replay", "bash", "-c", shell, check=False)
    need(echoed.returncode == 0, f"no message on {topic}: {echoed.stderr[-300:]}")
    return json.loads(yaml.safe_load(echoed.stdout.split("---")[0])["data"])


async def _replay_bagel(port: str, played: str) -> tuple[object, object]:
    from mcp import ClientSession
    from mcp.client.sse import sse_client

    async with sse_client(f"http://127.0.0.1:{port}/sse") as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            results = []
            for tool, arguments in (
                ("list_live_topics", {"type_": "ros2.bridge", "host": "replay", "port": 9090}),
                ("describe_data_source", {"path": f"/home/ubuntu/data/replay/{played}"}),
            ):
                result = await session.call_tool(tool, arguments)
                need(not result.isError, f"{tool}: {result.content}")
                results.append(json.dumps([c.text for c in result.content]))
            return results[0], results[1]


def check_replay() -> None:
    """Check that a replay robot says replay everywhere it speaks."""
    robot = os.environ["FLEET_SIM_ROBOT"]
    own = _echo_once("/fleet_sim/source")
    need(own["mode"] == "replay", f"replay source mode {own['mode']!r}")
    need(own["robot"] == robot, f"replay source robot {own['robot']!r}")
    need(own["source_recording"].endswith(".mcap"), f"source_recording {own!r}")
    need(own["loop"] >= 2, f"loop {own['loop']!r}")  # noqa: PLR2004
    need(own["utc_ns"] > 0, "no UTC anchor")
    recorded = _echo_once("/fleet_sim/recorded/source")
    need(recorded["mode"] == "live", f"recorded source mode {recorded['mode']!r}")
    hostname = compose("exec", "-T", "bagel", "hostname").stdout.strip()
    need(hostname == robot, f"Bagel hostname {hostname!r}")
    build = compose("exec", "-T", "bagel", "printenv", "BAGEL_BUILD_ID").stdout.strip()
    need(build == "fleet-sim-replay", f"BAGEL_BUILD_ID {build!r}")
    # Bagel lists the bridge's topics once, at startup, so a player restart can leave the
    # played topics out of that snapshot. Check what the replay keeps up for its whole run:
    # its own label and the held topics; the echo above already showed the player playing.
    wanted = ("/fleet_sim/source", "/odom", "/amcl_pose", "/collision_monitor_state")
    topics, description = asyncio.run(
        _replay_bagel(os.environ["FLEET_SIM_MCP_PORT"], own["source_recording"])
    )
    for topic in wanted:
        need(topic in topics, f"Bagel does not see {topic} live")
    need("/scan" in description, "Bagel does not describe the replayed file")
    (OUT / "replay.json").write_text(json.dumps({"source": own, "recorded": recorded}, indent=2))
    say(f"replay ok: {robot}, loop {own['loop']}, playing {own['source_recording']}")


def main() -> int:
    """Run one check."""
    OUT.mkdir(parents=True, exist_ok=True)
    what = sys.argv[1] if len(sys.argv) == 2 else ""  # noqa: PLR2004
    checks = {
        "recordings": check_recordings,
        "bagel": check_bagel,
        "identity-before": lambda: check_identity("before"),
        "identity-after": lambda: check_identity("after"),
        "replay": check_replay,
    }
    if what not in checks:
        sys.stderr.write(__doc__)
        return 2
    checks[what]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
