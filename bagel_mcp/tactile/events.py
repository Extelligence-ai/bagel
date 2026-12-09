"""Sensor-agnostic contact state machine, slip runs, event extraction and kept windows.

Nothing here sees pixels: inputs are per-frame scalars (score, area, flow magnitude)
and timestamps, so a taxel adapter can feed the same code as the camera path.
"""

from __future__ import annotations

import bisect
import itertools
from collections.abc import Sequence
from dataclasses import dataclass


class Hysteresis:
    """Causal contact state machine.

    Enter contact when ``score > on_thresh`` for ``m_on`` consecutive frames; leave
    when ``score < off_thresh`` for ``m_off`` consecutive frames. The state flips on
    the frame that completes the run, so it never looks ahead (runs online).
    """

    def __init__(self, on_thresh: float, off_thresh: float, m_on: int, m_off: int) -> None:
        """Validate and reset."""
        if off_thresh > on_thresh:
            raise ValueError("off_thresh must not exceed on_thresh")
        if m_on < 1 or m_off < 1:
            raise ValueError("m_on and m_off must be >= 1")
        self.on_thresh, self.off_thresh, self.m_on, self.m_off = on_thresh, off_thresh, m_on, m_off
        self.state = False
        self._run = 0

    def update(self, score: float) -> bool:
        """Feed one frame's score; return the contact state after it."""
        if not self.state:
            self._run = self._run + 1 if score > self.on_thresh else 0
            if self._run >= self.m_on:
                self.state, self._run = True, 0
        else:
            self._run = self._run + 1 if score < self.off_thresh else 0
            if self._run >= self.m_off:
                self.state, self._run = False, 0
        return self.state


class RunFilter:
    """True once a condition has held for ``m`` consecutive frames (slip debounce)."""

    def __init__(self, m: int) -> None:
        """Validate and reset."""
        if m < 1:
            raise ValueError("m must be >= 1")
        self.m = m
        self._run = 0

    def update(self, condition: bool) -> bool:
        """Feed one frame; return whether the run is long enough."""
        self._run = self._run + 1 if condition else 0
        return self._run >= self.m


def hysteresis(scores: Sequence[float], on: float, off: float, m_on: int, m_off: int) -> list[bool]:
    """Apply :class:`Hysteresis` to a whole score sequence."""
    machine = Hysteresis(on, off, m_on, m_off)
    return [machine.update(score) for score in scores]


@dataclass(frozen=True)
class Event:
    """One row of ``tactile_events`` (``event_id`` assigned by the caller)."""

    event_type: str  # contact | slip | release
    t_start_ns: int
    t_end_ns: int
    start_index: int
    end_index: int  # inclusive
    peak_contact_area_px: int
    peak_flow_mag: float | None
    n_frames: int


def _runs(flags: Sequence[bool]) -> list[tuple[int, int]]:
    """Maximal runs of True as (first, last) inclusive index pairs."""
    runs, start = [], None
    for i, flag in enumerate(flags):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            runs.append((start, i - 1))
            start = None
    if start is not None:
        runs.append((start, len(flags) - 1))
    return runs


def extract_events(  # noqa: PLR0913 -- one argument per per-frame stream
    timestamps_ns: Sequence[int],
    contact_state: Sequence[bool],
    slip_flag: Sequence[bool],
    contact_area_px: Sequence[int],
    flow_mag: Sequence[float | None],
    m_off: int,
) -> list[Event]:
    """Turn per-frame states into contact, slip and release events, ordered by start.

    - contact: a maximal run of ``contact_state``.
    - slip: a maximal run of ``slip_flag`` (always inside a contact run).
    - release: the transition out of a contact run; a zero-length marker whose bounds
      are the ``m_off`` sub-threshold frames that ended the contact (the last of them
      is the first frame with ``contact_state`` False). A contact still open at the
      end of the stream has no release.
    """
    n = len(timestamps_ns)
    if not (len(contact_state) == len(slip_flag) == len(contact_area_px) == len(flow_mag) == n):
        raise ValueError("all per-frame streams must have the same length")

    def peak_flow(first: int, last: int) -> float | None:
        values = [v for v in flow_mag[first : last + 1] if v is not None]
        return max(values) if values else None

    events: list[Event] = []
    for event_type, flags in (("contact", contact_state), ("slip", slip_flag)):
        for first, last in _runs(flags):
            events.append(
                Event(
                    event_type=event_type,
                    t_start_ns=int(timestamps_ns[first]),
                    t_end_ns=int(timestamps_ns[last]),
                    start_index=first,
                    end_index=last,
                    peak_contact_area_px=int(max(contact_area_px[first : last + 1])),
                    peak_flow_mag=peak_flow(first, last),
                    n_frames=last - first + 1,
                )
            )
            if event_type == "contact" and last + 1 < n:
                exit_index = last + 1
                first_low = max(0, exit_index - m_off + 1)
                events.append(
                    Event(
                        event_type="release",
                        t_start_ns=int(timestamps_ns[first_low]),
                        t_end_ns=int(timestamps_ns[exit_index]),
                        start_index=first_low,
                        end_index=exit_index,
                        peak_contact_area_px=int(contact_area_px[exit_index]),
                        peak_flow_mag=None,
                        n_frames=0,
                    )
                )
    order = {"contact": 0, "slip": 1, "release": 2}
    events.sort(key=lambda e: (e.t_start_ns, order[e.event_type]))
    return events


