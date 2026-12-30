"""Desired-state client (fleet.desired.v1) on the delivery loop.

The cloud says how this robot should be configured; the robot polls, applies
what it understands, persists the last effective document, and reports. The
document is configuration only: a closed set of bounded keys that select
robot-owned local settings. Topics, paths, code and credentials are never taken
from it, because no key can carry them.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable
from functools import partial
from http import HTTPStatus
from pathlib import Path

import httpx

from bagel_mcp.provenance.atomic import atomic_write
from bagel_mcp.provenance.canonical import digest

SCHEMA = "fleet.desired.v1"
MAX_GAPS = 32
MAX_KEYS_REPORTED = 32
MAX_DETAIL = 500
SHORT_DETAIL = 80  # used when a report is rebuilt after HTTP 413
MAX_LABELS = 16
MIN_BACKOFF_SECONDS = 10
MAX_BACKOFF_SECONDS = 300
# Fallback only: when a 409 carries no last_accepted_sequence (an older fleet
# service), the robot jumps forward by this bounded step. Remove once every
# fleet service returns last_accepted_sequence.
SEQUENCE_JUMP_AFTER_CONFLICT = 1000
GAP_KINDS = frozenset(
    {
        "expired_before_delivery",
        "reverted_offline",
        "truncated_at_max_bytes",
        "apply_failed",
    }
)
# Same patterns as the fleet service's validator, so a report never carries a
# value it refuses.
LABEL = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,63}$")
UNKNOWN_KEY = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
NEVER_RESEND = frozenset(
    {
        HTTPStatus.BAD_REQUEST,
        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        HTTPStatus.UNPROCESSABLE_ENTITY,
    }
)

# Declared on each GET /v1/desired/next when this agent can time overlays.
OVERLAY_EXPIRY = "overlay_expiry.v1"

log = logging.getLogger("fleet-desired")


def suspend_aware_clock() -> Callable[[], float] | None:
    """Return a monotonic clock that keeps counting through suspend, or None.

    Overlay deadlines must survive a suspended machine (CLOCK_BOOTTIME on
    Linux; CLOCK_MONOTONIC does not count suspend). Without such a clock the
    agent never asks for overlays, so the cloud withholds them.
    """
    clock_id = getattr(time, "CLOCK_BOOTTIME", None)
    return None if clock_id is None else partial(time.clock_gettime, clock_id)


def compose(base: dict, overlays: list[dict]) -> dict:
    """Return base with each overlay's document applied in order, later wins."""
    effective = dict(base)
    for overlay in overlays:
        effective.update(overlay["document"])
    return effective


def _overlay_shape(overlay: object) -> bool:
    seconds = overlay.get("expires_in_seconds") if isinstance(overlay, dict) else None
    return (
        isinstance(overlay, dict)
        and isinstance(overlay.get("overlay_id"), str)
        and isinstance(overlay.get("document"), dict)
        and not isinstance(seconds, bool)
        and isinstance(seconds, int | float)
        and math.isfinite(seconds)
        and seconds >= 0
    )


def _layers(response: dict) -> tuple[dict, list[dict]]:
    """Return the response's base and overlays; raise ValueError if inconsistent.

    A response without base (an older fleet service) is its effective document
    with no overlays.
    """
    if "base" not in response:
        return response["effective"], []
    base, overlays = response["base"], response.get("overlays") or []
    if (
        not isinstance(base, dict)
        or digest(base) != response.get("base_digest")
        or not isinstance(overlays, list)
        or not all(_overlay_shape(o) for o in overlays)
        or digest(compose(base, overlays)) != response["effective_digest"]
    ):
        raise ValueError("inconsistent base and overlays")
    return base, overlays


def _level(value: object) -> object:
    if value not in ("normal", "detailed"):
        raise ValueError("recorder.level must be normal or detailed")
    return value


def _max_bytes(value: object) -> object:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2 << 30:
        raise ValueError("recorder.max_bytes must be an integer from 1 to 2 GiB")
    return value


def _threshold(value: object) -> object:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 1:
        raise ValueError("upload.threshold must be a number from 0 to 1")
    return value


