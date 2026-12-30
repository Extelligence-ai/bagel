from __future__ import annotations

import json
import time
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from bagel_mcp.sink.publish.delivery import contract, desired
from bagel_mcp.sink.publish.delivery.desired import DesiredState

MINE = {"tenant_id": "t1", "installation_id": "i1"}


def fetched(effective: dict, generation: int = 1, **extra: object) -> dict:
    return {
        "schema": desired.SCHEMA,
        "asset_id": "a1",
        "profile_id": "pickers",
        "effective": effective,
        "effective_digest": contract.digest(effective),
        "sources": [],
        "identity": {**MINE, "asset_id": "a1", "credential_generation": generation},
        "server_time": "2026-12-08T13:00:00.123456+00:00",
        **extra,
    }


def refused(code: int, body: dict | None = None) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        "refused",
        request=httpx.Request("GET", "https://control/v1/desired/next"),
        response=httpx.Response(code, json=body or {"detail": "no"}),
    )


CLOUD_GAP_KINDS = {
    "expired_before_delivery",
    "reverted_offline",
    "truncated_at_max_bytes",
    "apply_failed",
}


def cloud_accepts(report: dict) -> bool:
    """Mirror the fleet service's report validator for the parts the robot controls."""
    keys, gaps = report["keys"], report["gaps"]
    return (
        len(keys) <= desired.MAX_KEYS_REPORTED
        and all(k in desired.KEYS or desired.UNKNOWN_KEY.fullmatch(k) for k in keys)
        and all(v["status"] in ("applied", "unsupported", "failed") for v in keys.values())
        and len(gaps) <= desired.MAX_GAPS
        and all(g["kind"] in CLOUD_GAP_KINDS and g.get("key") in desired.KEYS for g in gaps)
    )


class Channel:
    def __init__(self, response: dict | None = None) -> None:
        self.response = response or fetched({"labels": ["site-b"]})
        self.reports: list[dict] = []
        self.attempts: list[dict] = []
        self.get_error: Exception | None = None
        self.post_errors: list[Exception] = []
        self.polls = 0
        self.params: list[dict | None] = []

    def request(
        self,
        method: str,
        route: str,
        body: dict | None = None,
        prefix: str = "",
        params: dict | None = None,
    ) -> dict:
        assert prefix == "desired"
        if method == "GET":
            assert route == "next"
            self.polls += 1
            self.params.append(params)
            if self.get_error:
                raise self.get_error
            return deepcopy(self.response)
        assert route == "report"
        self.attempts.append(deepcopy(body))
        if self.post_errors:
            raise self.post_errors.pop(0)
        if not cloud_accepts(body):
            raise refused(400)
        self.reports.append(deepcopy(body))
        return {"accepted": True, "duplicate": False}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


Make = Callable[..., DesiredState]


@pytest.fixture
def make(tmp_path: Path) -> Make:
    def build(
        channel: Channel,
        appliers: dict | None = None,
        clock: Clock | None = None,
        expiry_clock: Callable[[], float] | None = None,
    ) -> DesiredState:
        clock = clock or Clock()
        return DesiredState(
            tmp_path,
            channel,
            lambda: dict(MINE),
            appliers=appliers,
            clock=clock,
            expiry_clock=expiry_clock or clock,
        )

    return build


def journal(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "desired.json").read_text())


def test_applies_known_keys_persists_and_reports(make: Make, tmp_path: Path) -> None:
    seen = []
    channel = Channel(fetched({"labels": ["site-b"], "recorder.level": "detailed"}))
    state = make(channel, appliers={"labels": seen.append})
    state.tick()
    assert seen == [["site-b"]]
    [report] = channel.reports
    assert report["sequence"] == 1
    assert report["effective_digest"] == channel.response["effective_digest"]
    assert report["observed_digest"] == contract.digest({"labels": ["site-b"]})
    assert report["keys"]["labels"] == {"status": "applied"}
    assert report["keys"]["recorder.level"]["status"] == "unsupported"
    assert set(report) == {
        "schema",
        "sequence",
        "effective_digest",
        "observed_digest",
        "keys",
        "gaps",
    }
    saved = journal(tmp_path)
    assert saved["effective"] == channel.response["effective"]
    assert saved["effective_digest"] == channel.response["effective_digest"]
    state.tick()  # unchanged document: no new report
    assert len(channel.reports) == 1


def test_c1_reports_recorder_and_threshold_unsupported(make: Make) -> None:
    effective = {"recorder.level": "normal", "recorder.max_bytes": 1024, "upload.threshold": 0.5}
    channel = Channel(fetched(effective))
    make(channel).tick()
    [report] = channel.reports
    assert {k: v["status"] for k, v in report["keys"].items()} == dict.fromkeys(
        effective, "unsupported"
    )
    assert report["observed_digest"] is None


def test_boot_applies_persisted_document_without_network(make: Make, tmp_path: Path) -> None:
    seen = []
    make(Channel(), appliers={"labels": seen.append}).tick()

    offline = Channel()
    offline.get_error = httpx.ConnectError("offline")
    offline.post_errors = [httpx.ConnectError("offline")]
    rebooted = make(offline, appliers={"labels": seen.append})
    rebooted.boot()
    assert seen == [["site-b"], ["site-b"]]
    assert offline.polls == 0 and offline.attempts == []
    assert rebooted.state["applied"] == {"labels": ["site-b"]}


