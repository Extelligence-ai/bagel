"""Navigation scores from a recording: localization, stops, path following, goals.

Every score carries a status: ``ok`` (preferred inputs), ``degraded`` (a documented
fallback was used; ``note`` says which) or ``unavailable`` (``value`` is null and
``missing`` lists what would fix it). A score that cannot be computed is never zero.
"""

import bisect
import dataclasses
import math
import pathlib
import time
from collections.abc import Callable, Iterable

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator

from bagel_mcp.nav import frames
from bagel_mcp.nav.read import ROLES, ReadOptions, Recording, read

SCHEMA = "bagel.nav.scores.v1"
UNDECODABLE = "some messages could not be decoded"

SCORE_NAMES = (
    "goal_reached",
    "goals_reached_fraction",
    "time_to_goal_s",
    "path_dev_mean_m",
    "path_dev_p95_m",
    "path_dev_max_m",
    "path_length_ratio",
    "freeze_count",
    "freeze_seconds",
    "collision_stop_count",
    "collision_stop_seconds",
    "recovery_count",
    "loc_jump_count",
    "loc_jump_max_m",
    "loc_jump_max_deg",
    "loc_correction_per_m",
    "loc_error_rmse_m",
    "loc_error_max_m",
    "min_obstacle_distance_m",
)

# action_msgs/GoalStatus
EXECUTING, SUCCEEDED, CANCELED, ABORTED = 2, 4, 5, 6
TERMINAL = (SUCCEEDED, CANCELED, ABORTED)
STOP = 1  # nav2_msgs/CollisionMonitorState
RECOVERY_NODES = ("spin", "backup", "wait", "driveonheading")
BASE_FRAMES = ("base_footprint", "base_link")
MOVING = 1e-3  # a command above this is non-zero
MIN_TRAVEL_M = 0.1
SCAN_STALE_S = 1.0
MIN_COVERAGE = 0.95  # less data than this over the time measured is a partial result
EPSILON_S = 1e-6
ACCEPT_SLACK_S = 0.5
STAMP_SLACK_S = 0.1  # header stamps and the recorder's clock may differ this much
INFERRED_PLAN_LEAD_S = 1.0
JUMP_NOTE = (
    "A jump is a correction: a correct loop closure after odometry drift also jumps. "
    "Only loc_error_* separates localization breaking from localization fixing itself."
)


class Frames(BaseModel):
    """Frame names; ``base`` is detected from /tf when not given."""

    model_config = ConfigDict(extra="forbid")

    map: str = "map"
    odom: str = "odom"
    base: str | None = None


class NavConfig(BaseModel):
    """Thresholds, names and bounds used for scoring."""

    model_config = ConfigDict(extra="forbid")

    namespace: str = ""
    topics: dict[str, str] = Field(default_factory=dict)
    frames: Frames = Field(default_factory=Frames)
    jump_m: float = Field(0.10, gt=0)
    jump_deg: float = Field(5.0, gt=0)
    freeze_s: float = Field(2.0, gt=0)
    freeze_speed: float = Field(0.01, gt=0)
    freeze_yaw_rate: float = Field(0.02, gt=0)
    goal_tolerance: float = Field(0.25, gt=0)
    robot_radius: float | None = Field(None, ge=0)
    sample_hz: float = Field(10.0, gt=0, le=100)
    inferred_gap_s: float = Field(5.0, gt=0)
    cmd_stale_s: float = Field(0.5, gt=0)
    min_stop_s: float = Field(0.2, ge=0)
    max_messages: int = Field(5_000_000, gt=0)
    max_bytes: int = Field(4 * 1024**3, gt=0)
    max_duration_s: float = Field(86_400.0, gt=0)
    time_budget_s: float = Field(60.0, ge=0)
    # Moments before the localizer's first map -> odom, up to this long, are it starting
    # up, not localization missing: loc_error_* does not count them. AMCL stamps the
    # transform ahead by its transform_tolerance (1 s by default) and a recorder may match
    # its /tf writer late, so the first one can land seconds into a recording.
    localizer_start_s: float = Field(5.0, ge=0)

    @field_validator("topics")
    @classmethod
    def _known_roles(cls, topics: dict[str, str]) -> dict[str, str]:
        unknown = sorted(set(topics) - set(ROLES))
        if unknown:
            raise ValueError(f"unknown topic roles {unknown}; expected some of {sorted(ROLES)}")
        return topics


# -- results --------------------------------------------------------------------------


@dataclasses.dataclass
class Source:
    """What a group of scores was computed from."""

    used: list[str] = dataclasses.field(default_factory=list)
    missing: list[str] = dataclasses.field(default_factory=list)
    notes: list[str] = dataclasses.field(default_factory=list)
    degraded: bool = False

    def use(self, *topics: str | None) -> None:
        """Add topics that were read."""
        self.used += [t for t in topics if t and t not in self.used]

    def fallback(self, note: str, *missing: str) -> None:
        """Record that a fallback was used."""
        self.degraded = True
        self.notes.append(note)
        self.missing += [m for m in missing if m not in self.missing]

    def covering(self, share: float, what: str) -> "Source":
        """Return this source, degraded if ``what`` covers only part of the time."""
        partial = self.plus(Source())
        if share < MIN_COVERAGE:
            partial.fallback(f"{what} for only {share:.0%} of the time")
        return partial

    def plus(self, other: "Source") -> "Source":
        """Return both sources combined."""
        merged = Source(list(self.used), list(self.missing), list(self.notes), self.degraded)
        merged.use(*other.used)
        merged.missing += [m for m in other.missing if m not in merged.missing]
        merged.notes += other.notes
        merged.degraded |= other.degraded
        return merged

    def score(self, value: float | None, note: str | None = None) -> dict:
        """Return the report entry for a value computed from this source."""
        notes = self.notes + ([note] if note else [])
        entry: dict = {
            # Always a plain float: consumers reject NumPy scalar types.
            "value": None if value is None else round(float(value), 6),
            "status": "degraded" if self.degraded else "ok",
            "used": list(self.used),
        }
        if value is None:
            entry["status"] = "unavailable"
        if self.missing:
            entry["missing"] = list(self.missing)
        if notes:
            entry["note"] = "; ".join(notes)
        return entry


