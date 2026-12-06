"""Pure fleet event engine: predicates, rings, debounce, suppression, envelopes.

Fleet step 8, Task 5.

Mirrors `RouterCore`'s role for the router thread: no I/O, no threads, no
clock of its own -- callers pass `t`/`now` and drive `offer()`/`flush()`.
Task 7's emitter thread owns the clock, the artifact write, and publishing.

`validate_predicates` reuses `live.evaluate_predicate` with an empty `{}`
message to probe each rule's predicate at service start (an all-null one-row
relation), so a bad topic or a broken predicate (syntax error, unknown
column) surfaces as a `StreamConfigError` at `FleetService.start()` rather
than silently failing (or crashing the tap) on the first live message.

`EventEngine.offer` reuses `live.LiveEventTrigger` verbatim, per rule, for
the rising-edge + post-window + debounce logic -- that piece is already unit
tested in `test/pipeline/test_live.py`. What's new here: a per-topic ring
buffer of recent samples (rules sharing a topic share one ring, since a
firing's window is just a slice of that ring), a rolling-60s suppression gate
per rule, and the binding event envelope (`build_event_payload`).

Only `bagel_mcp.pipeline.live` (duckdb/pyarrow -- core, not optional) is imported
at module scope. Never `paho`/`cryptography` here -- see
`test_events_module_does_not_import_paho_or_cryptography_eagerly`.
"""

import bisect
import json
import logging
import pathlib
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace

import pyarrow as pa

from bagel_mcp.pipeline import live
from bagel_mcp.sink.publish import StreamConfigError
from bagel_mcp.sink.publish.artifacts import ArtifactStore
from bagel_mcp.sink.publish.config import EventRule
from bagel_mcp.sink.publish.health import HealthInputs, HealthSnapshot, build_health_report
from bagel_mcp.sink.publish.provenance import build_provenance
from bagel_mcp.sink.publish.router import SampleQueue
from bagel_mcp.sink.publish.spool import Spool, SpoolError

logger = logging.getLogger(__name__)

HEALTH_SOURCE_TOPIC = "internal:health"

SUPPRESSION_WINDOW_SECONDS = 60.0
RING_SLACK_SECONDS = 5.0
# Firings whose events-lane append failed are held in memory and retried on
# later ticks. After each batch's append attempt, anything beyond this many is
# dropped oldest first (logged at ERROR), so a long disk-full outage cannot grow
# memory without bound; one batch may exceed it until that attempt has run.
MAX_UNSPOOLED_FIRINGS = 1000
# Far-behind samples held per topic while a source clock reset is unconfirmed.
MAX_HELD_RESET_SAMPLES = 32
# Samples a pending capture still needs survive the ring's size caps up to this
# multiple of them; past it the oldest go anyway and the capture is reported
# truncated, so memory stays bounded even if source time stalls.
RING_HARD_CAP_FACTOR = 2


def validate_predicates(rules: list[EventRule], structs: dict[str, pa.StructType]) -> None:
    """Probe every rule's predicate against its topic's schema at service start.

    Pure module function: it needs nothing service-internal, only the rules
    and a `topic -> struct` mapping (built from any sink's
    `buffer_writer(topic).struct`), so a config-swap path can pre-validate an
    incoming manifest before tearing the old service down.

    For each rule: a topic missing from `structs` raises `StreamConfigError`
    naming `events[i].topic`; a topic whose struct has no fields at all also
    raises naming `events[i].topic`, BEFORE the duckdb probe (a fieldless
    struct poisons the shared duckdb connection one-shot -- see Task-5 F1).
    Otherwise, `live.evaluate_predicate` is called
    with an empty `{}` message (an all-null one-row relation) inside a broad
    `try/except`; any exception (bad SQL syntax, an unknown column) raises
    `StreamConfigError` naming `events[i].predicate`, wrapping the original
    message. A predicate that merely evaluates to a null/false result on the
    all-null probe row is not an error -- only a raised exception is.

    A duplicate `rule.name` also raises, naming `events[i].name`: `EventEngine.
    __init__` indexes per-rule state (`_RuleState` -- the trigger, suppression
    deque, counters) by name, so two rules sharing a name would silently
    collapse into one shared state -- possibly even across different topics --
    with the LAST rule's window settings controlling both (Codex review).
    """
    seen_names: set[str] = set()
    for i, rule in enumerate(rules):
        if rule.name in seen_names:
            raise StreamConfigError(f"events[{i}].name", f"duplicate event name '{rule.name}'")
        seen_names.add(rule.name)
        if rule.topic not in structs:
            raise StreamConfigError(f"events[{i}].topic", f"not subscribed to topic '{rule.topic}'")
        struct = structs[rule.topic]
        # Task-5 F1: a fieldless struct poisons the shared duckdb connection
        # one-shot, so it must be refused BEFORE the probe below ever runs.
        if struct.num_fields == 0:
            raise StreamConfigError(f"events[{i}].topic", "topic has no fields to evaluate")
        try:
            live.evaluate_predicate(rule.topic, struct, {}, rule.predicate)
        except Exception as exc:
            raise StreamConfigError(f"events[{i}].predicate", str(exc)) from exc


@dataclass(frozen=True)
class Firing:
    """One released event: a rule's rising edge plus its captured window."""

    rule: EventRule
    t_event: float
    t_end: float
    window: list[tuple[float, dict]]
    suppressed: int
    truncated: bool = False  # the ring's size cap evicted part of this window