def test_boot_discards_document_of_another_enrollment(make: Make, tmp_path: Path) -> None:
    make(Channel()).tick()
    seen = []
    other = DesiredState(
        tmp_path,
        Channel(),
        lambda: {"tenant_id": "t1", "installation_id": "i2"},
        appliers={"labels": seen.append},
    )
    other.boot()
    assert seen == []
    assert "effective" not in journal(tmp_path)


def test_unknown_and_forbidden_keys_never_apply_and_are_reported(make: Make) -> None:
    effective = {
        "labels": ["site-b"],
        "recorder.topics": ["/cmd_vel"],
        "recorder.path": "/etc/passwd",
        "code": "import os",
        "credentials": {"token": "x"},
    }
    seen = {}
    appliers = {key: (lambda v, k=key: seen.setdefault(k, v)) for key in effective}
    channel = Channel(fetched(effective))
    state = make(channel, appliers=appliers)
    state.tick()
    assert seen == {"labels": ["site-b"]}
    assert state.state["applied"] == {"labels": ["site-b"]}
    keys = channel.reports[0]["keys"]
    for key in ("recorder.topics", "recorder.path", "code", "credentials"):
        assert keys[key] == {"status": "unsupported", "detail": "unknown key"}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("labels", ["../../etc"]),
        ("labels", ["/cmd_vel"]),
        ("labels", ["Site"]),
        ("labels", ["-lead"]),
        ("labels", ["a" * 65]),
        ("labels", [{}]),
        ("labels", [["nested"]]),
        ("recorder.level", "/camera/image_raw"),
        ("recorder.max_bytes", (2 << 30) + 1),
        ("upload.threshold", 2),
    ],
)
def test_out_of_bounds_values_fail_and_never_apply(make: Make, key: str, value: object) -> None:
    seen = []
    channel = Channel(fetched({key: value}))
    state = make(channel, appliers={key: seen.append})
    state.tick()
    assert seen == []
    assert channel.reports[0]["keys"][key]["status"] == "failed"


def test_reported_keys_are_capped_in_total_and_refused_names_counted(
    make: Make, tmp_path: Path
) -> None:
    effective = {f"x{i:03d}": 1 for i in range(40)}
    effective |= {"labels": ["site-b"], "recorder.level": "normal"}
    effective |= {"Upper": 1, "/topic": 1, "x" * 65: 1}
    channel = Channel(fetched(effective))
    make(channel).tick()
    keys = channel.reports[0]["keys"]
    assert len(keys) == desired.MAX_KEYS_REPORTED
    assert {"labels", "recorder.level"} <= set(keys)  # known keys come first
    assert not {"Upper", "/topic", "x" * 65} & set(keys)
    assert journal(tmp_path)["unreportable_keys"] == 3


def test_apply_failure_reports_failed_and_gap(make: Make) -> None:
    def broken(value: object) -> None:
        raise OSError("disk full")

    channel = Channel()
    make(channel, appliers={"labels": broken}).tick()
    report = channel.reports[0]
    assert report["keys"]["labels"]["status"] == "failed"
    assert report["gaps"] == [
        {"kind": "apply_failed", "key": "labels", "detail": "OSError: disk full"}
    ]


def test_gap_is_reported_once_and_sequence_is_persistent(make: Make, tmp_path: Path) -> None:
    channel = Channel()
    state = make(channel)
    state.tick()
    state.gap("recorder.level", "reverted_offline", "offline 14:00-15:10")
    state.tick()
    assert channel.reports[1]["gaps"][0]["kind"] == "reverted_offline"
    assert channel.reports[1]["sequence"] == 2
    state.tick()
    assert len(channel.reports) == 2
    assert make(channel).state["sequence"] == 2  # survives restart


def test_reports_are_ordered_and_identical_on_retry(make: Make) -> None:
    channel = Channel()
    channel.post_errors = [httpx.ConnectError("offline")]
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    assert channel.reports == []
    clock.now += desired.MAX_BACKOFF_SECONDS
    state.tick()
    assert channel.attempts[0] == channel.attempts[1] == channel.reports[0]


def test_403_keeps_persisted_state_and_retries(make: Make, tmp_path: Path) -> None:
    seen = []
    channel = Channel()
    clock = Clock()
    state = make(channel, appliers={"labels": seen.append}, clock=clock)
    state.tick()
    before = journal(tmp_path)
    channel.response = fetched({"labels": ["site-c"]})
    channel.get_error = refused(403)
    state.tick()
    assert seen == [["site-b"]]
    assert journal(tmp_path) == before
    channel.get_error = None
    clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()  # renewed credential: the next attempt succeeds
    assert seen == [["site-b"], ["site-c"]]


def test_503_backs_off_then_retries(make: Make) -> None:
    channel = Channel()
    channel.get_error = refused(503)
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    state.tick()
    assert channel.polls == 1
    clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()
    assert channel.polls == 2
    clock.now += desired.MIN_BACKOFF_SECONDS  # the second wait doubles
    state.tick()
    assert channel.polls == 2
    channel.get_error = None
    clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()
    assert channel.polls == 3 and channel.reports