def _unavailable(names: Iterable[str], *missing: str, note: str | None = None) -> dict:
    return {name: Source(missing=list(missing)).score(None, note) for name in names}


class _BudgetError(Exception):
    pass


class _Clock:
    """The time budget of one group of scores."""

    def __init__(self, seconds: float) -> None:
        self.deadline = time.monotonic() + seconds

    def check(self) -> None:
        if time.monotonic() >= self.deadline:
            raise _BudgetError


# -- shared building blocks -------------------------------------------------------------


@dataclasses.dataclass
class Window:
    """One navigation goal (or, without action status, one stretch of commands)."""

    start: float
    end: float
    outcome: int | None = None
    inferred: bool = False

    @property
    def span(self) -> tuple[float, float]:
        """Return (start, end)."""
        return self.start, self.end


class Series:
    """Values over time, read as the newest one at or before a moment."""

    def __init__(self, rows: list[tuple], max_age: float = math.inf) -> None:
        """Take ``(seconds, value, ...)`` rows, already sorted by time."""
        self.rows = rows
        self.times = np.asarray([row[0] for row in rows], dtype=float)
        self.values = [row[1:] for row in rows]
        self.max_age = max_age

    def at(self, t: float) -> tuple | None:
        """Return the newest values at or before ``t``, unless older than ``max_age``."""
        index = int(np.searchsorted(self.times, t + 1e-6, side="right"))
        if not index or t - self.times[index - 1] > self.max_age:
            return None
        return self.values[index - 1]


class Context:
    """What the score families share: windows, poses, speed."""

    def __init__(self, recording: Recording, config: NavConfig) -> None:
        """Build the poses and windows of one recording."""
        self.rec = recording
        self.config = config
        self.events: list[dict] = []
        self.base = self._base_frame()
        self.odom_base, self.odom_source = self._odom_base()
        self.map_odom, self.map_source = self._map_odom()
        self.truth = frames.Track((t, pose) for t, pose in recording.get("truth"))
        self.odom = Series(recording.get("odom"), max_age=0.5)
        self.cmd = Series(recording.get("cmd"), max_age=config.cmd_stale_s)
        self.cmd_output = Series(recording.get("cmd"))  # the newest, however old
        self.cmd_input = Series(recording.get("cmd_smoothed"), max_age=config.cmd_stale_s)
        self.windows, self.window_source = self._windows()

    def topic(self, role: str) -> str | None:
        """Return the topic read for a role, if the recording has it."""
        return self.rec.topics.get(role)

    def wanted(self, role: str) -> str:
        """Return the topic name a role looks for."""
        return self.rec.wanted[role]

    # -- frames -------------------------------------------------------------------

    def _base_frame(self) -> str | None:
        if self.config.frames.base:
            return self.config.frames.base
        return next((name for name in BASE_FRAMES if name in self.rec.edges), None)

    def _odom_base(self) -> tuple[frames.Track, Source]:
        edge = self.rec.edges.get(self.base or "", [])
        if edge:
            source = Source()
            source.use(self.topic("tf"))
            return frames.Track(edge), source
        source = Source()
        source.use(self.topic("odom"))
        return frames.Track((t, pose) for t, pose, _, _ in self.rec.get("odom")), source

    def _map_odom(self) -> tuple[frames.Track, Source]:
        direct = self.rec.get("map_odom")
        source = Source()
        if direct:
            source.use(self.topic("tf"))
            return frames.Track(direct), source
        for role in ("amcl_pose", "rtabmap_pose"):
            derived = [
                (t, frames.compose(pose, frames.inverse(odom)))
                for t, pose in self.rec.get(role)
                if (odom := self.odom_base.interpolate(t)) is not None
            ]
            if derived:
                source.use(self.topic(role))
                source.fallback(f"map->odom derived from {self.topic(role)}", "/tf map->odom")
                return frames.Track(derived), source
        source.missing = ["/tf map->odom", self.wanted("amcl_pose")]
        return frames.Track(()), source

    def pose_map(self, t: float) -> frames.Pose | None:
        """Return the believed pose in the map frame."""
        correction = self.map_odom.latest(t + 1e-6)
        odom = self.odom_base.interpolate(t)
        if correction is None or odom is None:
            return None
        return frames.compose(correction, odom)

    def pose_in(self, frame: str, t: float) -> frames.Pose | None:
        """Return the robot's believed pose in ``frame``."""
        if frame == self.config.frames.map:
            return self.pose_map(t)
        if frame == self.config.frames.odom:
            return self.odom_base.interpolate(t)
        return None

    def speed(self, t: float) -> tuple[float, float] | None:
        """Return (speed, yaw rate) from /odom, else by differentiating odom -> base."""
        if len(self.odom.times):
            row = self.odom.at(t)
            return None if row is None else (row[1], row[2])
        a, b = self.odom_base.interpolate(t - 0.05), self.odom_base.interpolate(t + 0.05)
        if a is None or b is None:
            return None
        return frames.distance(a, b) / 0.1, frames.wrap_angle(b[2] - a[2]) / 0.1

    def speed_source(self) -> Source:
        """Return what :meth:`speed` reads from."""
        source = Source()
        if len(self.odom.times):
            source.use(self.topic("odom"))
        elif len(self.odom_base):
            source.use(self.topic("tf"))
        else:
            source.missing = [self.wanted("odom")]
        return source

    def samples(self, start: float, end: float) -> Iterable[float]:
        """Yield sample times from ``start`` to ``end``."""
        step = 1.0 / self.config.sample_hz
        for i in range(int((end - start) / step + 1e-6) + 1):
            yield round(start + i * step, 6)

    # -- navigation windows ---------------------------------------------------------

    def _windows(self) -> tuple[list[Window], Source]:
        source = Source()
        status_topics = [self.topic(r) for r in ("nav_status", "nav_through_status")]
        if any(status_topics):
            source.use(*status_topics)
            windows = goal_windows(self.rec.get("status"), self.rec.duration_s)
            if not windows:
                source.missing = ["a navigation goal"]
            return windows, source
        # What the planner asked for counts as much as what the monitor let through: a
        # stop that blocks the output for a while must stay inside the window.
        moving = sorted(
            t
            for key in ("cmd", "cmd_smoothed")
            for t, v, w in self.rec.get(key)
            if abs(v) > MOVING or abs(w) > MOVING
        )
        windows = []
        for t in moving:
            if windows and t - windows[-1].end <= self.config.inferred_gap_s:
                windows[-1].end = t
            else:
                windows.append(Window(t, t, inferred=True))
        source.use(self.topic("cmd_vel"), self.topic("cmd_vel_smoothed"))
        source.fallback("navigation windows inferred from commands", self.wanted("nav_status"))
        return windows, source