@dataclass
class _UnspooledFiring:
    """A released Firing whose envelope has not yet reached the spool."""

    firing: Firing  # window already dropped: the artifact was written, only the count is needed
    samples: int
    event_id: str
    artifact_path: pathlib.Path | None
    artifact_error: str | None
    failed: bool = False

    def drop_artifact(self) -> None:
        """Remove the stored artifact of an event that will never be delivered.

        Best effort: a failure (a read-only remount, a permission change) is
        logged and must never take the emitter thread down with it.
        """
        if self.artifact_path is None:
            return
        try:
            self.artifact_path.unlink(missing_ok=True)
        except OSError:
            logger.warning(
                "could not remove orphaned artifact %s", self.artifact_path, exc_info=True
            )


_MARKS_COMPACT_AFTER = 64  # released edges kept before trimming the mirror list


class _PendingMarks:
    """Truncation marks for a rule's pending edges, oldest first.

    Mirrors the trigger's pending edge timestamps (always in time order: the
    trigger is fed non-decreasing time) and keeps marks as merged intervals
    of edge ids. Marking every edge whose window holds a dropped sample is a
    bisection plus an interval merge, and releasing an edge is amortized
    O(1), so a stalled clock with many pending edges is not quadratic. Two
    pending edges with the same timestamp keep separate marks.
    """

    __slots__ = ("_base", "_head", "_intervals", "_iv_head", "_times")

    def __init__(self, times: list[float] | None = None) -> None:
        self._times: list[float] = list(times or [])
        self._head = 0  # index in _times of the oldest pending edge
        self._base = 0  # edge id of _times[0]
        self._intervals: list[list[int]] = []  # sorted, disjoint [first, last] ids
        self._iv_head = 0  # index of the first interval still covering a pending edge

    def __len__(self) -> int:
        return len(self._times) - self._head

    def add(self, t_event: float, count: int) -> None:
        """Record `count` new pending edges at `t_event`."""
        self._times.extend([t_event] * count)

    def mark(self, t: float, pre_seconds: float, post_seconds: float) -> None:
        """Mark every pending edge whose window holds `t`.

        Uses exactly the window test the capture uses --
        `t_event - pre_seconds <= t <= t_event + post_seconds` -- as the
        bisection key (both sides are monotone in `t_event`), so float
        rounding cannot mark a sample the window slice leaves out, or skip
        one it keeps.
        """
        times = self._times
        lo = bisect.bisect_left(times, t, self._head, key=lambda e: e + post_seconds)
        hi = bisect.bisect_right(times, t, self._head, key=lambda e: e - pre_seconds) - 1
        if lo > hi:
            return
        new = [lo + self._base, hi + self._base]
        intervals = self._intervals
        i = bisect.bisect_left(intervals, new[0], self._iv_head, key=lambda iv: iv[0])
        if i > self._iv_head and intervals[i - 1][1] >= new[0] - 1:
            i -= 1
        j = i
        while j < len(intervals) and intervals[j][0] <= new[1] + 1:
            new = [min(new[0], intervals[j][0]), max(new[1], intervals[j][1])]
            j += 1
        intervals[i:j] = [new]

    def take(self, count: int) -> list[bool]:
        """Release the `count` oldest edges and return their marks."""
        flags: list[bool] = []
        intervals = self._intervals
        for offset in range(count):
            edge = self._base + self._head + offset
            while self._iv_head < len(intervals) and intervals[self._iv_head][1] < edge:
                self._iv_head += 1
            flags.append(self._iv_head < len(intervals) and intervals[self._iv_head][0] <= edge)
        self._head += count
        if self._head > _MARKS_COMPACT_AFTER and 2 * self._head > len(self._times):
            del self._times[: self._head]
            self._base += self._head
            self._head = 0
        if self._iv_head > _MARKS_COMPACT_AFTER and 2 * self._iv_head > len(intervals):
            del intervals[: self._iv_head]
            self._iv_head = 0
        return flags


class _RuleState:
    """Per-rule mutable state: the trigger, the suppression clock, and counters."""

    __slots__ = (
        "claimed",
        "fired_at",
        "pending_truncated",
        "predicate_errors",
        "suppressed_since_last",
        "trigger",
    )

    def __init__(self, rule: EventRule) -> None:
        self.trigger = live.LiveEventTrigger(
            forward_seconds=rule.post_seconds, debounce_seconds=rule.debounce_seconds
        )
        self.fired_at: deque[float] = deque()  # accepted-firing timestamps, trailing 60s
        self.suppressed_since_last = 0
        # Part of suppressed_since_last already carried by a released, not yet
        # acknowledged Firing: each suppressed edge belongs to exactly one.
        self.claimed = 0
        # Whether the size caps dropped a sample from each pending edge's
        # window, kept one to one with `trigger.pending`.
        self.pending_truncated = _PendingMarks()
        self.predicate_errors = 0