def test_409_resumes_after_last_accepted_sequence_and_refetches(make: Make) -> None:
    channel = Channel()
    channel.post_errors = [refused(409, {"detail": "conflict", "last_accepted_sequence": 41})]
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    assert channel.reports == []
    polls = channel.polls
    clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()
    assert channel.polls == polls + 1
    assert channel.reports[0]["sequence"] == 42


def test_409_without_last_accepted_sequence_jumps_forward(make: Make) -> None:
    channel = Channel()
    channel.post_errors = [refused(409)]
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()
    assert channel.reports[0]["sequence"] == 2 + desired.SEQUENCE_JUMP_AFTER_CONFLICT


def test_poll_resumes_from_last_accepted_sequence(make: Make) -> None:
    channel = Channel(fetched({"labels": ["site-b"]}, last_accepted_sequence=7))
    make(channel).tick()
    assert channel.reports[0]["sequence"] == 8


@pytest.mark.parametrize("code", [400, 422])
def test_rejected_report_is_dropped_and_counted_locally(
    make: Make, tmp_path: Path, code: int
) -> None:
    channel = Channel()
    channel.post_errors = [refused(code)]
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    clock.now += desired.MAX_BACKOFF_SECONDS
    state.tick()
    assert channel.reports == [] and len(channel.attempts) == 1  # never resent
    assert journal(tmp_path)["dropped_reports"] == 1


@pytest.mark.parametrize("code", [400, 413, 422])
def test_rejection_never_makes_later_reports_rejected(make: Make, code: int) -> None:
    channel = Channel()
    channel.post_errors = [refused(code)] * (2 if code == 413 else 1)
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    for labels in (["site-c"], ["site-d"]):
        channel.response = fetched({"labels": labels})
        clock.now += desired.MAX_BACKOFF_SECONDS
        state.tick()
        state.gap("labels", "apply_failed", "later gap")
        clock.now += desired.MAX_BACKOFF_SECONDS
        state.tick()
    assert len(channel.reports) == 4
    assert all(cloud_accepts(report) for report in channel.reports)
    assert all(g["kind"] != "report_rejected" for r in channel.reports for g in r["gaps"])


def test_413_rebuilds_once_with_shorter_details_then_drops(make: Make, tmp_path: Path) -> None:
    channel = Channel()
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    channel.post_errors = [refused(413)]
    state.gap("recorder.level", "reverted_offline", "x" * 400)
    state.tick()
    assert len(channel.attempts[2]["gaps"][0]["detail"]) == desired.SHORT_DETAIL
    assert channel.reports[-1] == channel.attempts[2]

    channel.post_errors = [refused(413), refused(413)]
    state.gap("recorder.level", "reverted_offline", "y" * 400)
    clock.now += desired.MAX_BACKOFF_SECONDS
    state.tick()
    assert journal(tmp_path)["dropped_reports"] == 1
    assert len({a["sequence"] for a in channel.attempts}) == len(channel.attempts)


def test_refuses_digest_mismatch_and_foreign_identity(make: Make, tmp_path: Path) -> None:
    bad = fetched({"labels": ["site-b"]})
    bad["effective_digest"] = "0" * 64
    channel = Channel(bad)
    state = make(channel)
    state.tick()
    assert not (tmp_path / "desired.json").exists() and channel.attempts == []
    other = fetched({"labels": ["site-b"]})
    other["identity"]["installation_id"] = "i2"
    channel.response = other
    state.tick()
    assert not (tmp_path / "desired.json").exists() and channel.attempts == []


def test_new_credential_generation_resets_sequence_and_reverts(make: Make) -> None:
    seen = []
    channel = Channel()
    state = make(channel, appliers={"labels": seen.append})
    state.tick()
    state.gap("labels", "apply_failed", "x")
    state.tick()
    channel.response = fetched({}, generation=2)
    state.tick()
    assert seen == [["site-b"], None]
    assert channel.reports[-1]["sequence"] == 1


def test_obligations_are_ignored_for_now(make: Make) -> None:
    trial = {"target_id": "trl_" + "0" * 32}
    channel = Channel(fetched({"labels": ["site-b"]}, obligations=[trial]))
    make(channel).tick()
    assert channel.reports[0]["keys"] == {"labels": {"status": "applied"}}


def test_report_backoff_survives_successful_polls(make: Make) -> None:
    channel = Channel()
    channel.post_errors = [refused(503), refused(503), refused(503)]
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()  # poll ok, report 503: wait 10 s
    clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()  # poll ok, report 503 again: wait doubles to 20 s
    assert len(channel.attempts) == 2
    clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()  # polls still succeed, but the report keeps waiting
    assert len(channel.attempts) == 2
    assert channel.polls == 3


def test_unreadable_identity_keeps_document_and_applies_later(make: Make, tmp_path: Path) -> None:
    make(Channel()).tick()
    seen, identity = [], [None]
    offline = Channel()
    offline.get_error = httpx.ConnectError("offline")
    state = DesiredState(tmp_path, offline, lambda: identity[0], appliers={"labels": seen.append})
    state.boot()
    assert seen == [] and journal(tmp_path)["effective"] == {"labels": ["site-b"]}
    state.tick()
    assert seen == [] and "effective" in journal(tmp_path)
    identity[0] = dict(MINE)
    state.tick()  # identity readable again: applied without network
    assert seen == [["site-b"]]