def goal_windows(rows: list[tuple], end_of_recording: float) -> list[Window]:
    """One window per goal id: first EXECUTING to first terminal status."""
    goals: dict[bytes, dict] = {}
    for t, goal_id, status, accepted in rows:
        goal = goals.setdefault(goal_id, {"start": None, "end": None, "outcome": None})
        if goal["end"] is not None:
            continue
        if status == EXECUTING and goal["start"] is None:
            goal["start"] = t
        elif status in TERMINAL:
            # A goal that finished before the recording began is still listed: skip it.
            if goal["start"] is None and accepted is not None and accepted >= -ACCEPT_SLACK_S:
                goal["start"] = accepted
            goal["end"], goal["outcome"] = t, status
    windows = [
        Window(
            g["start"], g["end"] if g["end"] is not None else end_of_recording, outcome=g["outcome"]
        )
        for g in goals.values()
        if g["start"] is not None
    ]
    return sorted(windows, key=lambda window: window.start)


def merged(windows: list[Window]) -> list[Window]:
    """Join windows that overlap, so that no moment is measured twice.

    A joined window ends, and succeeds or not, as whichever of them ends last.
    """
    joined: list[Window] = []
    for window in windows:  # sorted by start
        last = joined[-1] if joined else None
        if last is None or window.start >= last.end:
            joined.append(dataclasses.replace(window))
        elif window.end > last.end:
            last.end, last.outcome = window.end, window.outcome
    return joined


def _share(flags: Iterable[bool]) -> float:
    """Return the fraction of samples that had data."""
    seen = list(flags)
    return sum(seen) / len(seen) if seen else 0.0


def _covered(ctx: Context, start: float, end: float, clock: _Clock) -> float:
    """Return the fraction of a span with an odometry pose."""

    def known(t: float) -> bool:
        clock.check()
        return ctx.odom_base.interpolate(t) is not None

    return _share(known(t) for t in ctx.samples(start, end))


def _overlap(a0: float, a1: float, intervals: list[tuple[float, float]]) -> bool:
    return any(min(a1, b1) - max(a0, b0) > EPSILON_S for b0, b1 in intervals)


def _runs(flags: Iterable[tuple[float, bool]]) -> Iterable[tuple[float, float | None]]:
    """Yield ``(start, end)`` of each run of True; ``end`` is None if it never ends."""
    start = None
    for t, flag in flags:
        if flag and start is None:
            start = t
        elif not flag and start is not None:
            yield start, t
            start = None
    if start is not None:
        yield start, None


# -- (a) localization ---------------------------------------------------------------

LOC_STEPS = ("loc_jump_count", "loc_jump_max_m", "loc_jump_max_deg")
LOC_ERROR = ("loc_error_rmse_m", "loc_error_max_m")


def localization(ctx: Context, clock: _Clock) -> dict:
    """Jumps and drift of map -> odom, and the error against ground truth."""
    if not len(ctx.map_odom):
        names = (*LOC_STEPS, "loc_correction_per_m", *LOC_ERROR)
        return _unavailable(names, *ctx.map_source.missing)
    source = ctx.map_source.plus(ctx.odom_source)
    largest_m = largest_deg = total = 0.0
    jumps = unplaced = 0
    track = ctx.map_odom
    for i in range(1, len(track)):
        clock.check()
        t, old, new = track.times[i], track.poses[i - 1], track.poses[i]
        # The step is how far the update moved the robot, not the odom frame's origin.
        robot = ctx.odom_base.interpolate(t)
        unplaced += robot is None
        step = (
            0.0
            if robot is None
            else frames.distance(frames.compose(new, robot), frames.compose(old, robot))
        )
        turn = abs(math.degrees(frames.wrap_angle(new[2] - old[2])))
        total += step
        largest_m, largest_deg = max(largest_m, step), max(largest_deg, turn)
        if step > ctx.config.jump_m or turn > ctx.config.jump_deg:
            jumps += 1
            ctx.events.append(
                {"kind": "loc_jump", "t0": t, "t1": t, "step_m": step, "step_deg": turn}
            )
    result = {
        name: source.score(value, JUMP_NOTE)
        for name, value in zip(LOC_STEPS, (jumps, largest_m, largest_deg), strict=True)
    }
    travel = _travel(ctx, 0.0, ctx.rec.duration_s, clock)
    share = _covered(ctx, 0.0, ctx.rec.duration_s, clock)
    if travel is None or travel < MIN_TRAVEL_M or share < MIN_COVERAGE:
        note = "no distance travelled"
        if share < MIN_COVERAGE:
            note = f"odometry for only {share:.0%} of the time"
        result |= _unavailable(("loc_correction_per_m",), ctx.wanted("odom"), note=note)
    else:
        result["loc_correction_per_m"] = source.score(total / travel)
    if unplaced:
        names = ("loc_jump_count", "loc_jump_max_m", "loc_correction_per_m")
        note = f"no robot pose at {unplaced} map->odom updates"
        result |= _unavailable(names, ctx.wanted("odom"), note=note)
    return result | _localization_error(ctx, source, clock)