class EventEngine:
    """Pure, thread-free evaluation of `events:` rules over a live sample stream.

    One ring buffer per source topic (shared by every rule on that topic);
    one `live.LiveEventTrigger` plus a rolling-minute suppression gate per
    rule. `offer()` is the hot path (called once per sample from the buffer
    tap); `flush()` mirrors it for stream end / `TopicBufferWriter.
    flush_pending_events`'s precedent -- events still waiting on their
    post-window fire best-effort with whatever the ring holds.
    """

    def __init__(
        self,
        rules: list[EventRule],
        structs: dict[str, pa.StructType],
        *,
        max_per_minute: int,
        ring_max_samples: int,
        ring_max_bytes: int,
    ) -> None:
        """Index rules by topic and set up one ring + retention window per topic."""
        self._rules = list(rules)
        self._structs = structs
        self._max_per_minute = max_per_minute
        self._ring_max_samples = ring_max_samples
        self._ring_max_bytes = ring_max_bytes

        self._states: dict[str, _RuleState] = {rule.name: _RuleState(rule) for rule in rules}
        self._rules_by_topic: dict[str, list[EventRule]] = {}
        for rule in rules:
            self._rules_by_topic.setdefault(rule.topic, []).append(rule)

        self._rings: dict[str, deque[tuple[float, dict, int]]] = {
            topic: deque() for topic in self._rules_by_topic
        }
        self._ring_bytes: dict[str, int] = dict.fromkeys(self._rules_by_topic, 0)
        self._retain_seconds: dict[str, float] = {
            topic: max(r.pre_seconds + r.post_seconds for r in topic_rules) + RING_SLACK_SECONDS
            for topic, topic_rules in self._rules_by_topic.items()
        }

        self._fired = 0
        self._suppressed = 0
        self._last_event_at: float | None = None
        self._last_seen_t: dict[str, float] = {}
        self._reset_candidates: dict[str, deque[tuple[float, dict]]] = {}
        # Newest timestamp the size caps evicted per topic: a released window
        # reaching back over it is reported as truncated.
        self._size_evicted_max_t: dict[str, float] = {}

    def offer(self, topic: str, t: float, msg: dict) -> list[Firing]:
        """Feed one sample: append to its topic's ring, evaluate each rule on it.

        Returns any Firings released as of this sample (edges whose post
        window has now elapsed and that passed the suppression gate).

        Source clocks are not guaranteed monotonic -- simulated time can
        reset or jump backward across a log/replay boundary -- but `live.
        LiveEventTrigger.feed` requires non-decreasing timestamps for its
        debounce/window arithmetic; fed a regressing `t` raw, a genuine new
        edge could be silently discarded (Codex review, P1). So the
        predicate is always evaluated against this sample's own `msg` (its
        values still matter, however late it arrived), but the trigger is
        fed `max(t, last_seen)` per topic, so time as the trigger sees it
        never runs backward. The ring keeps the sample's real `t` (window
        slicing wants the true arrival order); only the trigger feed and the
        resulting Firing's `t_event`/`t_end` are clamped.

        The clamp is only for small regressions (out-of-order jitter). A
        regression larger than the topic's ring retention is either a source
        clock RESET (a replay loop, a sim restart) or one very late packet.
        Clamping a reset would freeze the trigger's time at the old maximum
        until the source caught back up, stalling every later edge on the
        topic. So such a sample is held, not evaluated. Only the very next
        far-behind sample can confirm a reset, and only if it does not run
        backward from the previous held one and lies within the ring horizon
        of it: the topic restarts in the new time base (pending edges flush
        against the old ring first, then the ring and triggers start fresh,
        `_reset_topic`) and the held samples near it are replayed in source
        time order with the confirming one -- so the first post-reset sample
        is never lost to an out-of-order successor. A sample back within the
        horizon of the old clock means the held ones were stragglers older
        than every window: they are dropped, leaving pending edges and
        predicate state untouched. Delayed packets close together still look
        exactly like a reset, and a topic sparser than its ring horizon cannot
        confirm one; telling these apart needs arrival timestamps.

        Time-based ring pruning runs AFTER the rules have released and
        sliced their windows: on a sparse topic the releasing sample can
        arrive long after `t_event + post_seconds`, and pruning against its
        timestamp first would discard the start of the window it releases.
        """
        if topic not in self._rules_by_topic:
            return []

        retain = self._retain_seconds[topic]
        last_seen = self._last_seen_t.get(topic)
        if last_seen is None or last_seen - t <= retain:
            held = self._reset_candidates.pop(topic, None)
            if held:
                logger.debug("events: dropped %d straggler(s) on '%s'", len(held), topic)
            return self._offer_sample(topic, t, msg)
        held = self._reset_candidates.setdefault(topic, deque(maxlen=MAX_HELD_RESET_SAMPLES))
        previous_t = held[-1][0] if held else None
        if previous_t is None or not (previous_t <= t <= previous_t + retain):
            held.append((t, msg))
            return []
        del self._reset_candidates[topic]
        near = sorted(
            [sample for sample in held if abs(t - sample[0]) <= retain] + [(t, msg)],
            key=lambda sample: sample[0],
        )
        firings = self._reset_topic(topic, last_seen - near[0][0])
        for sample_t, sample_msg in near:
            firings.extend(self._offer_sample(topic, sample_t, sample_msg))
        return firings

    def _offer_sample(self, topic: str, t: float, msg: dict) -> list[Firing]:
        firings: list[Firing] = []
        last_seen = self._last_seen_t.get(topic)
        self._append_to_ring(topic, t, msg)

        feed_t = t if last_seen is None else max(t, last_seen)
        self._last_seen_t[topic] = feed_t

        for rule in self._rules_by_topic[topic]:
            state = self._states[rule.name]
            hit = self._safe_evaluate(rule, state, topic, msg)
            before = state.trigger.pending_count
            ready = state.trigger.feed(feed_t, hit)
            # feed() appends any new edge, then releases from the front.
            added = state.trigger.pending_count + len(ready) - before
            if added:
                state.pending_truncated.add(feed_t, added)
            flags = self._take_flags(rule, state, ready)
            for t_event, marked in zip(ready, flags, strict=True):  # take() returns len(ready)
                # The sample that RELEASES a pending event -- the first one
                # `feed()` sees at or after `t_event + post_seconds` -- can
                # arrive well after that boundary on a sparse/irregular
                # topic (Codex review, P1). `t_end` is the rule's configured
                # boundary, not that sample's own (possibly much later)
                # timestamp -- else the reported duration and captured
                # window both silently balloon to whenever the confirming
                # sample happened to arrive.
                firing = self._release(
                    rule, state, t_event, t_event + rule.post_seconds, marked=marked
                )
                if firing is not None:
                    firings.append(firing)
        self._prune_ring(topic, t)
        return firings

    def flush(self) -> list[Firing]:
        """Fire, best-effort, every rule's events still waiting on their post window.

        `t_end` stays in the SOURCE time base `t_event` came from: the
        rule's boundary, capped at the newest sample seen on the topic
        (whatever has actually been buffered). A wall-clock `now` would mix
        time bases for sim-time or replayed sources.
        """
        firings: list[Firing] = []
        for rule in self._rules:
            firings.extend(self._flush_rule(rule))
        return firings

    def _flush_rule(self, rule: EventRule) -> list[Firing]:
        state = self._states[rule.name]
        last_seen = self._last_seen_t.get(rule.topic)
        firings: list[Firing] = []
        ready = state.trigger.flush()
        flags = self._take_flags(rule, state, ready)
        for t_event, marked in zip(ready, flags, strict=True):  # take() returns len(ready)
            t_end = t_event + rule.post_seconds
            if last_seen is not None:
                t_end = max(t_event, min(t_end, last_seen))
            firing = self._release(rule, state, t_event, t_end, marked=marked)
            if firing is not None:
                firings.append(firing)
        return firings

    def _take_flags(self, rule: EventRule, state: _RuleState, ready: list[float]) -> list[bool]:
        """Release the marks of the edges the trigger just released (`ready`).

        The marks mirror the trigger's pending edges one to one. If that
        invariant ever breaks, log it and rebuild them unmarked rather than
        raise on the hot path: a missed `window_truncated` is better than a
        dead event engine.
        """
        marks = state.pending_truncated
        expected = state.trigger.pending_count + len(ready)
        if len(marks) != expected:
            logger.error(
                "events[%s]: %d truncation marks for %d pending edges; resetting them",
                rule.name,
                len(marks),
                expected,
            )
            marks = state.pending_truncated = _PendingMarks([*ready, *state.trigger.pending])
        return marks.take(len(ready))

    def _reset_topic(self, topic: str, regression: float) -> list[Firing]:
        """Restart a topic after its source clock jumped back by `regression` seconds.

        Pending edges are released first against the old ring (as at stream
        end), then the ring, high-water mark and each rule's trigger start
        over. Each rule's suppression timestamps shift by the same amount,
        so the rolling-minute rate limit carries across the reset instead of
        comparing new-time-base edges against old-time-base ones.
        """
        logger.info(
            "events: source clock on '%s' went back %.3fs; restarting its event windows",
            topic,
            regression,
        )
        firings: list[Firing] = []
        for rule in self._rules_by_topic[topic]:
            firings.extend(self._flush_rule(rule))
            state = self._states[rule.name]
            # A fresh trigger: a condition already true when the new run
            # starts is that run's own rising edge and fires once.
            state.trigger = live.LiveEventTrigger(
                forward_seconds=rule.post_seconds, debounce_seconds=rule.debounce_seconds
            )
            state.pending_truncated = _PendingMarks()
            state.fired_at = deque(at - regression for at in state.fired_at)
        self._rings[topic].clear()
        self._ring_bytes[topic] = 0
        self._size_evicted_max_t.pop(topic, None)
        del self._last_seen_t[topic]
        return firings

    def counters(self) -> dict:
        """Return `{"fired", "suppressed", "predicate_errors", "last_event_at"}`.

        `predicate_errors` is a dict keyed by rule name.
        """
        return {
            "fired": self._fired,
            "suppressed": self._suppressed,
            "predicate_errors": {
                rule.name: self._states[rule.name].predicate_errors for rule in self._rules
            },
            "last_event_at": self._last_event_at,
        }

    def _append_to_ring(self, topic: str, t: float, msg: dict) -> None:
        approx_bytes = _approx_bytes(msg)
        if approx_bytes > RING_HARD_CAP_FACTOR * self._ring_max_bytes:
            # It could never fit: keep the ring (and every pending capture in
            # it) and record this sample as the one that was dropped.
            self._mark_evicted(topic, t)
            return
        ring = self._rings[topic]
        ring.append((t, msg, approx_bytes))
        self._ring_bytes[topic] += approx_bytes
        # Size caps apply before any window is sliced; only the time-based
        # prune waits until after release (see `offer`).
        self._prune_ring_size(topic)

    def _prune_ring(self, topic: str, latest_t: float) -> None:
        ring = self._rings[topic]
        retain = self._retain_seconds[topic]
        cutoff = latest_t - retain
        while ring and ring[0][0] < cutoff:
            _, _, sample_bytes = ring.popleft()
            self._ring_bytes[topic] -= sample_bytes
        self._prune_ring_size(topic)

    def _prune_ring_size(self, topic: str) -> None:
        """Drop oldest samples over the size caps, but never one a pending capture needs.

        A sample at or after the earliest pending event's window start stays
        until that event is released (then the post-release prune applies the
        caps), so an out-of-window sample cannot evict a pending capture.
        """
        ring = self._rings[topic]
        # Pending edges are in time order, so each rule's oldest one has the
        # earliest window start.
        starts = [
            oldest - rule.pre_seconds
            for rule in self._rules_by_topic[topic]
            if (oldest := self._states[rule.name].trigger.oldest_pending) is not None
        ]
        protect_from = min(starts) if starts else None
        while ring and (
            len(ring) > self._ring_max_samples or self._ring_bytes[topic] > self._ring_max_bytes
        ):
            over_hard_cap = (
                len(ring) > RING_HARD_CAP_FACTOR * self._ring_max_samples
                or self._ring_bytes[topic] > RING_HARD_CAP_FACTOR * self._ring_max_bytes
            )
            if protect_from is not None and ring[0][0] >= protect_from and not over_hard_cap:
                break
            self._mark_evicted(topic, ring[0][0])
            _, _, sample_bytes = ring.popleft()
            self._ring_bytes[topic] -= sample_bytes

    def _mark_evicted(self, topic: str, t: float) -> None:
        """Record that the size caps dropped the sample at `t`.

        Every pending capture whose window contains `t` is marked truncated
        by identity; the newest dropped timestamp also marks windows of
        edges that are not pending yet (a later edge's pre-window).
        """
        previous = self._size_evicted_max_t.get(topic)
        self._size_evicted_max_t[topic] = t if previous is None else max(previous, t)
        for rule in self._rules_by_topic[topic]:
            # Edges whose window [t_event - pre, t_event + post] contains t.
            self._states[rule.name].pending_truncated.mark(t, rule.pre_seconds, rule.post_seconds)

    def _safe_evaluate(self, rule: EventRule, state: _RuleState, topic: str, msg: dict) -> bool:
        struct = self._structs[topic]
        try:
            return live.evaluate_predicate(topic, struct, msg, rule.predicate)
        except Exception:
            state.predicate_errors += 1
            log = logger.warning if state.predicate_errors == 1 else logger.debug
            log(
                "events[%s]: predicate raised on a live message; treating as no-hit",
                rule.name,
                exc_info=True,
            )
            return False

    def _release(
        self,
        rule: EventRule,
        state: _RuleState,
        t_event: float,
        t_end: float,
        *,
        marked: bool = False,
    ) -> Firing | None:
        """Gate, claim and slice one ready edge. `marked`: the caps cut its window."""
        if not self._gate(state, t_event):
            return None
        self._fired += 1
        self._last_event_at = t_event
        # Claims, but deliberately does NOT clear, the suppressions no earlier
        # Firing has claimed: suppressed_since_last is only cleared via
        # `ack_suppressed`, once the caller has durably spooled this Firing
        # (Codex review). Claiming here, at release, attributes each
        # suppressed edge to the first Firing released after it, even when
        # several Firings are released by one sample. A caller that gives up
        # on a Firing hands its claim back with `release_claim`.
        suppressed = max(0, state.suppressed_since_last - state.claimed)
        state.claimed += suppressed
        window = self._window_slice(rule, t_event, t_end)
        start = t_event - rule.pre_seconds
        evicted = self._size_evicted_max_t.get(rule.topic)
        truncated = marked or (evicted is not None and start <= evicted <= t_end)
        return Firing(
            rule=rule,
            t_event=t_event,
            t_end=t_end,
            window=window,
            suppressed=suppressed,
            truncated=truncated,
        )

    def suppressed_pending(self, rule_name: str) -> int:
        """Return a rule's suppressed count not yet carried by a delivered event."""
        state = self._states.get(rule_name)
        return state.suppressed_since_last if state is not None else 0

    def ack_suppressed(self, rule_name: str, amount: int) -> None:
        """Clear `amount` off a rule's pending suppressed-since-last count.

        Called by `EventEmitter` only once a `Firing`'s envelope has been
        durably appended to the spool -- see `_release`'s docstring. A
        no-op for an unknown rule name (defensive; should not happen in
        practice since names come from the engine's own rules).
        """
        state = self._states.get(rule_name)
        if state is not None:
            state.suppressed_since_last = max(0, state.suppressed_since_last - amount)
            state.claimed = max(0, state.claimed - amount)

    def release_claim(self, rule_name: str, amount: int) -> None:
        """Hand back a claim from a Firing that will never be delivered.

        The suppressed edges stay counted and the next released Firing of
        the rule claims them.
        """
        state = self._states.get(rule_name)
        if state is not None:
            state.claimed = max(0, state.claimed - amount)

    def _gate(self, state: _RuleState, t_event: float) -> bool:
        while state.fired_at and t_event - state.fired_at[0] >= SUPPRESSION_WINDOW_SECONDS:
            state.fired_at.popleft()
        if len(state.fired_at) >= self._max_per_minute:
            state.suppressed_since_last += 1
            self._suppressed += 1
            return False
        state.fired_at.append(t_event)
        return True

    def _window_slice(
        self, rule: EventRule, t_event: float, t_end: float
    ) -> list[tuple[float, dict]]:
        start = t_event - rule.pre_seconds
        return [(t, msg) for t, msg, _ in self._rings[rule.topic] if start <= t <= t_end]