def padded_windows(events: Sequence[Event], pre_ns: int, post_ns: int) -> list[tuple[int, int]]:
    """Return merged [start - pre, end + post] windows around contact and slip events."""
    if pre_ns < 0 or post_ns < 0:
        raise ValueError("pre/post padding must be non-negative")
    spans = sorted(
        (e.t_start_ns - pre_ns, e.t_end_ns + post_ns)
        for e in events
        if e.event_type in ("contact", "slip")
    )
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def merge_windows(*window_lists: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Union of several merged window lists."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(w for windows in window_lists for w in windows):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def assign_event_ids(
    timestamps_ns: Sequence[int],
    contact_events: Sequence[tuple[int, Event]],
    pre_ns: int,
    post_ns: int,
) -> list[int | None]:
    """Per frame, the id of the contact event whose padded window holds it, else None.

    Overlapping padded windows go to the earlier event.
    """
    order = sorted(range(len(timestamps_ns)), key=lambda i: timestamps_ns[i])
    sorted_ts = [timestamps_ns[i] for i in order]
    ids: list[int | None] = [None] * len(timestamps_ns)
    for event_id, event in sorted(
        contact_events, key=lambda pair: pair[1].t_start_ns, reverse=True
    ):
        lo = bisect.bisect_left(sorted_ts, event.t_start_ns - pre_ns)
        hi = bisect.bisect_right(sorted_ts, event.t_end_ns + post_ns)
        for position in range(lo, hi):
            ids[order[position]] = event_id
    return ids


def stamps_stall(timestamps_ns: Sequence[int]) -> bool:
    """Say whether a stream's header stamps ever repeat or go back between frames."""
    return any(b <= a for a, b in itertools.pairwise(timestamps_ns))


def selection_clock(streams: Sequence[Sequence[dict]]) -> str:
    """Return the clock events and kept windows are computed on, for one analysis.

    ``"header"`` (each row's ``timestamp_ns``) unless some sensor's header stamps
    stall or repeat; then ``"log_time"`` (``_log_time_ns``) for every sensor, so
    windows from different sensors stay on one clock. A stalled stamp would give
    every frame of the stall the same time, so one touch inside it would keep, and
    tag as that contact, the whole stalled interval.
    """
    if any(stamps_stall([r["timestamp_ns"] for r in rows]) for rows in streams):
        return "log_time"
    return "header"


def clock_times(rows: Sequence[dict], clock: str) -> list[int]:
    """Return each row's time on ``clock`` (see ``selection_clock``)."""
    key = "_log_time_ns" if clock == "log_time" else "timestamp_ns"
    return [int(r[key]) for r in rows]


def in_windows(timestamp_ns: int, windows: Sequence[tuple[int, int]]) -> bool:
    """Whether a timestamp lies in any (sorted, merged) window."""
    i = bisect.bisect_right(windows, (timestamp_ns, float("inf"))) - 1
    return i >= 0 and windows[i][0] <= timestamp_ns <= windows[i][1]


class EventIds:
    """Hands out ``event_id`` values, unique across sensors and sensor kinds.

    One allocator per output: pass the same instance to every analysis whose events
    land in one ``tactile_events`` table (vision and taxel alike).
    """

    def __init__(self, start: int = 0) -> None:
        """Start numbering at ``start``."""
        self._next = start

    def take(self) -> int:
        """Return the next id."""
        event_id, self._next = self._next, self._next + 1
        return event_id


@dataclass(frozen=True)
class NumberedEvents:
    """One sensor's events with ids, the per-frame event ids and its kept windows."""

    events: list[tuple[int, Event]]  # (event_id, event), in extraction order
    frame_event_ids: list[int | None]  # per frame: the contact event's id, else None
    windows: list[tuple[int, int]]  # merged padded windows around contact and slip


def number_events(
    events: Sequence[Event],
    timestamps_ns: Sequence[int],
    pre_ns: int,
    post_ns: int,
    ids: EventIds,
) -> NumberedEvents:
    """Give one sensor's events ids from ``ids`` and derive its frames' ids and windows."""
    numbered = [(ids.take(), event) for event in events]
    contacts = [(event_id, e) for event_id, e in numbered if e.event_type == "contact"]
    return NumberedEvents(
        events=numbered,
        frame_event_ids=assign_event_ids(timestamps_ns, contacts, pre_ns, post_ns),
        windows=padded_windows(events, pre_ns, post_ns),
    )