NON_DICT_IDENTITY = json.dumps(
    {
        "sequence": 3,
        "applied": {},
        "keys": {},
        "gaps": [],
        "effective": {"labels": ["site-b"]},
        "effective_digest": contract.digest({"labels": ["site-b"]}),
        "identity": "i1",
    }
)


@pytest.mark.parametrize(
    "content", ["{trunc", "[]", "{}", '{"sequence": -1}', "\xff", NON_DICT_IDENTITY]
)
def test_corrupt_journal_is_set_aside_and_client_starts_fresh(
    make: Make, tmp_path: Path, content: str
) -> None:
    (tmp_path / "desired.json").write_text(content, errors="surrogateescape")
    channel = Channel()
    state = make(channel)
    state.boot()
    state.tick()
    assert (tmp_path / "desired.json.corrupt").exists()
    assert channel.reports[0]["sequence"] == 1
    assert journal(tmp_path)["quarantined_journals"] == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("identity", None),
        ("identity", []),
        ("pending_report", "bad"),
        ("pending_report", []),
        ("pending_report", None),
        ("report_gap_ids", "bad"),
        ("report_gap_ids", None),
        ("report_gap_ids", [{}]),
        ("report_gap_ids", [True]),
        ("report_gap_ids", [0]),
        ("next_gap", "1"),
        ("next_gap", None),
        ("next_gap", True),
        ("next_gap", -1),
    ],
)
def test_wrong_shape_report_journal_recovers_and_reports_new_gap(
    make: Make, tmp_path: Path, field: str, value: object
) -> None:
    original = DesiredState._empty()
    original[field] = value
    content = json.dumps(original)
    (tmp_path / "desired.json").write_text(content)
    channel = Channel()
    state = make(channel)
    state.tick()
    state.gap("labels", "apply_failed", "after recovery")
    state.tick()
    assert (tmp_path / "desired.json.corrupt").read_text() == content
    assert journal(tmp_path)["quarantined_journals"] == 1
    assert channel.reports[-1]["gaps"][0]["detail"] == "after recovery"
    assert channel.reports[-1]["sequence"] > channel.reports[0]["sequence"]


def test_gaps_arriving_while_a_full_report_is_pending_are_not_lost(
    make: Make, tmp_path: Path
) -> None:
    channel = Channel()
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    for i in range(desired.MAX_GAPS):
        state.gap("labels", "apply_failed", f"old {i}")
    channel.post_errors = [httpx.ConnectError("offline")]
    state.tick()  # a 32-gap report is now pending
    state.gap("labels", "apply_failed", "new")
    clock.now += desired.MAX_BACKOFF_SECONDS
    state.tick()  # the pending report is delivered
    clock.now += desired.MAX_BACKOFF_SECONDS
    state.tick()  # the new gap follows in its own report
    assert [g["detail"] for g in channel.reports[-1]["gaps"]] == ["new"]
    assert len(channel.reports[-2]["gaps"]) == desired.MAX_GAPS
    assert all("id" not in g for r in channel.reports for g in r["gaps"])
    assert journal(tmp_path)["dropped_gaps"] == 0


def test_repeated_409_backs_off(make: Make) -> None:
    channel = Channel()
    channel.post_errors = [refused(409), refused(409)]
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    state.tick()
    assert len(channel.attempts) == 1  # waits instead of resending at once
    clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()
    assert len(channel.attempts) == 2


def test_desired_failures_never_reach_the_capture_loop(tmp_path: Path) -> None:
    from bagel_mcp.sink.publish.delivery.main import desired_tick

    class Broken(Channel):
        def installation(self) -> dict:
            return dict(MINE)

    not_a_directory = tmp_path / "file"
    not_a_directory.write_text("x")

    class Runtime:
        def set_level(self, value: object) -> None: ...
        def set_max_bytes(self, value: object) -> None: ...
        def take_truncations(self) -> list:
            return []

    state = desired_tick(None, not_a_directory, Broken(), Runtime())  # saving fails inside
    assert state is not None
    (tmp_path / "desired.json").write_text("{trunc")
    assert desired_tick(None, tmp_path, Broken(), Runtime()) is not None


