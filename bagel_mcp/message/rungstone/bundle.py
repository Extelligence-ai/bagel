"""A message dataset for Rungstone bundles."""

import heapq
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

import pyarrow as pa

from bagel_mcp.di import module
from bagel_mcp.message import base
from bagel_mcp.source.rungstone.bundle import RungstoneBundle
from bagel_mcp.topic.rungstone.bundle import _topic


def _epoch(value: object) -> float | None:
    """ISO 8601 -> epoch seconds; timestamps without an offset are treated as UTC."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


class MessageDataset(base.MessageDataset):
    """A message dataset for Rungstone bundles.

    Rows with a ``ts`` column (historian, alarms, trips) carry their own time.
    Rows without one (tags, logic_citations) have no instant of their own and
    carry the manifest's ``created_at``: one constant, so time windows behave
    deterministically without inventing a time series.
    """

    def _messages(
        self,
        data_source: RungstoneBundle,
        topics: list[str],
        start_seconds_inclusive: float | None,
        end_seconds_inclusive: float | None,
    ) -> Iterator[tuple[str, float, dict[str, Any]]]:
        """Return an iterator of topic name, timestamp in seconds, and message."""
        created = _epoch(data_source.manifest.get("created_at"))
        default = 0.0 if created is None else created

        heap: list[tuple[float, int, str, dict[str, Any]]] = []
        tie = 0
        for topic in topics:
            for row in _topic(data_source, topic).to_pylist():
                stamped = _epoch(row.get("ts"))
                seconds = default if stamped is None else stamped
                if start_seconds_inclusive is not None and seconds < start_seconds_inclusive:
                    continue
                if end_seconds_inclusive is not None and seconds > end_seconds_inclusive:
                    continue
                heapq.heappush(heap, (seconds, tie, topic, row))
                tie += 1

        while heap:
            seconds, _, topic, row = heapq.heappop(heap)
            yield (topic, seconds, row)

    def _to_json(self, message: dict[str, Any], struct: pa.StructType) -> dict[str, Any]:
        return message


def register() -> None:
    """Register module for dependency injection."""
    module.global_registry[__name__] = MessageDataset
