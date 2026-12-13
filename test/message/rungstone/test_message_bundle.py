import pathlib

import pytest

from bagel_mcp.message.rungstone import bundle as message
from bagel_mcp.source.rungstone import bundle as source
from test._fixtures import rungstone_bundle

CREATED_AT = 1796115600.0  # 2026-12-01T09:00:00Z
TRIP_AT = 1796047220.0  # 2026-11-30T14:00:20, zone-less in the bundle, placed as UTC


@pytest.fixture()
def bundle(tmp_path: pathlib.Path) -> source.RungstoneBundle:
    path = rungstone_bundle.write_bundle(tmp_path / "bundle")
    return source.SourceFactory(path=str(path)).build()


def _rows(
    bundle: source.RungstoneBundle,
    topics: list[str],
    start: float | None = None,
    end: float | None = None,
) -> list:
    return list(message.MessageDataset()._messages(bundle, topics, start, end))


def test_temporal_tables_use_their_own_ts(bundle: source.RungstoneBundle) -> None:
    rows = _rows(bundle, ["trips"])

    assert [(r[0], r[1]) for r in rows] == [("trips", TRIP_AT)]


def test_static_tables_carry_the_bundle_creation_time(bundle: source.RungstoneBundle) -> None:
    rows = _rows(bundle, ["tags", "logic_citations"])

    assert len(rows) == 6
    assert {r[1] for r in rows} == {CREATED_AT}


def test_topics_merge_in_time_order(bundle: source.RungstoneBundle) -> None:
    rows = _rows(bundle, ["historian", "alarms", "trips", "tags"])

    seconds = [r[1] for r in rows]
    assert seconds == sorted(seconds)
    assert rows[-1][0] == "tags"


def test_time_windows_select_rows(bundle: source.RungstoneBundle) -> None:
    rows = _rows(bundle, ["historian"], TRIP_AT, TRIP_AT)

    assert sorted((r[2]["tag"], r[2]["value"]) for r in rows) == [
        ("Mode", None),
        ("Pump_Run", 0.0),
        ("TankTemp", 91.2),
    ]


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("2026-11-30T14:00:20.5", TRIP_AT + 0.5),
        ("2026-11-30T14:00:20.1234567Z", TRIP_AT + 0.123456),
        ("2026-11-30T14:00:20,TRAILING", None),
        ("2026-11-30T15:00:20.25+01:00", TRIP_AT + 0.25),
    ],
)
def test_any_fraction_precision_parses(text: str, seconds: float | None) -> None:
    # Rungstone keeps the source's precision; 3.10's fromisoformat takes only 3 or 6 digits.
    assert message._epoch(text) == (None if seconds is None else pytest.approx(seconds))