def test_failed_journal_write_leaves_the_document_for_the_next_poll(
    make: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []
    channel = Channel()
    state = make(channel, appliers={"labels": seen.append})
    state.tick()
    channel.response = fetched({"labels": ["site-c"]})
    real_save, failures = DesiredState.save, [OSError("disk full")]

    def flaky_save(self: DesiredState) -> None:
        if failures:
            raise failures.pop()
        real_save(self)

    monkeypatch.setattr(DesiredState, "save", flaky_save)
    with pytest.raises(OSError):
        state.tick()  # the new document could not be made durable
    assert seen == [["site-b"]]
    assert state.state["effective_digest"] == contract.digest({"labels": ["site-b"]})
    state.tick()  # storage recovered: the same document is applied and reported
    assert seen == [["site-b"], ["site-c"]]
    assert journal(tmp_path)["effective"] == {"labels": ["site-c"]}
    assert channel.reports[-1]["effective_digest"] == contract.digest({"labels": ["site-c"]})
    assert channel.reports[-1]["keys"] == {"labels": {"status": "applied"}}


@pytest.mark.parametrize("failure", ["503", "network"])
def test_due_reports_are_sent_while_polling_fails(make: Make, failure: str) -> None:
    channel = Channel()
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    sent = len(channel.reports)
    channel.get_error = refused(503) if failure == "503" else httpx.ConnectError("down")
    state.gap("labels", "apply_failed", "during outage")
    state.tick()  # the poll fails, the gap is still reported
    assert len(channel.reports) == sent + 1
    assert channel.reports[-1]["gaps"][0]["detail"] == "during outage"
    state.gap("labels", "apply_failed", "while waiting")
    state.tick()  # inside the poll backoff, the report lane is still served
    assert channel.reports[-1]["gaps"][0]["detail"] == "while waiting"


def test_no_report_after_403_or_for_another_enrollment(make: Make, tmp_path: Path) -> None:
    channel = Channel()
    state = make(channel)
    state.tick()
    sent = len(channel.attempts)
    channel.get_error = refused(403)
    state.gap("labels", "apply_failed", "refused")
    state.tick()
    assert len(channel.attempts) == sent  # a refused credential sends nothing
    other = DesiredState(
        tmp_path, channel, lambda: {"tenant_id": "t1", "installation_id": "i2"}, clock=Clock()
    )
    channel.get_error = httpx.ConnectError("down")
    other.tick()
    assert len(channel.attempts) == sent


def test_a_report_is_never_sent_before_it_is_on_disk(
    make: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = Channel()
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    first = channel.reports[-1]["sequence"]
    state.gap("labels", "apply_failed", "while the disk is full")
    on_disk = journal(tmp_path)
    real_save, failures = DesiredState.save, [OSError("disk full"), OSError("disk full")]
    durable_at_post = []

    def flaky_save(self: DesiredState) -> None:
        if failures and self.state.get("pending_report"):
            raise failures.pop()
        real_save(self)

    def recording_request(*args: object, **kwargs: object) -> dict:
        if args[0] == "POST":
            durable_at_post.append(journal(tmp_path).get("pending_report"))
        return Channel.request(channel, *args, **kwargs)

    monkeypatch.setattr(DesiredState, "save", flaky_save)
    monkeypatch.setattr(channel, "request", recording_request)
    attempts = len(channel.attempts)

    # 1. Installing the report fails: rolled back in memory, error re-raised.
    with pytest.raises(OSError):
        state.flush()
    assert len(channel.attempts) == attempts  # nothing POSTed in that tick
    assert state.state["sequence"] == first
    assert "pending_report" not in state.state and "report_gap_ids" not in state.state
    assert state.state["report_due"] is True
    assert journal(tmp_path) == on_disk  # the sequence on disk is unchanged

    # 2. A later tick whose poll fails reaches the report lane; the save fails again.
    channel.get_error = httpx.ConnectError("down")
    with pytest.raises(OSError):
        state.tick()
    assert len(channel.attempts) == attempts  # the unsaved body is never POSTed
    assert journal(tmp_path)["sequence"] == first

    # 3. Storage recovers, still inside the poll outage: a durable report goes out.
    clock.now += desired.MAX_BACKOFF_SECONDS
    state.tick()
    [sent] = [r for r in channel.reports if r["sequence"] > first]
    assert sent["sequence"] == first + 1
    assert sent["gaps"][0]["detail"] == "while the disk is full"
    assert durable_at_post == [sent]  # on disk, exactly, before the POST
    sequences = [r["sequence"] for r in channel.attempts]
    assert len(sequences) == len(set(sequences))  # no sequence sent with two bodies


@pytest.mark.parametrize("refused_on", ["poll", "report"])
def test_no_report_while_the_credential_is_refused(make: Make, refused_on: str) -> None:
    channel = Channel()
    clock = Clock()
    state = make(channel, clock=clock)
    state.tick()
    state.gap("labels", "apply_failed", "while refused")
    if refused_on == "poll":
        channel.get_error = refused(403)
    else:
        channel.post_errors = [refused(403)]
    state.tick()  # the 403 tick
    attempts = len(channel.attempts)
    channel.get_error = refused(403)
    for _ in range(4):  # later ticks, inside and after the poll backoff
        clock.now += desired.MIN_BACKOFF_SECONDS
        state.tick()
    assert len(channel.attempts) == attempts  # no refused POST per backoff cycle
    channel.get_error = None
    clock.now += desired.MAX_BACKOFF_SECONDS
    state.tick()  # an accepted poll clears the flag; the gap goes out
    assert channel.reports[-1]["gaps"][0]["detail"] == "while refused"


# Temporary overlays and offline expiry (overlay_expiry.v1) ------------------


def overlay(level: str = "detailed", seconds: float = 3600.0, overlay_id: str = "ovl_1") -> dict:
    return {
        "overlay_id": overlay_id,
        "document": {"recorder.level": level},
        "digest": contract.digest({"recorder.level": level}),
        "source_kind": "triage_issue",
        "source_id": "issue-1",
        "expires_at": "2026-12-08T14:00:00.000000+00:00",
        "expires_in_seconds": seconds,
    }


def layered(base: dict, overlays: list[dict]) -> dict:
    effective = desired.compose(base, overlays)
    return fetched(effective, base=base, base_digest=contract.digest(base), overlays=overlays)


BASE = {"recorder.level": "normal", "labels": ["site-b"]}


def levels() -> tuple[list, dict]:
    seen: list = []
    return seen, {"recorder.level": seen.append, "labels": lambda value: None}


def test_overlay_applies_until_a_fractional_deadline_from_t0(make: Make) -> None:
    clock = Clock()
    clock.now = 100.0
    channel = Channel(layered(BASE, [overlay(seconds=0.5)]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    state.tick()
    assert channel.params == [{"capabilities": "overlay_expiry.v1"}]
    assert seen == ["detailed"]
    assert channel.reports[-1]["effective_digest"] == contract.digest(
        {**BASE, "recorder.level": "detailed"}
    )
    channel.get_error = httpx.ConnectError("offline")  # no fetch needed to expire
    clock.now = 100.49
    state.tick()
    assert seen == ["detailed"]
    clock.now = 100.5  # T0 + 0.5, not receipt time or expires_at
    state.tick()
    assert seen == ["detailed", "normal"]
    assert state.state["effective"] == BASE
    assert state.state["effective_digest"] == contract.digest(BASE)


def test_deadline_is_taken_before_the_request_is_sent(make: Make) -> None:
    clock = Clock()

    class Slow(Channel):
        def request(self, method: str, route: str, *args: object, **kwargs: object) -> dict:
            if method == "GET":
                clock.now += 5  # transit time after T0
            return super().request(method, route, *args, **kwargs)

    channel = Slow(layered(BASE, [overlay(seconds=10)]))
    state = make(channel, appliers=levels()[1], clock=clock)
    state.tick()
    assert state.deadlines == {"ovl_1": 10.0}


def test_zero_seconds_overlay_is_never_applied(make: Make) -> None:
    channel = Channel(layered(BASE, [overlay(seconds=0)]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers)
    state.tick()
    assert seen == ["normal"]
    [report] = channel.reports
    assert report["effective_digest"] == contract.digest(BASE)
    assert [(g["key"], g["kind"]) for g in report["gaps"]] == [
        ("recorder.level", "expired_before_delivery")
    ]
    state.tick()  # the same late overlay again: no second gap
    assert all(not r["gaps"] for r in channel.reports[1:])


def test_overlay_expires_during_a_failed_poll_and_reports_reverted_offline(
    make: Make,
) -> None:
    clock = Clock()
    channel = Channel(layered(BASE, [overlay(seconds=60)]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    state.tick()
    channel.get_error = httpx.ConnectError("offline")
    clock.now = 30.0
    state.tick()  # failed poll: the deadline is kept
    assert state.deadlines == {"ovl_1": 60.0}
    assert seen == ["detailed"]
    clock.now = 61.0
    channel.post_errors = [httpx.ConnectError("offline")]
    state.tick()  # expires while offline, before any fresh fetch
    assert seen == ["detailed", "normal"]
    assert state.deadlines == {}
    channel.get_error = None
    channel.response = layered(BASE, [])
    clock.now = 400.0
    state.tick()  # back online: base is what the cloud expects
    report = channel.reports[-1]
    assert report["effective_digest"] == contract.digest(BASE)
    assert [(g["key"], g["kind"]) for g in report["gaps"]] == [
        ("recorder.level", "reverted_offline")
    ]
    assert seen == ["detailed", "normal"]  # the fetch changed nothing


def test_overlay_expires_when_a_blocking_poll_fails_past_its_deadline(make: Make) -> None:
    clock = Clock()
    channel = Channel(layered(BASE, [overlay(seconds=1)]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    state.tick()

    class Blocking(Channel):
        def request(self, method: str, route: str, *args: object, **kwargs: object) -> dict:
            if method == "GET":
                clock.now += 10  # the request blocks past the deadline, then fails
                raise httpx.ConnectError("timed out")
            return super().request(method, route, *args, **kwargs)

    state.channel = Blocking()
    clock.now = 0.5
    state.tick()
    assert seen == ["detailed", "normal"]
    assert state.state["effective"] == BASE


def test_main_loop_expires_overlays_between_ticks(make: Make) -> None:
    from bagel_mcp.sink.publish.delivery.main import desired_expire

    clock = Clock()
    channel = Channel(layered(BASE, [overlay(seconds=60)]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    state.tick()
    clock.now = 60.0
    desired_expire(state)  # no tick, no poll
    assert seen == ["detailed", "normal"]
    assert channel.polls == 1
    desired_expire(None)

    class Broken:
        def expire(self) -> None:
            raise OSError("disk full")

    desired_expire(Broken())  # never reaches the capture loop


def test_online_expiry_reports_no_gap(make: Make) -> None:
    clock = Clock()
    channel = Channel(layered(BASE, [overlay(seconds=60)]))
    state = make(channel, appliers=levels()[1], clock=clock)
    state.tick()
    channel.response = layered(BASE, [])
    clock.now = 61.0
    state.tick()
    assert channel.reports[-1]["effective_digest"] == contract.digest(BASE)
    assert channel.reports[-1]["gaps"] == []


def test_expiry_is_retried_when_the_journal_cannot_be_saved(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    channel = Channel(layered(BASE, [overlay(seconds=60)]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    state.tick()
    clock.now = 61.0
    save = state.save
    monkeypatch.setattr(state, "save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        state.expire()
    assert seen == ["detailed"]
    assert state.deadlines == {"ovl_1": 60.0}  # kept, so the next tick retries
    monkeypatch.setattr(state, "save", save)
    state.expire()
    assert seen == ["detailed", "normal"]
    assert state.deadlines == {}


def test_deadline_survives_a_save_failure_after_the_document_is_durable(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    channel = Channel(layered(BASE, [overlay(seconds=1)]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    save, calls = state.save, []

    def second_save_fails() -> None:
        calls.append(1)
        if len(calls) == 2:  # the document is durable; the save after applying fails
            raise OSError("disk full")
        save()

    monkeypatch.setattr(state, "save", second_save_fails)
    with pytest.raises(OSError):
        state.tick()
    assert seen == ["detailed"]
    assert state.deadlines == {"ovl_1": 1.0}
    monkeypatch.setattr(state, "save", save)
    clock.now = 1.0
    state.expire()
    assert seen == ["detailed", "normal"]


def test_later_overlay_wins_and_each_expires_on_its_own(make: Make) -> None:
    clock = Clock()
    first = overlay("detailed", 60, "ovl_1")
    second = overlay("normal", 30, "ovl_2")
    channel = Channel(layered(BASE, [first, second]))
    state = make(channel, appliers=levels()[1], clock=clock)
    state.tick()
    assert state.state["effective"]["recorder.level"] == "normal"
    channel.get_error = httpx.ConnectError("offline")
    clock.now = 31.0
    state.tick()
    assert state.state["effective"]["recorder.level"] == "detailed"
    clock.now = 61.0
    state.tick()
    assert state.state["effective"] == BASE


def test_restart_applies_base_only_until_a_fresh_fetch(make: Make) -> None:
    clock = Clock()
    channel = Channel(layered(BASE, [overlay(seconds=3600)]))
    state = make(channel, appliers=levels()[1], clock=clock)
    state.tick()
    assert state.state["effective"]["recorder.level"] == "detailed"
    seen, appliers = levels()
    channel.get_error = httpx.ConnectError("offline")
    restarted = make(channel, appliers=appliers, clock=clock)
    restarted.tick()  # boots without network
    assert seen == ["normal"]
    assert restarted.state["effective"] == BASE
    assert restarted.state["overlays"] == []
    assert restarted.deadlines == {}
    channel.get_error = None
    clock.now = 20.0
    restarted.tick()  # the fresh fetch brings the overlay back with a new T0
    assert seen == ["normal", "detailed"]
    assert restarted.deadlines == {"ovl_1": 3620.0}


def test_inconsistent_overlays_are_refused(make: Make) -> None:
    bad = layered(BASE, [overlay(seconds=60)])
    bad["overlays"][0]["expires_in_seconds"] = -1
    channel = Channel(bad)
    state = make(channel, appliers=levels()[1])
    state.tick()
    assert "effective" not in state.state
    lying = layered(BASE, [overlay(seconds=60)])
    lying["effective"] = BASE  # effective is not base plus the overlays
    lying["effective_digest"] = contract.digest(BASE)
    channel.response = lying
    state.tick()
    assert "effective" not in state.state


def test_without_a_suspend_aware_clock_overlays_are_not_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(desired, "suspend_aware_clock", lambda: None)
    channel = Channel(fetched(BASE, base=BASE, base_digest=contract.digest(BASE), overlays=[]))
    state = DesiredState(tmp_path, channel, lambda: dict(MINE), clock=Clock())
    state.tick()
    assert channel.params == [None]
    assert state.state["effective"] == BASE


@pytest.mark.skipif(not hasattr(time, "CLOCK_BOOTTIME"), reason="Linux CLOCK_BOOTTIME only")
def test_expiry_clock_is_monotonic_and_counts_suspend(tmp_path: Path) -> None:
    clock = desired.suspend_aware_clock()
    assert clock.func is time.clock_gettime
    assert clock.args == (time.CLOCK_BOOTTIME,)  # not CLOCK_MONOTONIC: counts suspend
    assert time.CLOCK_BOOTTIME != time.CLOCK_MONOTONIC
    readings = [clock() for _ in range(1000)]
    assert readings == sorted(readings)
    state = DesiredState(tmp_path, Channel(), lambda: dict(MINE))
    assert state.expiry_clock.args == (time.CLOCK_BOOTTIME,)


def test_expiry_clock_is_unavailable_without_boottime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(time, "CLOCK_BOOTTIME", raising=False)
    assert desired.suspend_aware_clock() is None


def test_overlay_expired_locally_is_not_reapplied_from_a_lagging_cloud(
    make: Make, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock()
    channel = Channel(layered(BASE, [overlay(seconds=60)]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    state.tick()
    clock.now = 60.0
    # The cloud is behind by the round trip and still serves the overlay.
    channel.response = layered(BASE, [overlay(seconds=0.3)])
    with caplog.at_level("INFO", logger="fleet-desired"):
        state.tick()  # expires locally, then polls
        state.tick()  # polls again while the cloud still serves it
    assert seen == ["detailed", "normal"]  # no brief re-apply
    assert state.state["effective"] == BASE
    assert state.deadlines == {}
    assert len(channel.reports) == 2  # the overlay, then its expiry; nothing more
    assert all(not r["gaps"] for r in channel.reports)
    assert "ovl_1 already expired locally" in caplog.text
    assert state._late == {"ovl_1"}
    channel.response = layered(BASE, [])  # the cloud has caught up
    state.tick()
    assert state._late == set()  # trimmed to the ids still served


def test_repairing_clears_locally_expired_overlays(make: Make) -> None:
    clock = Clock()
    channel = Channel(layered(BASE, [overlay(seconds=0)]))
    state = make(channel, appliers=levels()[1], clock=clock)
    state.tick()
    assert state._late == {"ovl_1"}
    channel.response = {
        **layered(BASE, [overlay(seconds=60)]),
        "identity": {**MINE, "asset_id": "a1", "credential_generation": 2},
    }
    state.tick()  # re-paired: the old enrollment's expiries do not carry over
    assert state._late == set()
    assert state.deadlines == {"ovl_1": 60.0}


@pytest.mark.parametrize(
    "refused_answer",
    [
        {"schema": "something else"},
        {
            **layered(BASE, []),
            "identity": {"tenant_id": "t2", "installation_id": "i9", "credential_generation": 1},
        },
    ],
    ids=["malformed", "other-enrollment"],
)
def test_expiry_after_a_refused_answer_is_not_offline(make: Make, refused_answer: dict) -> None:
    # A poll the cloud answered is the liveness signal, even if this agent
    # refuses the body, so a later expiry is not reverted_offline.
    clock = Clock()
    channel = Channel(layered(BASE, [overlay(seconds=600)]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    state.tick()
    channel.get_error = httpx.ConnectError("offline")
    clock.now = 10.0
    state.tick()
    assert state.offline
    channel.get_error = None
    channel.response = refused_answer
    clock.now = 400.0  # past the poll backoff
    state.tick()
    assert not state.offline
    assert state.state["effective"]["recorder.level"] == "detailed"  # nothing applied
    clock.now = 600.0
    state.expire()
    assert seen == ["detailed", "normal"]
    gaps = [g for r in channel.reports for g in r["gaps"]] + state.state["gaps"]
    assert not [g for g in gaps if g["kind"] == "reverted_offline"]


def test_failing_save_in_expiry_keeps_poll_backoff_and_every_gap(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    channel = Channel(
        layered(BASE, [overlay(seconds=60, overlay_id="a"), overlay(seconds=60, overlay_id="b")])
    )
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    state.tick()

    class Blocking(Channel):
        def request(self, method: str, route: str, *args: object, **kwargs: object) -> dict:
            if method == "GET":
                clock.now = 61.0  # the deadline passes while the request blocks
                raise httpx.ConnectError("timed out")
            return super().request(method, route, *args, **kwargs)

    state.channel = Blocking()
    clock.now = 59.0
    save = state.save
    monkeypatch.setattr(state, "save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        state.tick()  # the poll fails, then expiry cannot save
    assert state.retry_at["poll"] > clock.now  # the poll lane still backed off
    assert sorted(g["detail"].split()[1] for g in state.state["gaps"]) == ["a", "b"]
    monkeypatch.setattr(state, "save", save)
    state.expire()  # retried once storage recovers: no duplicate gaps
    assert seen == ["detailed", "normal"]
    assert [g["kind"] for g in journal_gaps(state)] == ["reverted_offline"] * 2


def journal_gaps(state: DesiredState) -> list[dict]:
    return json.loads(state.path.read_text())["gaps"]


def reported_gaps(channel: Channel, state: DesiredState) -> list[tuple[str, str, str]]:
    gaps = [g for r in channel.reports for g in r["gaps"]] + state.state["gaps"]
    return [(g["key"], g["kind"], g["detail"].split()[1]) for g in gaps]


def test_overlay_equal_to_base_expiring_offline_is_still_reported(make: Make) -> None:
    clock = Clock()
    channel = Channel(layered(BASE, [overlay("normal", seconds=60)]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    state.tick()
    reports = len(channel.reports)
    channel.get_error = httpx.ConnectError("offline")
    clock.now = 30.0
    state.tick()
    assert state.offline
    clock.now = 61.0
    state.tick()
    assert state.deadlines == {}
    assert seen == ["normal"]  # nothing changed, so nothing is applied again
    assert reported_gaps(channel, state) == [("recorder.level", "reverted_offline", "ovl_1")]
    assert len(channel.reports) == reports + 1  # only the gap's report


def test_masked_overlay_expiring_offline_is_still_reported(make: Make) -> None:
    clock = Clock()
    masked = overlay("normal", seconds=30, overlay_id="masked")
    later = overlay("detailed", seconds=600, overlay_id="later")
    channel = Channel(layered(BASE, [masked, later]))
    seen, appliers = levels()
    state = make(channel, appliers=appliers, clock=clock)
    state.tick()
    assert seen == ["detailed"]
    channel.get_error = httpx.ConnectError("offline")
    clock.now = 10.0
    state.tick()
    clock.now = 31.0
    state.tick()  # the masked overlay expires; the later one still wins
    assert seen == ["detailed"]
    assert state.state["effective"]["recorder.level"] == "detailed"
    assert reported_gaps(channel, state) == [("recorder.level", "reverted_offline", "masked")]
    assert list(state.deadlines) == ["later"]
