"""Recorder levels for the managed capture (fleet.desired.v1 recorder.* keys).

The operator owns what each level records: its optional `recorder` section in
the local sources configuration names, per level, the extra topics and the
minimum seconds between captures. The cloud only selects a level by name and
sets a byte cap; it never sends topics, rates or paths.

    "recorder": {"levels": {
        "normal":   {"topics": [], "min_interval_seconds": 60},
        "detailed": {"topics": ["pressure"], "min_interval_seconds": 5}}}
"""

from __future__ import annotations

import time
from collections.abc import Callable

from bagel_mcp.sink.publish.delivery import contract
from bagel_mcp.sink.publish.delivery.desired import KeyUnsupportedError

LEVELS = ("normal", "detailed")
DEFAULT_LEVEL = "normal"
MAX_INTERVAL_SECONDS = 86400
MAX_BYTES = 2 << 30


class RecorderUnsupportedError(KeyUnsupportedError):
    """No operator-configured recorder levels exist on this robot."""


def levels(config: dict, source: dict | None = None) -> dict | None:
    """Validate the operator's recorder section; None when it is absent.

    With a source, every level topic must be one the operator approved for it.
    """
    section = config.get("recorder")
    if section is None:
        return None
    if not isinstance(section, dict) or set(section) != {"levels"}:
        raise ValueError("Recorder configuration takes only 'levels'.")
    named = section["levels"]
    if not isinstance(named, dict) or set(named) != set(LEVELS):
        raise ValueError("Recorder levels must be exactly normal and detailed.")
    approved = set(source.get("topics", [])) if source is not None else None
    result = {}
    for name in LEVELS:
        level = named[name]
        if not isinstance(level, dict) or set(level) != {"topics", "min_interval_seconds"}:
            raise ValueError("A recorder level takes topics and min_interval_seconds.")
        topics = level["topics"]
        if (
            not isinstance(topics, list)
            or len(topics) > contract.MAX_TOPICS
            # Types first: set() of an unhashable entry would raise TypeError.
            or any(not isinstance(t, str) or not contract.TOPIC.fullmatch(t) for t in topics)
            or len(set(topics)) != len(topics)
        ):
            raise ValueError("Recorder level topics must be distinct explicit topic names.")
        if approved is not None and not set(topics) <= approved:
            raise ValueError("Recorder level topics must be approved for the capture source.")
        interval = level["min_interval_seconds"]
        if type(interval) is not int or not 0 <= interval <= MAX_INTERVAL_SECONDS:
            raise ValueError("min_interval_seconds must be an integer from 0 to 86400.")
        result[name] = {"topics": list(topics), "min_interval_seconds": interval}
    return result


def level_name(value: object) -> str:
    """Accept only a level the contract names; never a topic or a path."""
    if value is None:
        return DEFAULT_LEVEL
    if value not in LEVELS:
        raise ValueError("Unknown recorder level.")
    return value


def cap(value: object) -> int | None:
    """Accept a recorder.max_bytes value, or None for no cap beyond the quota."""
    if value is None or value == 0:
        return None
    if type(value) is not int or not 1 <= value <= MAX_BYTES:
        raise ValueError("recorder.max_bytes must be an integer from 1 to 2 GiB.")
    return value


class Recorder:
    """Worker-side level, rate and detailed-window byte cap; no I/O."""

    def __init__(self, configured: dict, clock: Callable[[], float] = time.monotonic) -> None:
        """Start at the normal level with no cap."""
        self.configured, self.clock = configured, clock
        self.level, self.max_bytes = DEFAULT_LEVEL, None
        self.window_bytes, self.truncated, self.last = 0, False, None

    def set_level(self, value: object) -> None:
        """Switch levels; a new detailed window starts with an empty byte count."""
        name = level_name(value)
        if name != self.level:
            self.level, self.window_bytes, self.truncated = name, 0, False

    def set_max_bytes(self, value: object) -> None:
        """Set or clear the detailed-window cap."""
        self.max_bytes = cap(value)

    def admit(self) -> str | None:
        """Return why a capture must be skipped ('rate' or 'max_bytes'), or None."""
        if self.level == "detailed" and self.max_bytes and self.window_bytes >= self.max_bytes:
            return "max_bytes"
        interval = self.configured[self.level]["min_interval_seconds"]
        if self.last is not None and self.clock() - self.last < interval:
            return "rate"
        return None

    def record(self, written: int) -> None:
        """Account one capture attempt and the bytes it left on disk.

        A capture that runs ends any stop by the cap, so the next stop (after
        the cap was raised past the window) is a new gap.
        """
        self.last, self.truncated = self.clock(), False
        if self.level == "detailed":
            self.window_bytes += written

    def first_truncation(self) -> bool:
        """Return True once per stop: when the cap first stops a capture since one ran."""
        if self.truncated:
            return False
        self.truncated = True
        return True