def _localization_error(ctx: Context, source: Source, clock: _Clock) -> dict:
    errors = []
    samples = 0
    if len(ctx.truth):
        # The whole recording is the denominator, truth for part of it is partial; but the
        # first moments before the localizer's first update are it starting up.
        start = min(ctx.map_odom.times[0], ctx.config.localizer_start_s)
        for t in ctx.samples(start, ctx.rec.duration_s):
            clock.check()
            samples += 1
            believed, true = ctx.pose_map(t), ctx.truth.interpolate(t)
            if believed is not None and true is not None:
                errors.append(frames.distance(believed, true))
    if not errors:
        return _unavailable(LOC_ERROR, ctx.wanted("truth"))
    measured = source.plus(Source(used=[ctx.topic("truth")]))
    measured = measured.covering(len(errors) / samples, "a believed pose")
    rmse = float(np.sqrt(np.mean(np.square(errors))))
    return {
        "loc_error_rmse_m": measured.score(rmse),
        "loc_error_max_m": measured.score(float(max(errors))),
    }


def _travel(ctx: Context, start: float, end: float, clock: _Clock) -> float | None:
    """Return the odometry distance travelled between two moments."""
    total, previous, seen = 0.0, None, False
    for t in ctx.samples(start, end):
        clock.check()
        pose = ctx.odom_base.interpolate(t)
        if pose is not None and previous is not None:
            total += frames.distance(previous, pose)
        previous = pose  # a dropout breaks the path: nothing is added across it
        seen = seen or pose is not None
    return total if seen else None


# -- (b) stops and freezes -----------------------------------------------------------

COLLISION = ("collision_stop_count", "collision_stop_seconds")
FREEZE = ("freeze_count", "freeze_seconds")


@dataclasses.dataclass
class Stops:
    """Collision monitor STOP intervals, and where they came from."""

    intervals: list[tuple[float, float, str]] | None  # None: no source
    source: Source


def collision_stops(ctx: Context) -> Stops:
    """STOP intervals: the state topic, else the velocities, else the monitor's log."""
    rec, end = ctx.rec, ctx.rec.duration_s
    state = ctx.wanted("collision_state")
    if ctx.topic("collision_state"):
        source = Source()
        source.use(ctx.topic("collision_state"))
        polygons = Series(rec.get("collision"))
        flags = ((row[0], row[1] == STOP) for row in rec.get("collision"))
        intervals = [(a, end if b is None else b, polygons.at(a)[1]) for a, b in _runs(flags)]
        return Stops(intervals, source)
    source = Source()
    if ctx.topic("cmd_vel_smoothed") and ctx.topic("cmd_vel"):
        source.use(ctx.topic("cmd_vel_smoothed"), ctx.topic("cmd_vel"))
        source.fallback("stops inferred: input velocity non-zero, output zero", state)
        commanded = [row[0] for row in rec.get("cmd_smoothed")]
        if ctx.windows and not _any_within(commanded, ctx.windows):
            source.missing = [state]
            return Stops(None, source)
        verdicts = _verdicts(ctx)
        asked = [stopped is not None for _, stopped, moving in verdicts if moving]
        if asked and not any(asked):
            source.missing = [ctx.wanted("cmd_vel")]
            return Stops(None, source)
        if asked:
            source = source.covering(_share(asked), "the output velocity")
        flags = ((t, stopped is True) for t, stopped, _ in verdicts)
        intervals = [(a, end if b is None else b, "") for a, b in _runs(flags)]
        return Stops([i for i in intervals if i[1] - i[0] >= ctx.config.min_stop_s], source)
    if rec.get("rosout"):
        source.use(ctx.topic("rosout"))
        source.fallback("stops inferred from the collision monitor's log lines", state)
        flags = (
            (t, text.startswith("Robot to stop"))
            for t, text in rec.get("rosout")
            if text.startswith("Robot to ")
        )
        return Stops([(a, end if b is None else b, "") for a, b in _runs(flags)], source)
    source.missing = [state]
    return Stops(None, source)


def _any_within(times: list[float], windows: list[Window]) -> bool:
    """Whether any of the (sorted) times falls inside a window."""
    for window in windows:
        first = bisect.bisect_left(times, window.start)
        if first < len(times) and times[first] <= window.end:
            return True
    return False


def _is_motion(v: float, w: float) -> bool:
    return abs(v) > MOVING or abs(w) > MOVING


def _verdicts(ctx: Context) -> list[tuple[float, bool | None, bool]]:
    """Return (moment, stopped, asked to move), whenever either velocity changed.

    The input also counts as changed when it goes quiet: a stale input asks for
    nothing. ``stopped`` is None when motion was asked and the output is unknown.
    """
    asked = ctx.cmd_input
    moments = {t for t, *_ in asked.rows} | {t for t, *_ in ctx.rec.get("cmd")}
    moments |= {t + ctx.config.cmd_stale_s + EPSILON_S for t, *_ in asked.rows}
    verdicts = []
    for t in sorted(moments):
        wanted = asked.at(t)
        moving = wanted is not None and _is_motion(*wanted)
        verdicts.append((t, _stopped(ctx, t) if moving else False, moving))
    return verdicts