def _labels(value: object) -> object:
    if (
        not isinstance(value, list)
        or len(value) > MAX_LABELS
        or not all(isinstance(item, str) and LABEL.fullmatch(item) for item in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError("labels must be up to 16 distinct lowercase identifiers")
    return value


# The closed key set of fleet.desired.v1 with its bounds. Adding a key is a
# reviewed contract change on both sides.
KEYS: dict[str, Callable[[object], object]] = {
    "recorder.level": _level,
    "recorder.max_bytes": _max_bytes,
    "upload.threshold": _threshold,
    "labels": _labels,
}


class KeyUnsupportedError(Exception):
    """An applier's key is understood but not available on this robot."""


def _keep(value: object) -> None:
    """Labels take effect by being persisted with the applied state."""


# Keys this agent can apply, each with a handler that receives the value, or
# None when the key left the document. Others are reported as unsupported.
# recorder.* handlers belong to the capture runtime (see appliers_for), and
# upload.threshold arrives with the upload gate later.
APPLIERS: dict[str, Callable[[object], None]] = {"labels": _keep}


NOT_REVERTED = "; not reverted: "


HELD_AT_NORMAL = "held at normal: recorder.max_bytes not installed"
LEVEL_NOT_NORMAL = "kept: the level is not confirmed at normal"


def _cap_problem(effective: dict) -> str | None:
    """Return why the document's cap must be refused, or None if it is valid or absent."""
    if "recorder.max_bytes" not in effective:
        return None
    try:
        KEYS["recorder.max_bytes"](effective["recorder.max_bytes"])
    except ValueError as exc:
        return _printable(exc, MAX_DETAIL)
    return None


def _cap_invalid(effective: dict) -> bool:
    """Return True if the document asks for a cap this robot must refuse."""
    return _cap_problem(effective) is not None


def _recorder_order(effective: dict) -> Callable[[str], tuple]:
    """Order recorder changes so a detailed capture never runs uncapped.

    Going to detailed, the cap is installed first. Going to normal (the level
    set to normal, invalid, or withdrawn), the level changes first and only
    then is the cap changed or lifted. This holds whether each key is updated
    or withdrawn. A detailed level whose cap is invalid is held at normal, so
    it is ordered like a move to normal.
    """
    to_normal = effective.get("recorder.level") != "detailed" or _cap_invalid(effective)
    first, second = ("recorder.level", "recorder.max_bytes")[:: 1 if to_normal else -1]
    rank = {first: 0, second: 1}
    return lambda key: (rank.get(key, 2), key)


def _journal_shape(state: object) -> bool:
    return (
        isinstance(state, dict)
        and type(state.get("sequence")) is int
        and state["sequence"] >= 0
        and isinstance(state.get("applied"), dict)
        and isinstance(state.get("keys"), dict)
        and isinstance(state.get("gaps"), list)
        and all(isinstance(g, dict) for g in state["gaps"])
        and isinstance(state.get("effective", {}), dict)
        and isinstance(state.get("base", {}), dict)
        and isinstance(state.get("overlays", []), list)
        and all(_overlay_shape(o) for o in state.get("overlays", []))
        and isinstance(state.get("effective_digest", ""), str)
        and isinstance(state.get("identity", {}), dict)
        and isinstance(state.get("pending_report", {}), dict)
        and isinstance(state.get("report_gap_ids", []), list)
        and all(type(i) is int and i > 0 for i in state.get("report_gap_ids", []))
        and isinstance(state.get("pending_resets", []), list)
        and all(k in KEYS for k in state.get("pending_resets", []))
        and type(state.get("next_gap", 0)) is int
        and state.get("next_gap", 0) >= 0
    )


def appliers_for(runtime: object) -> dict[str, Callable[[object], None]]:
    """Return the applier table with the capture runtime's recorder handlers."""
    return {
        **APPLIERS,
        "recorder.level": runtime.set_level,
        "recorder.max_bytes": runtime.set_max_bytes,
    }


def record_truncations(state: DesiredState, events: list[dict]) -> None:
    """Turn the capture's truncation events into truncated_at_max_bytes gaps."""
    for event in events:
        state.gap(
            "recorder.max_bytes",
            "truncated_at_max_bytes",
            f"detailed window stopped at {event.get('window_bytes')} of "
            f"{event.get('max_bytes')} bytes",
        )


def _printable(text: str, limit: int) -> str:
    return "".join(c if c.isprintable() else "?" for c in str(text))[:limit]


def observed_digest(applied: dict) -> str | None:
    """Digest of what actually runs: the applied subset, or None if nothing is."""
    return digest(applied) if applied else None


class DesiredState:
    """Poll, apply, persist and report fleet.desired.v1 on the delivery loop."""

    def __init__(  # noqa: PLR0913 -- injected clocks and appliers
        self,
        root: Path | str,
        channel: object,
        local_identity: Callable[[], dict | None],
        *,
        appliers: dict[str, Callable[[object], None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        expiry_clock: Callable[[], float] | None = None,
    ) -> None:
        """Load the journal; local_identity returns tenant_id and installation_id.

        expiry_clock times overlays and must count suspend; by default the
        platform's suspend-aware clock, and without one overlays are not asked for.
        """
        self.path = Path(root) / "desired.json"
        self.channel, self.local_identity = channel, local_identity
        self.appliers = APPLIERS if appliers is None else appliers
        self.clock = clock
        self.expiry_clock = expiry_clock or suspend_aware_clock()
        # Overlay deadlines on expiry_clock, by overlay_id. Never persisted: after
        # a restart only base applies until a fresh fetch succeeds.
        self.deadlines: dict[str, float] = {}
        # True while the last poll failed, so an expiry then is reverted_offline.
        self.offline = False
        # Overlay ids already expired here, whether on arrival or at their
        # deadline: never applied again, and their gap is journaled once. Trimmed
        # to the ids the cloud still serves after each accepted fetch. The
        # contract never revives a finished overlay (a replay is "ended"), so an
        # expired id does not come back as live.
        self._late: set[str] = set()
        # Polling, reporting and retrying failed keys back off independently,
        # so a successful poll never resets the wait of a lane that keeps failing.
        self.backoff = {"poll": 0.0, "report": 0.0, "apply": 0.0}
        self.booted = False
        # True once, in this pass, the level could not be confirmed at normal:
        # until then no cap is lifted, so detailed never runs uncapped.
        self._level_unconfirmed = False
        # True while a key's applier failed in the last pass: the document is
        # applied again on a later tick, with backoff, until it goes through.
        self.retry_apply = False
        self._retrying = False
        self._apply_failed = False
        # Set on any 403 and cleared by an accepted poll: while the credential
        # is refused, the report lane sends nothing.
        self.forbidden = False
        self.retry_at = {"poll": 0.0, "report": 0.0, "apply": 0.0}
        self.state = self._load()

    @staticmethod
    def _empty() -> dict:
        return {"sequence": 0, "applied": {}, "keys": {}, "gaps": [], "dropped_reports": 0}

    def _load(self) -> dict:
        """Read the journal; a corrupt one is set aside and the client starts fresh.

        The sequence then recovers through last_accepted_sequence or a 409.
        """
        if not self.path.exists():
            return self._empty()
        try:
            state = json.loads(self.path.read_text())
            if not _journal_shape(state):
                raise ValueError("unexpected journal shape")
            return state
        except (OSError, ValueError) as exc:
            log.warning("Desired-state journal unreadable (%s); set aside", type(exc).__name__)
            try:
                self.path.replace(self.path.with_suffix(".json.corrupt"))
            except OSError:
                log.warning("Desired-state journal could not be set aside")
            state = self._empty()
            state["quarantined_journals"] = 1
            return state

    def save(self) -> None:
        """Persist before any report so a restart never reuses a sequence."""
        atomic_write(self.path, self.state)

    # Boot ---------------------------------------------------------------

    def reapply(self) -> None:
        """Apply the current document again, e.g. after a new capture refused it."""
        if self.state.get("effective") is not None:
            self._apply(self.state["effective"], report=True)

    def boot(self) -> None:
        """Apply the last persisted document without network.

        An unreadable local identity defers this to the next tick; only a
        positive mismatch (or a corrupt document) discards the document.
        """
        effective = self.state.get("effective")
        if effective is None:
            self.booted = True
            return
        mine = self.local_identity()
        if mine is None:
            log.warning("Local identity unavailable; persisted desired state kept for later")
            return
        held = self.state.get("identity", {})
        if (
            held.get("installation_id") != mine.get("installation_id")
            or held.get("tenant_id") != mine.get("tenant_id")
            or digest(effective) != self.state.get("effective_digest")
        ):
            log.warning("Persisted desired state belongs to another enrollment; discarded")
            self.state = self._empty()
            self.save()
        else:
            if "base" in self.state:
                # Overlays are never re-applied on their own: base only, until
                # a fresh fetch succeeds.
                self.state["overlays"] = []
                if digest(self.state["base"]) != self.state["effective_digest"]:
                    self.state["effective"] = effective = self.state["base"]
                    self.state["effective_digest"] = digest(effective)
                    self.state["report_due"] = True
                self.save()
            self._apply(effective, report=True)  # reported once the robot is online
        self.booted = True

    # Polling ------------------------------------------------------------

    def tick(self) -> None:
        """One poll: fetch, apply a changed document, then send due reports."""
        if not self.booted:
            self.boot()
        self.expire()
        self.retry_resets()
        self.retry_failed()
        if self.clock() < self.retry_at["poll"]:
            self._flush_due()  # reports keep their own schedule during a poll outage
            return
        extra = {}
        if self.expiry_clock is not None:
            extra["params"] = {"capabilities": OVERLAY_EXPIRY}
            t0 = self.expiry_clock()  # just before sending, never on receipt
        try:
            response = self.channel.request("GET", "next", prefix="desired", **extra)
            self.offline = False  # the cloud answered, whatever the body says
        except httpx.HTTPStatusError as exc:
            self.offline = True
            self._refused(exc.response.status_code, "poll")
            # A deadline may have passed while the request blocked. After the
            # backoff, so a failing save cannot skip it.
            self.expire()
            self._flush_due()  # nothing goes out after a 403 (the forbidden flag)
            return
        except httpx.RequestError as exc:
            log.warning("Desired state unavailable: %s", type(exc).__name__)
            self.offline = True
            self._back_off("poll")
            self.expire()
            self._flush_due()
            return
        if not self._accept(response, t0 if extra else None):
            return
        self._back_off("poll", reset=True)
        self.forbidden = False
        self._flush_due()

    def _flush_due(self) -> None:
        """Send a due report when the report lane allows, for this enrollment only."""
        if self.forbidden or self.clock() < self.retry_at["report"]:
            return
        mine = self.local_identity()
        held = self.state.get("identity") or {}
        if mine is None or (mine.get("tenant_id"), mine.get("installation_id")) != (
            held.get("tenant_id"),
            held.get("installation_id"),
        ):
            return  # the journal belongs to an enrollment this robot no longer holds
        self.flush()

    def _accept(self, response: object, t0: float | None) -> bool:
        """Validate a response and apply its document if it changed.

        t0 is the expiry clock just before the request was sent, or None when
        overlays were not asked for.
        """
        try:
            identity, effective = response["identity"], response["effective"]
            ok = (
                response["schema"] == SCHEMA
                and isinstance(effective, dict)
                and digest(effective) == response["effective_digest"]
                and isinstance(identity["credential_generation"], int)
            )
            base, overlays = _layers(response) if ok else ({}, [])
        except (KeyError, TypeError, ValueError, AttributeError):
            ok = False
        mine = self.local_identity() or {}
        if not ok or (identity.get("tenant_id"), identity.get("installation_id")) != (
            mine.get("tenant_id"),
            mine.get("installation_id"),
        ):
            log.warning("Desired state response refused: malformed or for another enrollment")
            return False
        enrollment = {
            "tenant_id": identity["tenant_id"],
            "installation_id": identity["installation_id"],
            "credential_generation": identity["credential_generation"],
        }
        if self.state.get("identity") not in (None, enrollment):
            # Re-paired: the old document and sequence belong to the old credential,
            # but the robot does not change with it. A revert that failed stays
            # pending, so a stuck detailed capture is still brought to normal.
            self._apply({}, report=False)
            outstanding = [k for k in self.state.get("pending_resets") or [] if k in KEYS]
            self.state = self._empty()
            if outstanding:
                self.state["pending_resets"] = outstanding
            self._late = set()  # ids of the old enrollment
        self.state["identity"] = enrollment
        self._resume(response.get("last_accepted_sequence"))
        live, deadlines = [], {}
        for overlay in overlays if t0 is not None else []:
            overlay_id = overlay["overlay_id"]
            if overlay_id in self._late:
                # Already expired here. The local deadline runs ahead of the
                # cloud by the round trip, so the cloud may still serve it.
                log.info("Desired overlay %s already expired locally; not applied", overlay_id)
                continue
            deadline = t0 + overlay["expires_in_seconds"]
            if self.expiry_clock() < deadline:
                live.append(overlay)
                deadlines[overlay_id] = deadline
            else:
                self._late.add(overlay_id)
                self._overlay_gap(overlay, "expired_before_delivery", "expired before delivery")
        self._adopt(base, live, deadlines)
        self._late &= {o["overlay_id"] for o in overlays if t0 is not None}
        return True

    # Overlays -----------------------------------------------------------

    def expire(self) -> None:
        """Drop overlays past their deadline and apply base plus the rest.

        The recomputed document's digest is what the cloud expects, so the next
        report is in sync without another fetch.
        """
        if not self.deadlines:
            return
        now = self.expiry_clock()
        due = {i for i, deadline in self.deadlines.items() if deadline <= now}
        if not due:
            return
        overlays = self.state.get("overlays") or []
        base = self.state.get("base") or {}
        remaining = [o for o in overlays if o["overlay_id"] not in due]
        for overlay in overlays:
            overlay_id = overlay["overlay_id"]
            if overlay_id not in due or overlay_id in self._late:
                continue  # gaps once per overlay, even if adopting is retried
            self._late.add(overlay_id)  # never re-applied from a later fetch
            if self.offline:
                # Every offline expiry is reported, even one that changes no
                # value (equal to base or masked by a later overlay); applying
                # is skipped when nothing changed. In memory first: a failing
                # save loses none of them.
                self._overlay_gap(overlay, "reverted_offline", "expired while offline")
        kept = {i: d for i, d in self.deadlines.items() if i not in due}
        self._adopt(base, remaining, kept)  # saves the gaps too

    def _overlay_gap(self, overlay: dict, kind: str, what: str) -> None:
        """Journal a gap per known key; saved by the caller's next save."""
        detail = f"overlay {overlay['overlay_id']} {what} ({overlay.get('expires_at')})"
        for key in sorted(k for k in overlay["document"] if k in KEYS):
            self.gap(key, kind, detail, save=False)

    def _adopt(self, base: dict, overlays: list[dict], deadlines: dict[str, float]) -> None:
        """Persist base and live overlays; apply their composition if it changed.

        The overlays' deadlines are installed as soon as the document is
        durable: if that first save fails, the old overlays keep theirs, and a
        later failure (while applying) cannot leave an overlay without one.
        """
        effective = compose(base, overlays)
        effective_digest = digest(effective)
        if effective_digest != self.state.get("effective_digest"):
            fields = ("effective", "effective_digest", "report_due", "base", "overlays")
            previous = {k: self.state[k] for k in fields if k in self.state}
            self.state.update(base=base, overlays=overlays)
            self.state["effective"] = effective
            self.state["effective_digest"] = effective_digest
            self.state["report_due"] = True  # every new document is acknowledged
            try:
                self.save()  # the document is durable before any effect
            except Exception:
                # Not adopted: the next poll of this document must apply it.
                for key in fields:
                    self.state.pop(key, None)
                self.state.update(previous)
                raise
            self.deadlines = deadlines
            self._back_off("apply", reset=True)  # a new document's retries start short
            self._apply(effective, report=True)
        else:
            self.deadlines = deadlines  # the same document is already in effect
            self.state.update(base=base, overlays=overlays)
            self.save()

    # Applying -----------------------------------------------------------

    def _apply(self, effective: dict, report: bool) -> None:
        foreign, unreportable, applied, keys = {}, 0, {}, {}
        # Keys that were applied or attempted (and may have half-applied) are
        # reverted when they leave the document. A reset still pending for a
        # key that stays in the document is kept until that key is applied.
        # A reset still pending (for example carried over a re-pairing) counts
        # as attempted, so a withdrawn key is retried here, not dropped.
        attempted = (
            set(self.state["applied"])
            | {k for k in self.state["keys"] if k in KEYS}
            | {k for k in self.state.get("pending_resets") or [] if k in KEYS}
        )
        self.state["pending_resets"] = [
            k for k in self.state.get("pending_resets") or [] if k in effective
        ]
        # Why the requested cap is not installed (None while it is), and whether
        # a valid cap was refused by the capture.
        cap = {"cause": _cap_problem(effective), "refused": False}
        self._level_unconfirmed = False
        self._apply_failed = False
        for key in sorted(set(effective) | attempted, key=_recorder_order(effective)):
            if key not in effective:
                self._withdraw(key, keys)
                continue
            status = self._apply_one(key, effective[key], cap)
            if status is None:
                applied[key] = effective[key]
            if key in KEYS:
                keys[key] = status or {"status": "applied"}
            elif UNKNOWN_KEY.fullmatch(key):
                foreign[key] = status  # never silently omitted: the cloud must see the drift
            else:
                unreportable += 1  # the cloud refuses such names; counted locally
        # At most 32 keys in total: known keys first, then foreign ones. The
        # report has no field for the rest, so they are counted locally.
        room = max(0, MAX_KEYS_REPORTED - len(keys))
        for key in sorted(foreign)[:room]:
            keys[key] = foreign[key]
        omitted = max(0, len(foreign) - room)
        if unreportable or omitted:
            log.warning(
                "Desired document keys not reported: %d refused names, %d over the cap",
                unreportable,
                omitted,
            )
        if cap["refused"]:
            self._revert_refused_cap(keys)
        changed = keys != self.state["keys"] or applied != self.state["applied"]
        self.state.update(
            applied=applied, keys=keys, unreportable_keys=unreportable, omitted_keys=omitted
        )
        if changed and report:
            self.state["report_due"] = True
        self.retry_apply = self._apply_failed
        self._back_off("apply", reset=not self._apply_failed)
        self.save()

    def retry_failed(self) -> None:
        """Apply the unchanged document again while one of its keys failed.

        A key whose applier failed (for example a command that timed out, which
        the capture may still have taken) is retried with backoff. The whole
        document goes through _apply, so its ordering holds on every retry.
        A key that fails again adds no gap; a first failure during a retry does.
        """
        effective = self.state.get("effective")
        if not self.retry_apply or effective is None or self.clock() < self.retry_at["apply"]:
            return
        self._retrying = True
        try:
            self._apply(effective, report=True)
        finally:
            self._retrying = False

    def _apply_one(self, key: str, value: object, cap: dict) -> dict | None:
        """Apply one key; None when applied, else its report status.

        Only a FAILED cap holds detailed at normal; an unsupported one does not,
        so on a robot without levels both keys report unsupported.
        """
        if key == "recorder.level" and value == "detailed" and cap["cause"]:
            return self._hold_at_normal(cap["cause"])
        status = self._apply_key(key, value)
        if status is None and key in self.state["pending_resets"]:
            self.state["pending_resets"].remove(key)  # superseded by the new value
        if key == "recorder.level" and status and status["status"] == "failed":
            self._level_unconfirmed = True  # the capture may still be detailed
            if value == "normal" and key not in self.state["pending_resets"]:
                # Retried ahead of any cap reset on later ticks, so the cap is
                # never lifted before the move to normal is confirmed.
                self.state["pending_resets"].insert(0, key)
        if key == "recorder.max_bytes" and status and status["status"] == "failed":
            # A valid cap the capture refused (an invalid one is reverted inline).
            cap["refused"] = cap["cause"] is None
            cap["cause"] = cap["cause"] or status.get("detail", "")
        return status

    def _hold_at_normal(self, cause: str) -> dict:
        """Keep the capture at normal when the requested cap was not installed.

        The cap's own failure (for example a recorder reason code) is carried
        into the level's status.
        """
        held = f"{HELD_AT_NORMAL} ({cause})"
        error = self._revert("recorder.level")
        pending = self.state.setdefault("pending_resets", [])
        if error:
            if "recorder.level" not in pending:
                pending.append("recorder.level")
            return {
                "status": "failed",
                "detail": _printable(f"{held}{NOT_REVERTED}{error}", MAX_DETAIL),
            }
        if "recorder.level" in pending:
            pending.remove("recorder.level")
        return {"status": "failed", "detail": _printable(held, MAX_DETAIL)}

    def _revert_refused_cap(self, keys: dict) -> None:
        """Revert a cap the capture refused, only after the level is at normal.

        Runs after every key in the document, so the level has already been
        held at normal (or never went detailed): the capture is never detailed
        and uncapped, even for a moment. While a level reset is still pending,
        the old cap stays.
        """
        pending = self.state["pending_resets"]
        if "recorder.level" in pending:
            return
        # Also on a first refusal: a refused command may still take effect late.
        error = self._revert("recorder.max_bytes")
        if error:
            if "recorder.max_bytes" not in pending:
                pending.append("recorder.max_bytes")
            status = keys["recorder.max_bytes"]
            status["detail"] = _printable(
                f"{status.get('detail', '')}{NOT_REVERTED}{error}", MAX_DETAIL
            )
        elif "recorder.max_bytes" in pending:
            pending.remove("recorder.max_bytes")

    def _withdraw(self, key: str, keys: dict) -> None:
        """Revert a key that left the document.

        A revert that fails stays pending and is reported, so a withdrawn
        setting is never silently left running.
        """
        error = self._revert(key)
        pending = self.state["pending_resets"]
        if error:
            keys[key] = {"status": "failed", "detail": "not reverted: " + error}
            if key not in pending:
                pending.append(key)
        elif key in pending:
            pending.remove(key)

    def _revert(self, key: str, first: bool = True) -> str | None:
        """Revert a key that left the document; return the error, if any.

        Only the first failure is a gap; retries update the key status. A cap
        is never lifted while the level is not confirmed at normal: the old cap
        stays and its revert stays pending.
        """
        if key == "recorder.max_bytes" and self._level_unconfirmed:
            error = LEVEL_NOT_NORMAL
        else:
            try:
                error = self._run(key, None)
            except KeyUnsupportedError:
                return None
            if error and key == "recorder.level":
                self._level_unconfirmed = True
        if error and first and not self._failed_before(key):
            self.gap(key, "apply_failed", "not reverted: " + error)
        return error

    def retry_resets(self) -> None:
        """Retry reverts that failed earlier; the document itself is unchanged."""
        pending = self.state.get("pending_resets") or []
        if not pending:
            return
        still = []
        effective = self.state.get("effective") or {}
        self._level_unconfirmed = False
        # The level first: a pending cap is retried only once it is at normal.
        for key in sorted(pending, key=lambda k: k != "recorder.level"):
            if self._revert(key, first=False):
                still.append(key)
            elif key == "recorder.level" and effective.get(key) == "normal":
                # The explicit move to normal went through on retry.
                self.state["keys"][key] = {"status": "applied"}
                self.state["applied"][key] = "normal"
            elif key in effective:  # an invalid value: still failed, now reverted
                status = self.state["keys"].get(key) or {"status": "failed"}
                status["detail"] = status.get("detail", "").split(NOT_REVERTED)[0]
                self.state["keys"][key] = status
            else:
                self.state["keys"].pop(key, None)
        self.state["pending_resets"] = still
        if still != pending:
            self.state["report_due"] = True
        self.save()

    def _apply_key(self, key: str, value: object) -> dict | None:
        """Return None when applied, else the status entry for the report."""
        if key not in KEYS:
            # Never applied: no key outside the closed set can select anything.
            return {"status": "unsupported", "detail": "unknown key"}
        try:
            KEYS[key](value)
        except ValueError as exc:
            detail = _printable(exc, MAX_DETAIL)
            if key in self.state["applied"] or key in self.state["keys"]:
                # Revert anything applied or attempted (an attempt that timed
                # out may still have taken effect), so observed_digest matches
                # what runs. A revert that fails stays pending and is retried.
                error = self._revert(key)
                pending = self.state.setdefault("pending_resets", [])
                if error:
                    if key not in pending:
                        pending.append(key)
                    detail = _printable(f"{detail}{NOT_REVERTED}{error}", MAX_DETAIL)
                elif key in pending:
                    pending.remove(key)  # reverted now
            return {"status": "failed", "detail": detail}
        if key not in self.appliers:
            return {"status": "unsupported", "detail": "not supported by this agent"}
        try:
            error = self._run(key, value)
        except KeyUnsupportedError:
            return {"status": "unsupported", "detail": "not configured on this robot"}
        return self._failed(key, error) if error else None

    def _failed_before(self, key: str) -> bool:
        """Return True on a retry of a key that had already failed: no new gap.

        state["keys"] still holds the previous pass's statuses until _apply ends.
        """
        return self._retrying and self.state["keys"].get(key, {}).get("status") == "failed"

    def _failed(self, key: str, error: str) -> dict:
        """Flag the document for a retry; only the first failure is a gap."""
        self._apply_failed = True
        if not self._failed_before(key):
            self.gap(key, "apply_failed", error)
        return {"status": "failed", "detail": error}

    def _run(self, key: str, value: object) -> str | None:
        handler = self.appliers.get(key)
        if handler is None:
            return None
        try:
            handler(value)
        except KeyUnsupportedError:
            raise
        except Exception as exc:
            log.warning("Desired key %s could not be applied: %s", key, type(exc).__name__)
            return _printable(f"{type(exc).__name__}: {exc}", MAX_DETAIL)
        return None

    # Reporting ----------------------------------------------------------

    def gap(self, key: str, kind: str, detail: str = "", *, save: bool = True) -> None:
        """Journal a gap about a known key; it rides the next report."""
        if kind not in GAP_KINDS or key not in KEYS:
            raise ValueError("unknown gap kind or key")
        self.state["next_gap"] = self.state.get("next_gap", 0) + 1
        entry = {
            "id": self.state["next_gap"],
            "key": key,
            "kind": kind,
            "detail": _printable(detail, MAX_DETAIL),
        }
        gaps = self.state["gaps"] + [entry]
        # Trim the oldest. A trimmed gap already in the pending report is
        # still delivered by it; any other is counted as lost.
        pending = set(self.state.get("report_gap_ids", []))
        lost = [g for g in gaps[:-MAX_GAPS] if g.get("id") not in pending]
        self.state["dropped_gaps"] = self.state.get("dropped_gaps", 0) + len(lost)
        self.state["gaps"] = gaps[-MAX_GAPS:]
        self.state["report_due"] = True
        if save:
            self.save()

    def _build(self, detail_limit: int = MAX_DETAIL) -> dict:
        def short(entry: dict) -> dict:
            entry = {k: v for k, v in entry.items() if k != "id"}  # the id stays local
            if "detail" in entry:
                entry["detail"] = entry["detail"][:detail_limit]
            return entry

        self.state["sequence"] += 1
        return {
            "schema": SCHEMA,
            "sequence": self.state["sequence"],
            "effective_digest": self.state.get("effective_digest"),
            "observed_digest": observed_digest(self.state["applied"]),
            "keys": {key: short(value) for key, value in self.state["keys"].items()},
            "gaps": [short(entry) for entry in self.state["gaps"]],
        }

    def _install_report(self, detail_limit: int = MAX_DETAIL, shortened: bool = False) -> None:
        """Build the next report and make its sequence and body durable.

        If the save fails, the in-memory state is rolled back and the error is
        re-raised, so no report is ever sent without being on disk first.
        """
        fields = ("pending_report", "report_gap_ids", "report_due", "shortened", "sequence")
        previous = {k: self.state[k] for k in fields if k in self.state}
        self.state["pending_report"] = self._build(detail_limit)
        self.state["report_gap_ids"] = [g.get("id") for g in self.state["gaps"]]
        self.state.pop("report_due", None)
        if shortened:
            self.state["shortened"] = True
        try:
            self.save()  # sequence and body are durable before sending
        except Exception:
            for key in fields:
                self.state.pop(key, None)
            self.state.update(previous)
            raise

    def flush(self) -> None:
        """Send the pending report, building one when a change or gap is due."""
        if not self.state.get("pending_report"):
            if not self.state.get("report_due") or not self.state.get("effective_digest"):
                return
            self._install_report()
        body = self.state["pending_report"]
        try:
            self.channel.request("POST", "report", body, prefix="desired")
        except httpx.HTTPStatusError as exc:
            self._report_refused(exc.response)
            return
        except httpx.RequestError as exc:
            log.warning("Desired report unavailable: %s", type(exc).__name__)
            self._back_off("report")
            return  # resent unchanged later; the cloud treats it as a duplicate
        self._back_off("report", reset=True)
        self._sent()

    def _sent(self) -> None:
        self._forget_sent_gaps()
        self.state.pop("pending_report", None)
        self.state.pop("shortened", None)
        if self.state["gaps"]:
            self.state["report_due"] = True  # gaps that arrived while sending
        self.save()

    def _resume(self, accepted: object) -> bool:
        """Never send a sequence at or below the cloud's last accepted one."""
        if isinstance(accepted, bool) or not isinstance(accepted, int) or accepted < 0:
            return False
        self.state["sequence"] = max(self.state["sequence"], accepted)
        return True

    def _report_refused(self, response: httpx.Response) -> None:
        code = response.status_code
        if code == HTTPStatus.CONFLICT:
            # Lower or conflicting sequence: resume after the cloud's last
            # accepted sequence, refetch on the next tick, and report afresh.
            try:
                accepted = response.json().get("last_accepted_sequence")
            except (ValueError, AttributeError):
                accepted = None
            if not self._resume(accepted):
                log.warning("Desired report conflict without last_accepted_sequence")
                self.state["sequence"] += SEQUENCE_JUMP_AFTER_CONFLICT
            self._discard(report_due=True)
            self._back_off("report")  # a server that keeps refusing is not hammered
            return
        if code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE and not self.state.get("shortened"):
            log.warning("Desired report too large; rebuilt once with shorter details")
            self._discard(report_due=True)
            self._install_report(SHORT_DETAIL, shortened=True)
            self.flush()
            return
        if code in NEVER_RESEND:
            log.warning("Desired report rejected: HTTP %s; not resent", code)
            # Counted and logged locally only: the fleet service has no gap kind
            # for this yet, and an unknown kind would get every later report
            # rejected too. The rejected body's gaps go with it, so a bad gap
            # cannot loop.
            self.state["dropped_reports"] = self.state.get("dropped_reports", 0) + 1
            self._forget_sent_gaps()
            self._discard(report_due=False)
            self._back_off("report")
            return
        self._refused(code, "report")

    def _forget_sent_gaps(self) -> None:
        sent = set(self.state.pop("report_gap_ids", []))
        self.state["gaps"] = [g for g in self.state["gaps"] if g.get("id") not in sent]

    def _discard(self, report_due: bool) -> None:
        self.state.pop("pending_report", None)
        self.state.pop("report_gap_ids", None)
        self.state.pop("shortened", None)
        if report_due:
            self.state["report_due"] = True
        self.save()

    def _refused(self, code: int, what: str) -> None:
        # 403: keep running the persisted state and never apply a refused
        # response; certificates are reloaded on every request, so the next
        # attempt uses a renewed credential. 503 and anything else: back off.
        log.warning("Desired %s refused: HTTP %s", what, code)
        if code == HTTPStatus.FORBIDDEN:
            self.forbidden = True
        self._back_off(what)

    def _back_off(self, lane: str, reset: bool = False) -> None:
        if reset:
            self.backoff[lane], self.retry_at[lane] = 0.0, 0.0
            return
        wait = min(MAX_BACKOFF_SECONDS, max(MIN_BACKOFF_SECONDS, self.backoff[lane] * 2))
        self.backoff[lane], self.retry_at[lane] = wait, self.clock() + wait
