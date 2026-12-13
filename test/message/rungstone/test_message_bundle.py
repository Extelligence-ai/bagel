import pathlib

import pytest

from bagel_mcp.message.rungstone import bundle as message
from bagel_mcp.source.rungstone import bundle as source
from test._fixtures import rungstone_bundle

CREATED_AT = 1796115600.0  # 2026-12-01T09:00:00Z
TRIP_AT = 1796047220.0  # 2026-11-30T14:00:20Z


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

    assert len(rows) == 8
    assert {r[1] for r in rows} == {CREATED_AT}


def test_topics_merge_in_time_order(bundle: source.RungstoneBundle) -> None:
    rows = _rows(bundle, ["historian", "alarms", "trips", "tags"])

    seconds = [r[1] for r in rows]
    assert seconds == sorted(seconds)
    assert rows[-1][0] == "tags"


def test_time_windows_select_rows(bundle: source.RungstoneBundle) -> None:
    rows = _rows(bundle, ["historian"], TRIP_AT, TRIP_AT)

    assert {r[2]["tag"] for r in rows} == {
        "Program:Filler.TankTemp",
        "Program:Safety.HighTempTrip",
    }
    assert {r[2]["value"] for r in rows} == {91.2, 1.0}