def _stopped(ctx: Context, t: float) -> bool | None:
    """Whether the robot was held back at ``t``, given that motion was asked of the monitor.

    The monitor publishes zeros when it stops the robot and then goes quiet, so
    silence after a zero is a stop. Silence after anything else is unknown (None).
    """
    out = ctx.cmd_output.at(t)
    if out is None:
        return None
    if not _is_motion(out[0], out[1]):
        return True
    return False if ctx.cmd.at(t) is not None else None


def collisions(ctx: Context, stops: Stops, clock: _Clock) -> dict:
    """Count and total the STOP stretches inside navigation windows."""
    if stops.intervals is None:
        return _unavailable(COLLISION, *stops.source.missing)
    source = stops.source
    spans = [w.span for w in merged(ctx.windows)]
    if spans:
        source = source.plus(ctx.window_source)
    else:
        spans = [(0.0, ctx.rec.duration_s)]
    count, seconds = 0, 0.0
    for start, end, polygon in stops.intervals:
        clock.check()
        inside = [min(end, b) - max(start, a) for a, b in spans]
        inside = [length for length in inside if length > EPSILON_S]
        if inside:
            count += 1
            seconds += sum(inside)
            ctx.events.append(
                {"kind": "collision_stop", "t0": start, "t1": end, "polygon": polygon}
            )
    return {
        "collision_stop_count": source.score(count),
        "collision_stop_seconds": source.score(float(seconds)),
    }


def recovery_intervals(ctx: Context) -> list[tuple[float, float]]:
    """When recovery behaviours ran, as far as the recording says."""
    intervals = []
    started: dict[str, float] = {}
    for t, node, previous, current in ctx.rec.get("bt_log"):
        if node.lower() not in RECOVERY_NODES:
            continue
        if current == "RUNNING" and previous != "RUNNING":
            started[node] = t
        elif node in started and current != "RUNNING":
            intervals.append((started.pop(node), t))
    intervals += [(begun, ctx.rec.duration_s) for begun in started.values()]  # still running
    for key in ("spin_status", "backup_status", "wait_status"):
        intervals += [(w.start, w.end) for w in goal_windows(ctx.rec.get(key), ctx.rec.duration_s)]
    counts: dict[bytes, int] = {}
    for t, goal_id, count in ctx.rec.get("feedback"):
        if count > counts.get(goal_id, 0):
            intervals.append((t - 1.0, t))
        counts[goal_id] = max(count, counts.get(goal_id, 0))
    return intervals


def freezes(ctx: Context, stops: Stops, clock: _Clock) -> dict:
    """Stretches inside a navigation window where the robot neither moves nor turns."""
    speed = ctx.speed_source()
    if speed.missing or not ctx.windows:
        return _unavailable(FREEZE, *speed.missing, *ctx.window_source.missing)
    source = speed.plus(ctx.window_source)
    if stops.intervals is not None:
        source = source.plus(stops.source)
    recoveries = recovery_intervals(ctx)
    found = []
    measured: list[bool] = []
    for window in merged(ctx.windows):

        def still(t: float) -> bool:
            clock.check()
            twist = ctx.speed(t)
            measured.append(twist is not None)
            return (
                twist is not None
                and abs(twist[0]) < ctx.config.freeze_speed
                and abs(twist[1]) < ctx.config.freeze_yaw_rate
            )

        for start, end in _runs((t, still(t)) for t in ctx.samples(window.start, window.end)):
            if end is None and window.outcome == SUCCEEDED:  # settling on the goal
                continue
            stop = window.end if end is None else end
            if stop - start >= ctx.config.freeze_s - EPSILON_S:
                found.append((start, stop))
    share = _share(measured)
    if not share:
        note = "no speed during a goal"
        return _unavailable(FREEZE, ctx.wanted("odom"), note=note)
    source = source.covering(share, "speed")
    for start, end in found:
        cause = _freeze_cause(ctx, stops, recoveries, start, end)
        ctx.events.append({"kind": "freeze", "t0": start, "t1": end, "cause": cause})
    return {
        "freeze_count": source.score(len(found)),
        "freeze_seconds": source.score(float(sum(end - start for start, end in found))),
    }


def _freeze_cause(ctx: Context, stops: Stops, recoveries: list, start: float, end: float) -> str:
    if stops.intervals and _overlap(start, end, [(a, b) for a, b, _ in stops.intervals]):
        return "collision_monitor"
    if _overlap(start, end, recoveries):
        return "recovery"
    if not ctx.topic("cmd_vel"):
        return "unknown"
    commands = [ctx.cmd.at(t) for t in ctx.samples(start, end)]
    moving = sum(c is not None and (abs(c[0]) > MOVING or abs(c[1]) > MOVING) for c in commands)
    if moving > len(commands) / 2:
        return "not_moving"
    return "controller" if stops.intervals is not None else "unknown"