# Size assumed for a sample neither `json.dumps` nor `repr` can measure.
_NOMINAL_SAMPLE_BYTES = 1024


def _approx_bytes(msg: dict) -> int:
    """Approximate a sample's ring footprint by its JSON length, never raising.

    Tap values come straight from source decoders and are not guaranteed to
    be JSON-native (bytes, datetime, Decimal, numpy scalars). A bare
    `json.dumps` raising here would escape `EventEngine.offer` and kill the
    `EventEmitter` thread (events and health reports stop), so non-JSON
    values are sized by their `str()` instead, and anything `json.dumps`
    still refuses (a circular reference, a raising `__str__`) falls back to
    `repr()`, then to a nominal size.
    """
    try:
        return len(json.dumps(msg, default=str))
    except Exception:
        try:
            return len(repr(msg))
        except Exception:
            return _NOMINAL_SAMPLE_BYTES


def build_event_payload(  # noqa: PLR0913 -- envelope fields are keyword-only
    firing: Firing,
    *,
    seq: int,
    event_id: str,
    artifact_uri: str | None = None,
    artifact_error: str | None = None,
    samples: int | None = None,
) -> dict:
    """Build the binding event envelope for one Firing (pure, module function).

    `event_id` is a parameter, not generated here: the emitter (Task 7) must
    allocate it BEFORE payload assembly so the artifact filename and the
    envelope share the same id.
    """
    rule = firing.rule
    summary: dict = {
        "predicate": rule.predicate,
        "pre_seconds": rule.pre_seconds,
        "post_seconds": rule.post_seconds,
        "debounce_seconds": rule.debounce_seconds,
        "samples": len(firing.window) if samples is None else samples,
    }
    if firing.suppressed > 0:
        summary["suppressed"] = firing.suppressed
    if firing.truncated:
        summary["window_truncated"] = True
    if artifact_error is not None:
        summary["artifact_error"] = artifact_error
    build = build_provenance()
    if build is not None:
        summary["build"] = build

    payload: dict = {
        "v": 1,
        "seq": seq,
        "event_id": event_id,
        "name": rule.name,
        "t_start": firing.t_event,
        "t_end": firing.t_end,
        "source_topic": rule.topic,
        "summary": summary,
    }
    if artifact_uri is not None:
        payload["artifact"] = {"kind": "mcap", "uri": artifact_uri}
    return payload


