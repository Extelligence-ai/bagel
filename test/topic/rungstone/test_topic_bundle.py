import pathlib
import re

import pytest

from bagel_mcp.source.rungstone import bundle as source
from bagel_mcp.topic import base
from bagel_mcp.topic.rungstone import bundle as topic
from test._fixtures import rungstone_bundle


@pytest.fixture()
def bundle(tmp_path: pathlib.Path) -> source.RungstoneBundle:
    path = rungstone_bundle.write_bundle(tmp_path / "bundle")
    return source.SourceFactory(path=str(path)).build()


def test_should_list_every_table_as_a_topic(bundle: source.RungstoneBundle) -> None:
    assert topic.TopicRegistry().available_topics(bundle) == sorted(
        rungstone_bundle.MANIFEST["tables"]
    )


def test_should_count_rows_as_messages(bundle: source.RungstoneBundle) -> None:
    assert topic.TopicRegistry().message_count("historian", bundle) == 4


def test_should_name_the_native_type(bundle: source.RungstoneBundle) -> None:
    assert topic.TopicRegistry().native_type_name("trips", bundle) == "rungstone.bundle/trips"


def test_should_attach_column_docs_to_the_struct(bundle: source.RungstoneBundle) -> None:
    field = topic.TopicRegistry().struct("logic_citations", bundle).field("role")

    assert b"write" in field.metadata[base.DESCRIPTION_KEY.encode()]


def test_descriptions_carry_the_bundles_time_note_and_notes(
    bundle: source.RungstoneBundle,
) -> None:
    registry = topic.TopicRegistry()

    for name in bundle.tables:
        text = registry.describe(name, bundle)
        assert text.startswith(topic.TABLE_DOCS[name])
        assert bundle.manifest["time_note"] in text
        assert bundle.manifest["notes"][0] in text


def test_descriptions_make_no_verification_claims() -> None:
    texts = list(topic.TABLE_DOCS.values())
    texts += [doc for docs in topic.COLUMN_DOCS.values() for doc in docs.values()]

    for text in texts:
        assert not re.search(r"\b(verified|certified|validated|guaranteed)\b", text, re.I), text


def test_should_raise_for_unknown_topic(bundle: source.RungstoneBundle) -> None:
    with pytest.raises(base.TopicNotFoundError):
        topic.TopicRegistry().struct("nope", bundle)