def recovery(ctx: Context) -> dict:
    """Recovery behaviours run: action feedback, else the behaviour tree, else statuses."""
    source = Source()
    rec = ctx.rec
    if rec.get("feedback"):
        source.use(ctx.topic("nav_feedback"), ctx.topic("nav_through_feedback"))
        first: dict[bytes, int] = {}
        most: dict[bytes, int] = {}
        for _, goal_id, count in rec.get("feedback"):
            first.setdefault(goal_id, count)
            most[goal_id] = max(count, most.get(goal_id, 0))
        # A goal already running when the recording began may carry earlier recoveries.
        earlier = sum(first.values())
        note = f"{earlier} recoveries counted before the first feedback are not included"
        total = sum(most.values()) - earlier
        if earlier:
            source.fallback(note)
        return {"recovery_count": source.score(total)}
    wanted = ctx.wanted("nav_feedback")
    if ctx.topic("bt_log"):
        source.use(ctx.topic("bt_log"))
        source.fallback("counted from behaviour tree transitions", wanted)
        started = sum(
            node.lower() in RECOVERY_NODES and current == "RUNNING" and previous != "RUNNING"
            for _, node, previous, current in rec.get("bt_log")
        )
        return {"recovery_count": source.score(started)}
    roles = [r for r in ("spin_status", "backup_status", "wait_status") if ctx.topic(r)]
    if roles:
        source.use(*(ctx.topic(r) for r in roles))
        source.fallback("counted from the recovery actions' goals", wanted)
        # goal_windows leaves out goals that finished before the recording began.
        goals = sum(len(goal_windows(rec.get(r), rec.duration_s)) for r in roles)
        return {"recovery_count": source.score(goals)}
    return _unavailable(("recovery_count",), wanted)


# -- (c) path deviation ----------------------------------------------------------------

PATH = ("path_dev_mean_m", "path_dev_p95_m", "path_dev_max_m")


@dataclasses.dataclass
class Plans:
    """The planner's paths, and which topic they came from."""

    role: str | None
    rows: list[tuple]  # (t, frame, points)

    def between(self, window: Window) -> list[tuple]:
        """Return the plans published for a window's goal.

        A reported goal is planned after it starts; an inferred window starts at the
        first command, which the plan precedes.
        """
        early = INFERRED_PLAN_LEAD_S if window.inferred else STAMP_SLACK_S
        return [row for row in self.rows if window.start - early <= row[0] <= window.end]


def plans(ctx: Context) -> Plans:
    """Choose the plan topic: the global plan, else the controller's copy of it."""
    for role in ("plan", "received_plan", "transformed_plan"):
        if ctx.rec.get(role):
            return Plans(role, ctx.rec.get(role))
    return Plans(None, [])


def path_following(ctx: Context, planned: Plans, clock: _Clock) -> dict:
    """Distance from the latest plan, and distance travelled over the first plan's length."""
    names = (*PATH, "path_length_ratio")
    if planned.role is None or not ctx.windows:
        missing = [] if planned.role else [ctx.wanted("plan")]
        return _unavailable(names, *missing, *ctx.window_source.missing)
    source = ctx.window_source.plus(ctx.odom_source)
    source.use(ctx.topic(planned.role))
    if planned.role != "plan":
        source.fallback(f"plan taken from {ctx.topic(planned.role)}", ctx.wanted("plan"))
    deviations: list[float] = []
    ratios: list[float] = []
    used_frames: set[str] = set()
    expected = 0  # samples that had a plan to be compared with
    driven: list[float] = []  # share of each window with odometry
    for window in ctx.windows:
        current = _in_fixed_frame(ctx, planned.between(window))
        if not current:
            expected += sum(1 for _ in ctx.samples(*window.span))
            continue
        driven.append(_covered(ctx, window.start, window.end, clock))
        expected += sum(t >= current[0][0] - STAMP_SLACK_S for t in ctx.samples(*window.span))
        for frame, distance in _deviations(ctx, current, window, clock):
            used_frames.add(frame)
            deviations.append(distance)
        length = frames.path_length(frames.polyline(current[0][2]))
        travel = _travel(ctx, window.start, window.end, clock)
        if length > MIN_TRAVEL_M and travel is not None and driven[-1] >= MIN_COVERAGE:
            ratios.append(travel / length)
    if ctx.config.frames.map in used_frames:
        source = source.plus(ctx.map_source)
    if not deviations:
        frame = planned.rows[0][1]
        missing = ctx.map_source.missing if frame == ctx.config.frames.map else []
        note = f"no robot pose in the plan's frame '{frame}' during a goal"
        return _unavailable(names, *missing, note=note)
    source = source.covering(min(1.0, len(deviations) / expected), "a plan and a robot pose")
    values = (np.mean(deviations), np.percentile(deviations, 95), np.max(deviations))
    result = {name: source.score(float(value)) for name, value in zip(PATH, values, strict=True)}
    if planned.role == "transformed_plan" or not ratios:
        result |= _unavailable(("path_length_ratio",), ctx.wanted("plan"))
    else:
        result["path_length_ratio"] = source.score(float(np.mean(ratios)))
    return result


def _in_fixed_frame(ctx: Context, rows: list[tuple]) -> list[tuple]:
    """Move plans given in the base frame to odom, where the robot was when each was sent."""
    fixed = []
    for t, frame, points in rows:
        if frame != ctx.base and frame not in BASE_FRAMES:
            fixed.append((t, frame, points))
        elif (pose := ctx.odom_base.interpolate(t)) is not None:
            moved = [frames.compose(pose, (x, y, 0.0))[:2] for x, y in points]
            fixed.append((t, ctx.config.frames.odom, moved))
    return fixed


def _deviations(
    ctx: Context, current: list[tuple], window: Window, clock: _Clock
) -> Iterable[tuple[str, float]]:
    """Yield (plan frame, distance from the latest plan) at each sample of a window."""
    latest = Series(current)
    lines: dict[int, np.ndarray] = {}
    for t in ctx.samples(window.start, window.end):
        clock.check()
        row = latest.at(t)
        if row is None:
            continue
        frame, points = row
        pose = ctx.pose_in(frame, t)
        if pose is None:
            continue
        line = lines.setdefault(id(points), frames.polyline(points))
        yield frame, frames.polyline_distance(pose, line)


