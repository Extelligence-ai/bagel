"""Run-key grammar: generator-based contract tests against the issued id formats."""

from __future__ import annotations

import uuid
from unittest import mock

import pytest

from bagel_mcp.provenance import keys

FIXED = uuid.UUID("0123456789abcdef0123456789abcdef")


def issued_target_id() -> str:
    """The fleet control plane's generator: "tgt_" + uuid4().hex."""
    return "tgt_" + uuid.uuid4().hex


def issued_event_id() -> str:
    """The capture worker's generator: uuid4().hex, per capture."""
    return uuid.uuid4().hex


def test_generator_output_with_a_fixed_uuid_is_accepted() -> None:
    with mock.patch("uuid.uuid4", return_value=FIXED):
        target, event = issued_target_id(), issued_event_id()
    key = keys.fleet(target, event)
    assert str(key) == "fleet:tgt_0123456789abcdef0123456789abcdef/0123456789abcdef0123456789abcdef"
    assert keys.parse(str(key)) == key


def test_live_generators_always_produce_valid_keys() -> None:
    for _ in range(1000):
        key = keys.fleet(issued_target_id(), issued_event_id())
        assert keys.parse(str(key)) == key


HEX = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    ("target", "event"),
    [
        ("tgt_" + HEX.upper(), HEX),  # uppercase hex
        ("tgt_" + HEX[:-1], HEX),  # 31 characters
        ("tgt_" + HEX + "0", HEX),  # 33 characters
        (HEX, HEX),  # missing prefix
        ("apt_" + HEX, HEX),  # application targets never get keys
        ("TGT_" + HEX, HEX),  # prefix case
        (" tgt_" + HEX, HEX),  # surrounding whitespace
        ("tgt_" + HEX + "\n", HEX),
        ("tgt_" + HEX, HEX.upper()),
        ("tgt_" + HEX, HEX[:-1]),
        ("tgt_" + HEX, "\u0660" * 32),  # non-ASCII (Arabic-Indic) digits
        ("tgt_" + HEX, "../" + HEX[3:]),
        ("tgt_" + HEX, HEX[:16] + "/" + HEX[17:]),
        ("target1", "stop1"),  # test doubles from test_agent.py are not issued formats
        (None, HEX),
    ],
)
def test_out_of_grammar_components_are_rejected_never_sanitized(
    target: object, event: object
) -> None:
    with pytest.raises(keys.InvalidKeyError) as error:
        keys.fleet(target, event)
    assert error.value.code == "invalid_key"


@pytest.mark.parametrize(
    "key",
    [
        "fleet:tgt_" + HEX,  # no event
        "fleet:tgt_" + HEX + "/" + HEX + "/x",
        "local:" + HEX.upper(),
        "local:../" + HEX[3:],
        ".local:" + HEX,
        "nope:" + HEX,
        "local" + HEX,
        "local:" + HEX + "0",
    ],
)
def test_bad_full_keys_are_rejected(key: str) -> None:
    with pytest.raises(keys.InvalidKeyError):
        keys.parse(key)


def test_prefix_queries_match_exact_components() -> None:
    target = "tgt_" + HEX
    key = keys.fleet(target, HEX)
    assert keys.matches(key, "fleet:" + target)
    assert keys.matches(key, str(key))
    other = keys.fleet("tgt_" + HEX[:-1] + "1", HEX)
    assert not keys.matches(other, "fleet:" + target)
    with pytest.raises(keys.InvalidKeyError):
        keys.matches(key, "fleet:tgt_0123")  # a lexical prefix is not a target


def test_storage_names_are_hashes_of_the_full_key() -> None:
    a, b = keys.parse("local:" + HEX), keys.parse("batch:" + HEX)
    assert keys.storage_name(a) != keys.storage_name(b)
    assert len(keys.storage_name(a)) == 64 + len(".json")
    assert keys.manifest_name(a, 1) != keys.manifest_name(a, 2)
    with pytest.raises(ValueError):
        keys.manifest_name(a, 0)