class EventEmitter(threading.Thread):
    """Drains the event tap queue into the engine and spools whatever fires.

    Task 7's thread half, following the repo's thread-lifecycle precedent
    (`service.py` module docstring): daemon=True, a `threading.Event` stop
    signal, a bounded `join` in `stop()`, and a `StreamRouter`-style
    fatal-catch so an unhandled `_tick` bug is visible via `alive`/
    `last_error` instead of dying silently.

    ALWAYS built and started by `FleetService`, even with zero event rules:
    this thread owns the scheduled `health_report` (settle delay, then a
    fixed interval), which must run whether or not any `events:` rules are
    configured. Everything it appends goes to the never-drop `events` spool
    lane, append-only -- the router pumps and acks that lane (Task 3); a
    spool append failure logs WARNING and increments `spool_failures`
    (mirroring `HeartbeatThread._tick`'s posture), never killing the thread;
    a failed event envelope is held and retried on later ticks.
    """

    def __init__(  # noqa: PLR0913 -- one knob per collaborator, mirrors the plan's signature
        self,
        engine: EventEngine,
        queue: SampleQueue,
        spool: Spool,
        *,
        artifact_store: ArtifactStore | None,
        health_inputs: Callable[[], HealthInputs],
        structs: dict[str, pa.StructType],
        health_interval_s: float,
        health_settle_s: float,
        now: Callable[[], float] = time.time,
    ) -> None:
        """Wire the engine, queue, spool and health closure; does not start the thread.

        `now` is injectable (tests drive the health schedule with a fake
        clock); everything time-based in this thread reads it, never
        `time.time()` directly.
        """
        super().__init__(daemon=True)
        self._engine = engine
        self._queue = queue
        self._spool = spool
        self._artifact_store = artifact_store
        self._health_inputs = health_inputs
        self._structs = structs
        self._health_interval_s = health_interval_s
        self._health_settle_s = health_settle_s
        self._now = now
        self._stop_event = threading.Event()
        self._fatal_error: str | None = None
        self._last_error: str | None = None
        self._spool_failures = 0
        self._health_prev: HealthSnapshot | None = None
        self._started_at: float | None = None
        self._last_report_at: float | None = None
        self._next_health_at: float | None = None
        self._unspooled: deque[_UnspooledFiring] = deque()
        self._last_append_error: Exception | None = None

    def run(self) -> None:
        """Arm the health schedule, then tick until stop() -- fatal-catch like the router."""
        self._started_at = self._now()
        self._next_health_at = self._started_at + self._health_settle_s
        while not self._stop_event.is_set():
            try:
                self._tick(self._now())
            except Exception as exc:
                logger.exception("EventEmitter thread died")
                self._fatal_error = repr(exc)
                return

    def _tick(self, now: float) -> None:
        """One iteration: drain the queue into the engine, emit firings, maybe report health.

        `queue.drain`'s bounded timeout paces the loop in `run()` exactly as
        it does for `StreamRouter._tick`. The health schedule advances by
        `health_interval_s` after every attempt -- success or a skipped
        report alike (`_emit_health`'s gatherer failure is retried at the
        NEXT interval, never rescheduled early).

        The schedule reads the wall clock, which can jump (a robot without
        an RTC booting near 1970, then syncing NTP; a manual clock change).
        A forward jump must not replay every missed interval back to back,
        and a backward jump must not postpone reports by the jump's size, so
        any schedule that has fallen behind `now` or sits further ahead than
        one interval (or the settle delay) is re-anchored on `now`.
        """
        self._retry_unspooled()
        for topic, t, msg in self._queue.drain(max_items=500, timeout_s=0.2):
            self._emit_batch(self._engine.offer(topic, t, msg))
        if self._next_health_at is None:
            return
        horizon = max(self._health_interval_s, self._health_settle_s)
        if self._next_health_at - now > horizon:
            self._next_health_at = now + self._health_interval_s
        if now >= self._next_health_at:
            self._emit_health(now)
            self._next_health_at += self._health_interval_s
            if self._next_health_at <= now:
                self._next_health_at = now + self._health_interval_s

    def _emit(self, firing: Firing) -> None:
        """Emit a single Firing (see `_emit_batch`)."""
        self._emit_batch([firing])

    def _emit_batch(self, firings: list[Firing]) -> None:
        """Hold every Firing one sample released, then append them in release order.

        All are queued before any append is attempted, so a Firing dropped
        on append can hand its suppressed count to a sibling from the same
        batch at once (`_discard`), not leave it for the rule's next release.
        """
        if not firings:
            return
        for firing in firings:
            self._hold(firing)
        self._retry_unspooled()
        # The held-queue cap applies only after the batch had its chance to
        # append: a healthy spool takes any batch, however large.
        while len(self._unspooled) > MAX_UNSPOOLED_FIRINGS:
            dropped = self._unspooled.popleft()
            self._discard(dropped)
            logger.error(
                "events[%s]: dropping the oldest unspooled event: more than %d are held",
                dropped.firing.rule.name,
                MAX_UNSPOOLED_FIRINGS,
            )

    def _hold(self, firing: Firing) -> None:
        """Store the artifact (if any) and queue the Firing for the events lane.

        `event_id` is allocated HERE, before the store call, so the artifact
        filename and the envelope share it (`build_event_payload` takes it as
        a parameter for exactly this reason). The window is sorted by `t`
        before storing (Task-5 F3): out-of-order sources produce unsorted
        ring windows, and MCAP readers assume chronological log time.

        The event ALWAYS goes out (Global Constraints ruling): an artifact
        failure -- the store's byte budget (`None` return) or a raised
        exception -- becomes `summary.artifact_error`, never a dropped event.
        """
        event_id = str(uuid.uuid4())
        artifact_path: pathlib.Path | None = None
        artifact_error: str | None = None
        rule = firing.rule
        if rule.artifact == "mcap" and self._artifact_store is not None:
            window = sorted(firing.window, key=lambda sample: sample[0])
            try:
                path = self._artifact_store.store(
                    rule.name, event_id, rule.topic, self._structs[rule.topic], window
                )
            except Exception as exc:
                artifact_error = str(exc)
                logger.warning("events[%s]: artifact store failed", rule.name, exc_info=True)
            else:
                if path is None:
                    artifact_error = "artifact byte budget exceeded"
                else:
                    artifact_path = path
        held = _UnspooledFiring(
            replace(firing, window=[]),
            len(firing.window),
            event_id,
            artifact_path,
            artifact_error,
        )
        if self._unspooled and self._unspooled[0].failed:
            # Queued behind a failing append: it is stalled too, so count it.
            held.failed = True
            self._spool_failures += 1
        self._unspooled.append(held)

    def _retry_unspooled(self) -> None:
        """Append held Firings to the events lane, oldest first, until one fails.

        A failed append (disk full, a transient I/O error) keeps the Firing
        -- with its already-stored artifact and event id -- for the next
        tick instead of losing it: a predicate that stays true produces no
        new rising edge to replace it. Each stalled Firing counts once in
        `spool_failures`. Only spool write errors are retried: any other
        exception (a payload that can never be built) drops that one event,
        as before, so it cannot block every later one.

        Each held Firing carries the suppressed edges the engine attributed
        to it at release; they are acked on delivery. A dropped Firing's
        count moves to a surviving held Firing of the same rule, or back to
        the engine for the next release (`_discard`).

        An artifact evicted while its event was held is reported as an
        `artifact_error` instead of a URI that no longer resolves.
        """
        while self._unspooled:
            item = self._unspooled[0]
            rule_name = item.firing.rule.name
            firing = item.firing
            uri: str | None = None
            artifact_error = item.artifact_error
            if item.artifact_path is not None:
                if item.artifact_path.exists():
                    uri = item.artifact_path.as_uri()
                else:
                    artifact_error = "artifact evicted before the event was delivered"
            success = self._append_to_events_lane(
                lambda seq, item=item, firing=firing, uri=uri, error=artifact_error: (
                    build_event_payload(
                        firing,
                        seq=seq,
                        event_id=item.event_id,
                        artifact_uri=uri,
                        artifact_error=error,
                        samples=item.samples,
                    )
                ),
                count_failure=not item.failed,
            )
            if not success and isinstance(self._last_append_error, SpoolError | OSError):
                # Everything still held is stalled behind this append; each
                # stalled event counts once.
                for stalled in self._unspooled:
                    if not stalled.failed:
                        if stalled is not item:
                            self._spool_failures += 1
                        stalled.failed = True
                return
            self._unspooled.popleft()
            if success:
                # Only clear the count once an envelope carrying it has
                # actually been delivered (Codex review).
                self._engine.ack_suppressed(rule_name, firing.suppressed)
            else:
                self._discard(item)
                logger.error("events[%s]: dropping an event that cannot be spooled", rule_name)

    def _discard(self, item: _UnspooledFiring) -> None:
        """Give up on a held event: pass its suppressed count on, remove its artifact.

        The count goes to the oldest surviving held event of the same rule,
        which will be delivered first; with none, the engine takes the claim
        back and the rule's next released event reports it.
        """
        item.drop_artifact()
        count = item.firing.suppressed
        if count <= 0:
            return
        name = item.firing.rule.name
        for other in self._unspooled:
            if other is not item and other.firing.rule.name == name:
                other.firing = replace(other.firing, suppressed=other.firing.suppressed + count)
                return
        self._engine.release_claim(name, count)

    def _emit_health(self, now: float) -> None:
        """Build one scheduled health report and append it to the events lane.

        A failing inputs gatherer skips this report (WARNING, `last_error`
        set) -- never kills the thread; `_tick` still advances the schedule,
        so the retry lands at the next interval. `t_start`/`t_end` span the
        period the report's delta counters cover (the previous report time --
        or the runtime start for the first report -- up to `now`);
        `source_topic` `"internal:health"` marks robot-internal events
        (contract doc paragraph 7).

        `_health_prev` and `_last_report_at` are only committed to their new
        values once the report is actually appended (Codex review): if the
        append fails (spool full, transient disk error --
        `_append_to_events_lane` swallows it), committing anyway would make
        the NEXT delivered report compute its deltas from this undelivered
        report's snapshot and skip `t_start` ahead to this report's `now`,
        silently dropping the missing interval's queue drops, evictions,
        reconnects, and heartbeat failures from every future report. Keeping
        the old baseline means the next successful report's period simply
        spans both the failed and the successful attempt.
        """
        try:
            inputs = self._health_inputs()
        except Exception as exc:
            self._last_error = repr(exc)
            logger.warning("health inputs gatherer failed; skipping this report", exc_info=True)
            return
        self._last_error = None
        summary, new_health_prev = build_health_report(inputs, self._health_prev, now=now)
        build = build_provenance()
        if build is not None:
            summary["build"] = build
        t_start = self._last_report_at if self._last_report_at is not None else self._started_at
        # After a backward wall-clock step the baseline can be later than
        # `now`; never emit a negative-duration interval.
        t_start = min(t_start, now)
        success = self._append_to_events_lane(
            lambda seq: {
                "v": 1,
                "seq": seq,
                "event_id": str(uuid.uuid4()),
                "name": "health_report",
                "t_start": t_start,
                "t_end": now,
                "source_topic": HEALTH_SOURCE_TOPIC,
                "summary": summary,
            }
        )
        if success:
            self._health_prev = new_health_prev
            self._last_report_at = now

    def _append_to_events_lane(
        self, build: Callable[[int], dict], *, count_failure: bool = True
    ) -> bool:
        """Atomically allocate a seq, build the payload with it, and append -- never-drop lane.

        Goes through `Spool.append_next()` (post-#214 fusion), never a
        separate `next_seq()` + `append()` pair: the payload embeds its own
        seq, and the two-call shape leaves a gap where a competing writer
        (the router's batch flush, a selftest's `exclusive()`-held run) can
        allocate a colliding seq or stale the floor between the calls --
        see `Spool.append_next`'s docstring. `build(seq)` runs inside the
        spool lock, so it must stay small and non-blocking (both callers
        only stamp an already-computed dict).

        Append-only -- the router pumps and acks (Task 3). A failure
        (`SpoolFullError` -- disk full on a never-drop lane -- or anything
        else from the spool path) logs WARNING and increments
        `spool_failures` (surfaced in status and the `events_pipeline` health
        metrics), mirroring `HeartbeatThread._tick`'s posture.

        Returns whether the append succeeded: callers (`_emit`, `_emit_
        health`) use this to gate state that must only advance on a durable
        append -- the suppressed-count drain and the health baseline commit
        (Codex review) -- rather than committing eagerly and losing that
        state on a failure this method already swallowed.
        """
        self._last_append_error = None
        try:
            self._spool.append_next("events", build)
        except Exception as exc:
            self._last_append_error = exc
            if not count_failure:
                logger.debug("events spool append retry failed on lane 'events'", exc_info=True)
                return False
            self._spool_failures += 1
            logger.warning("events spool append failed on lane 'events'", exc_info=True)
            return False
        return True

    def stop(self) -> None:
        """Signal the loop to stop, join bounded, then final-flush on the caller's thread.

        The final flush is guarded the same way `StreamRouter._final_flush`
        is: it only runs once the thread has provably exited its loop (a
        clean join, no fatal error), so it can never race a concurrent
        `_tick` touching the same engine/queue/spool. It drains the queue,
        offers everything, then `engine.flush()`es so events still waiting
        on their post window fire best-effort (never-drop philosophy). No
        final health report -- a stop is not a schedule.

        The join timeout (12s) matches `StreamRouter.stop`'s own bound
        (rider d): both threads can be blocked inside the same
        `MqttPublisher.publish`'s 10s QoS-1 `wait_for_publish` wait, so a
        shorter join here could return before termination was actually
        guaranteed, same as the router's own Codex-review fix.
        """
        self._stop_event.set()
        self.join(timeout=12)
        if self.is_alive():
            logger.warning("event emitter thread did not terminate")
            return
        if self._fatal_error is not None:
            return  # died mid-tick; engine/queue state is suspect, no final flush
        self._final_flush()

    def _final_flush(self) -> None:
        """Drain-then-offer-then-flush, once, after the thread loop has exited.

        Wrapped in a broad try/except (Codex review, rider c): unlike a
        mid-tick failure (caught by `run()`'s own fatal-catch and reported
        via `alive`/`last_error`), a failure HERE would otherwise propagate
        straight out of `stop()` -- called synchronously from
        `FleetService.stop()`/`pause()`'s own teardown -- and could abort
        that teardown before the publisher is released. Any exception is
        logged at ERROR and recorded via `last_error` instead, so `stop()`
        always completes.
        """
        try:
            self._retry_unspooled()
            while True:
                samples = self._queue.drain(max_items=500, timeout_s=0.0)
                if not samples:
                    break
                for topic, t, msg in samples:
                    self._emit_batch(self._engine.offer(topic, t, msg))
            self._emit_batch(self._engine.flush())
            if self._unspooled:
                logger.warning(
                    "events: %d event(s) could not be spooled before stop", len(self._unspooled)
                )
                while self._unspooled:
                    self._discard(self._unspooled.popleft())
        except Exception as exc:
            logger.error("EventEmitter final flush failed", exc_info=True)
            self._last_error = repr(exc)

    def status_counters(self) -> dict:
        """Engine counters plus this thread's own queue/spool/health/liveness state."""
        return {
            **self._engine.counters(),
            "queue_depth": self._queue.depth,
            "queue_dropped": self._queue.dropped,
            "spool_failures": self._spool_failures,
            "health": {
                "last_report_at": self._last_report_at,
                "next_report_at": self._next_health_at,
            },
            "alive": self.alive,
            "last_error": self.last_error,
        }

    @property
    def alive(self) -> bool:
        """Whether the thread is running AND has not died on an unhandled `_tick` error."""
        return self.is_alive() and self._fatal_error is None

    @property
    def last_error(self) -> str | None:
        """The fatal `_tick` error, or the most recent health-inputs failure, if any."""
        return self._fatal_error or self._last_error