# -- (d) time to goal and (e) goal reached ---------------------------------------------

GOALS = ("goal_reached", "goals_reached_fraction")


@dataclasses.dataclass
class Arrival:
    """How one window ended."""

    reached: bool
    seconds: float | None
    verified: bool


def goals(ctx: Context, planned: Plans, clock: _Clock) -> dict:
    """Whether each goal was reached, and how long it took."""
    names = (*GOALS, "time_to_goal_s")
    if not ctx.windows:
        return _unavailable(names, *ctx.window_source.missing)
    source = Source().plus(ctx.window_source)
    pose, pose_source = _judging_pose(ctx)
    arrivals, unknown = _arrivals(ctx, planned, pose, source, clock)
    if not arrivals:
        missing = [*ctx.window_source.missing, ctx.wanted("goal_pose"), *pose_source.missing]
        return _unavailable(names, *missing)
    if any(a.verified for a in arrivals):
        source = source.plus(pose_source)
    if not all(a.verified for a in arrivals):
        source.fallback("goal position not verified: no goal or pose to compare")
    if unknown:
        total = unknown + len(arrivals)
        note = f"{unknown} of {total} goal windows have no goal or pose to judge them"
        result = _unavailable(GOALS, ctx.wanted("goal_pose"), note=note)
    else:
        fraction = sum(a.reached for a in arrivals) / len(arrivals)
        result = {
            "goal_reached": source.score(float(fraction == 1.0)),
            "goals_reached_fraction": source.score(float(fraction)),
        }
    times = [a.seconds for a in arrivals if a.reached and a.seconds is not None]
    if not times:
        result |= _unavailable(("time_to_goal_s",), note="no goal was reached")
    else:
        all_timed = len(times) == len(arrivals) and not unknown
        partial = None if all_timed else "mean over the goals known to be reached"
        result["time_to_goal_s"] = source.score(float(np.mean(times)), partial)
    return result


Where = Callable[[str, float], frames.Pose | None]


def _arrivals(
    ctx: Context, planned: Plans, pose: "Where | None", source: Source, clock: _Clock
) -> tuple[list[Arrival], int]:
    """Judge each window; return the arrivals and how many could not be judged."""
    arrivals: list[Arrival] = []
    unknown = 0  # windows with no goal, or no pose, to judge them by
    for index, window in enumerate(ctx.windows):
        clock.check()
        goal = _goal_of(ctx, planned, index, source)
        if goal is not None and len(ctx.truth) and goal[0] != ctx.config.frames.map:
            source.fallback(f"believed pose used for a goal in '{goal[0]}': truth is in map")
        if not window.inferred:
            arrivals.append(_reported_arrival(ctx, pose, goal, window))
            continue
        later = ctx.windows[index + 1 :]
        until = later[0].start if later else ctx.rec.duration_s
        arrival = None
        if goal is not None and pose is not None:
            arrival = _inferred_arrival(ctx, pose, goal, (window.start, until), clock)
        if arrival is None:
            unknown += 1
        else:
            arrivals.append(arrival)
    return arrivals, unknown


def _judging_pose(ctx: Context) -> tuple[Where | None, Source]:
    """Ground truth (map coordinates) when recorded, else the robot's believed pose."""
    if len(ctx.truth):

        def true_pose(frame: str, t: float) -> frames.Pose | None:
            if frame == ctx.config.frames.map:
                return ctx.truth.interpolate(t)
            return ctx.pose_in(frame, t)  # truth is in map coordinates only

        return true_pose, Source(used=[ctx.topic("truth")])
    if len(ctx.odom_base):
        return ctx.pose_in, ctx.map_source.plus(ctx.odom_source)
    return None, Source()


def published_goal(
    rows: list[tuple], window: Window, previous: Window | None
) -> tuple[str, tuple[float, float]] | None:
    """Return the (frame, point) published for ``window``'s goal, if one was.

    A goal is normally published just before it starts, so the last publication up to
    the start wins; failing that, the first one while the window runs. Anything up to
    the previous window's start belongs to an earlier goal.
    """
    after = previous.start if previous else -math.inf
    near = [
        row
        for row in rows
        if max(window.start - 2, after + EPSILON_S) <= row[0]
        and row[0] <= min(window.start + 1, window.end)
    ]
    before = [row for row in near if row[0] <= window.start + STAMP_SLACK_S]
    chosen = before[-1] if before else near[0] if near else None
    return None if chosen is None else (chosen[1], chosen[2])


def _goal_of(
    ctx: Context, planned: Plans, index: int, source: Source
) -> tuple[str, tuple[float, float]] | None:
    """Return (frame, point): the published goal, else the end of the first plan."""
    window = ctx.windows[index]
    previous = ctx.windows[index - 1] if index else None
    published = published_goal(ctx.rec.get("goal_pose"), window, previous)
    if published:
        source.use(ctx.topic("goal_pose"))
        return published
    current = _in_fixed_frame(ctx, planned.between(window))
    if planned.role in ("plan", "received_plan") and current and current[0][2]:
        source.use(ctx.topic(planned.role))
        return current[0][1], current[0][2][-1]
    return None


def _reported_arrival(
    ctx: Context, pose: Where | None, goal: tuple | None, window: Window
) -> Arrival:
    succeeded = window.outcome == SUCCEEDED
    seconds = window.end - window.start
    if not succeeded:
        return Arrival(reached=False, seconds=None, verified=True)
    where = pose(goal[0], window.end) if pose is not None and goal is not None else None
    if where is None:
        return Arrival(reached=True, seconds=seconds, verified=False)
    miss = frames.distance(where, goal[1])
    if miss <= ctx.config.goal_tolerance:
        return Arrival(reached=True, seconds=seconds, verified=True)
    true_miss = len(ctx.truth) and goal[0] == ctx.config.frames.map
    kind = "believed_success" if true_miss else "success_outside_tolerance"
    ctx.events.append({"kind": kind, "t0": window.end, "t1": window.end, "distance_m": miss})
    return Arrival(reached=False, seconds=None, verified=True)


