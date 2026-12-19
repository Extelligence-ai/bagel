"""Measure fleet upload request body sizes from local receipts (read-only).

    uv run python scripts/measure_fleet_request_sizes.py <releases-dir> <robot.crt>

Reads every capture receipt (`*/uploads/*.json`, `.confirmed`, `.oversize`) and the
robot certificate, and reports the worst-case presign request body size (proof
envelope + payload) and the canonical manifest size. Nothing is signed, sent or
written. Prints a JSON summary; exits 2 when any body is >= 6 KiB (the escalation
threshold) and 3 when any reaches the 8000-byte refusal limit.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from bagel_mcp.sink.publish.uploads import MAX_REQUEST_BODY_BYTES, measure_request

ESCALATE_BYTES = 6 * 1024


def main(argv: list[str]) -> int:
    """Print the size distribution; return the escalation exit status."""
    releases, certificate = Path(argv[0]), Path(argv[1]).read_text()
    sizes = []
    for receipt in sorted(releases.glob("*/uploads/*")):
        if receipt.suffix not in (".json", ".confirmed", ".oversize"):
            continue
        content = json.loads(receipt.read_text())
        if receipt.suffix == ".oversize":  # parked: the original receipt is nested
            content = content["receipt"]
        manifest = content["manifest"]
        sizes.append({"receipt": receipt.name, **measure_request(manifest, certificate)})
    bodies = sorted(s["body_bytes"] for s in sizes)

    def percentile(q: float) -> int | None:
        return bodies[min(len(bodies) - 1, int(q * len(bodies)))] if bodies else None

    report = {
        "receipts": len(sizes),
        "body_bytes": {"p50": percentile(0.5), "p95": percentile(0.95), "max": percentile(1.0)},
        "manifest_canonical_bytes_max": max(
            (s["manifest_canonical_bytes"] for s in sizes), default=None
        ),
        "at_or_over_6KiB": [s for s in sizes if s["body_bytes"] >= ESCALATE_BYTES],
    }
    print(json.dumps(report, indent=2))  # noqa: T201 -- CLI output
    if any(s["body_bytes"] >= MAX_REQUEST_BODY_BYTES for s in sizes):
        return 3
    return 2 if report["at_or_over_6KiB"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
