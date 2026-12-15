"""A fake fleet.desired.v1 channel that validates reports like the fleet service.

Shared by in-image end-to-end tests; it needs no network and no server code.
"""

from __future__ import annotations

import re
from copy import deepcopy

import httpx

from bagel_mcp.provenance.canonical import digest

SCHEMA = "fleet.desired.v1"
CLOUD_KEYS = {"recorder.level", "recorder.max_bytes", "upload.threshold", "labels"}
CLOUD_GAP_KINDS = {
    "expired_before_delivery",
    "reverted_offline",
    "truncated_at_max_bytes",
    "apply_failed",
}
MAX_ENTRIES = 32  # the service caps keys and gaps per report
UNKNOWN_KEY = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
IDENTITY = {"tenant_id": "t1", "installation_id": "i1"}


def cloud_accepts(report: dict) -> bool:
    """Mirror the fleet service's report validator for the parts the robot controls."""
    keys, gaps = report.get("keys"), report.get("gaps")
    return (
        set(report) == {"schema", "sequence", "effective_digest", "observed_digest", "keys", "gaps"}
        and report["schema"] == SCHEMA
        and type(report["sequence"]) is int
        and isinstance(keys, dict)
        and len(keys) <= MAX_ENTRIES
        and all(k in CLOUD_KEYS or UNKNOWN_KEY.fullmatch(k) for k in keys)
        and all(v["status"] in ("applied", "unsupported", "failed") for v in keys.values())
        and isinstance(gaps, list)
        and len(gaps) <= MAX_ENTRIES
        and all(g["kind"] in CLOUD_GAP_KINDS and g.get("key") in CLOUD_KEYS for g in gaps)
    )


class DesiredCloud:
    """Serve one effective document and record the reports the cloud accepted."""

    def __init__(self, effective: dict | None = None) -> None:
        """Start with an effective document (empty by default)."""
        self.publish(effective or {})
        self.reports: list[dict] = []
        self.rejected: list[dict] = []

    def publish(self, effective: dict) -> None:
        """Change the robot's desired state, as a profile or asset version would."""
        self.effective = deepcopy(effective)

    def installation(self) -> dict:
        """Return the local enrollment the robot would read from its identity file."""
        return dict(IDENTITY)

    def request(
        self,
        method: str,
        route: str,
        body: dict | None = None,
        prefix: str = "",
        params: dict | None = None,
    ) -> dict:
        """Answer GET desired/next and POST desired/report."""
        if prefix != "desired":
            raise AssertionError("only the desired channel is served")
        if method == "GET" and route == "next":
            return {
                "schema": SCHEMA,
                "effective": deepcopy(self.effective),
                "effective_digest": digest(self.effective),
                "sources": [],
                "identity": {**IDENTITY, "asset_id": "a1", "credential_generation": 1},
                "server_time": "2026-12-09T12:00:00.000000+00:00",
            }
        if method == "POST" and route == "report":
            if not cloud_accepts(body):
                self.rejected.append(deepcopy(body))
                raise httpx.HTTPStatusError(
                    "rejected",
                    request=httpx.Request("POST", "https://cloud/v1/desired/report"),
                    response=httpx.Response(400, json={"detail": "invalid report"}),
                )
            self.reports.append(deepcopy(body))
            return {"accepted": True, "duplicate": False}
        raise AssertionError(f"unexpected {method} {route}")