def _inferred_arrival(
    ctx: Context, pose: Where, goal: tuple, span: tuple[float, float], clock: _Clock
) -> Arrival | None:
    """Reached at the first moment the robot is at rest, not turning, within tolerance of the goal.

    None if at no moment there was a pose and a speed to judge by.
    """
    compared = False
    for t in ctx.samples(*span):
        clock.check()
        where, twist = pose(goal[0], t), ctx.speed(t)
        if where is None or twist is None:
            continue
        compared = True
        near = frames.distance(where, goal[1]) <= ctx.config.goal_tolerance
        at_rest = abs(twist[0]) < ctx.config.freeze_speed
        at_rest = at_rest and abs(twist[1]) < ctx.config.freeze_yaw_rate
        if near and at_rest:
            return Arrival(reached=True, seconds=t - span[0], verified=True)
    return Arrival(reached=False, seconds=None, verified=True) if compared else None


# -- supporting: obstacle distance ------------------------------------------------------


def obstacles(ctx: Context, clock: _Clock) -> dict:
    """Closest laser return during navigation, less the robot's radius."""
    name = ("min_obstacle_distance_m",)
    missing = [] if ctx.config.robot_radius is not None else ["config robot_radius"]
    if not ctx.rec.get("scan"):
        missing.append(ctx.wanted("scan"))
    if missing or not ctx.windows:
        return _unavailable(name, *missing, *ctx.window_source.missing)
    source = Source().plus(ctx.window_source)
    source.use(ctx.topic("scan"))
    inside = []
    for t, closest in ctx.rec.get("scan"):
        clock.check()
        if any(w.start <= t <= w.end for w in ctx.windows):
            inside.append(closest)
    if not inside:
        return _unavailable(name, ctx.wanted("scan"), note="no scan during a goal")
    scanned = Series(ctx.rec.get("scan"), max_age=SCAN_STALE_S)
    share = _share(scanned.at(t) is not None for w in ctx.windows for t in ctx.samples(*w.span))
    source = source.covering(share, "scans")
    return {name[0]: source.score(float(min(inside)) - ctx.config.robot_radius)}


# -- report -----------------------------------------------------------------------------


def _within_budget(config: NavConfig, names: Iterable[str], family: Callable) -> dict:
    try:
        return family(_Clock(config.time_budget_s))
    except _BudgetError:
        return _unavailable(names, note="exceeded the per-score time budget")


def _mark_unreadable(entry: dict, unreadable: set[str]) -> None:
    """Degrade a score computed from a topic that was only partly readable."""
    partial = sorted(unreadable.intersection(entry["used"]))
    if partial and entry["value"] is not None:
        entry["status"] = "degraded"
        notes = [entry.get("note"), f"{', '.join(partial)}: {UNDECODABLE}"]
        entry["note"] = "; ".join(filter(None, notes))


def score(path: str | pathlib.Path, config: NavConfig | None = None) -> dict:
    """Return the ``bagel.nav.scores.v1`` report for the recording at ``path``.

    A missing topic makes scores ``degraded`` or ``unavailable``; it is never an error.

    Raises:
        RecordingError: If ``path`` is not a readable recording.
        RecordingTooLargeError: If it exceeds a configured bound.

    """
    config = config or NavConfig()
    options = ReadOptions(
        max_messages=config.max_messages,
        max_bytes=config.max_bytes,
        max_duration_s=config.max_duration_s,
        topics=config.topics,
        namespace=config.namespace,
        map_frame=config.frames.map,
        odom_frame=config.frames.odom,
        base_frame=config.frames.base,
    )
    rec = read(path, options)
    ctx = Context(rec, config)
    stops = collision_stops(ctx)
    planned = plans(ctx)
    loc_names = (*LOC_STEPS, "loc_correction_per_m", *LOC_ERROR)
    families = (
        (loc_names, lambda clock: localization(ctx, clock)),
        (COLLISION, lambda clock: collisions(ctx, stops, clock)),
        (FREEZE, lambda clock: freezes(ctx, stops, clock)),
        (("recovery_count",), lambda _: recovery(ctx)),
        ((*PATH, "path_length_ratio"), lambda clock: path_following(ctx, planned, clock)),
        ((*GOALS, "time_to_goal_s"), lambda clock: goals(ctx, planned, clock)),
        (("min_obstacle_distance_m",), lambda clock: obstacles(ctx, clock)),
    )
    results: dict = {}
    for names, family in families:
        results |= _within_budget(config, names, family)
    for entry in results.values():
        _mark_unreadable(entry, rec.unreadable)
    events = [
        {k: round(v, 3) if isinstance(v, float) else v for k, v in event.items()}
        for event in sorted(ctx.events, key=lambda e: (e["t0"], e["kind"]))
    ]
    report = {
        "schema": SCHEMA,
        "source": {"sha256": rec.sha256, "duration_s": rec.duration_s, "clock": rec.clock},
        "frames": {"map": config.frames.map, "odom": config.frames.odom, "base": ctx.base},
        "scores": {name: results[name] for name in SCORE_NAMES},
        "events": events,
        "config": config.model_dump(mode="json"),
    }
    notes = rec.notes + [f"{topic}: {UNDECODABLE}" for topic in sorted(rec.unreadable)]
    if notes:
        report["notes"] = notes
    return report
