"""Discovery serialization budget: escaped-byte boundaries, CSR refusal, whole-body bound.

Supplemental runtime cases for the agreed budget. The pinned v1 and O11
fixtures and schemas are not modified.
"""

import json
from pathlib import Path

import pytest

from bagel_mcp.sink.publish import pairing
from bagel_mcp.sink.publish import pairing_device as pd
from bagel_mcp.sink.publish import pairing_device_http as client

ASTRAL = "\U0001f916"  # escapes to 🤖: 12 bytes
BMP = "é"  # escapes to é: 6 bytes


def discovery(**overrides: object) -> dict:
    base = {
        "controller_id": "ctl_" + "a" * 32,
        "hostname": "host",
        "platform": "Linux",
        "architecture": "x86_64",
        "bagel_version": "2.5",
        "build_id": "",
        "vcs_ref": "",
        "container": False,
        "hardware_manufacturer": None,
        "hardware_serial": None,
    }
    return base | overrides


def test_escaped_size_excludes_the_quotes() -> None:
    assert pd.escaped_size("abc") == 3
    assert pd.escaped_size(BMP) == 6
    assert pd.escaped_size(ASTRAL) == 12
    assert pd.escaped_size('"\\') == 4
    assert pd.escaped_size("\n") == 2


@pytest.mark.parametrize(("key", "budget"), sorted(pd.DISCOVERY_ESCAPED_BUDGETS.items()))
@pytest.mark.parametrize(("char", "width"), [("x", 1), (BMP, 6), (ASTRAL, 12)])
def test_each_field_keeps_the_longest_prefix_within_its_budget(
    key: str, budget: int, char: str, width: int
) -> None:
    fits = char * (budget // width)
    assert pd.fit_discovery(discovery(**{key: fits}))[key] == fits
    over = fits + char
    fitted = pd.fit_discovery(discovery(**{key: over}))[key]
    assert fitted == fits
    assert pd.escaped_size(fitted) <= budget
    assert pd.escaped_size(fitted + char) > budget


def test_prefix_is_by_code_point_not_by_byte() -> None:
    value = "x" * 199 + BMP  # 199 + 6 = 205 escaped bytes
    assert pd.fit_discovery(discovery(hostname=value))["hostname"] == "x" * 199
    value = "x" * 188 + ASTRAL + "y"  # 188 + 12 = 200: the astral char fits whole
    assert pd.fit_discovery(discovery(hostname=value))["hostname"] == "x" * 188 + ASTRAL


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("\ud800", "\ufffd"),
        ("\udfff", "\ufffd"),
        ("ok\udc00x", "ok\ufffdx"),
        ("\ud83e\udd16", "\ufffd\ufffd"),  # an unpaired surrogate PAIR as two code points
        (ASTRAL, ASTRAL),  # a valid astral character is unchanged
    ],
)
def test_surrogates_are_replaced_with_u_fffd(raw: str, expected: str) -> None:
    for key in pd.DISCOVERY_ESCAPED_BUDGETS:
        assert pd.fit_discovery(discovery(**{key: raw}))[key] == expected


def test_surrogate_replacement_happens_before_fitting() -> None:
    # 33 surrogates: each would escape to 6 bytes as-is, and so does U+FFFD.
    fitted = pd.fit_discovery(discovery(hostname="\ud800" * 40))["hostname"]
    assert fitted == "\ufffd" * 33
    assert pd.escaped_size(fitted) <= 200


def test_controller_id_is_never_repaired() -> None:
    with pytest.raises(ValueError, match="controller_id"):
        pd.fit_discovery(discovery(controller_id="ctl_" + "a" * 31 + "\ud800"))


def test_surrogates_are_replaced_before_signing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = discovery(hostname="robot-\ud800", controller_id="ctl_" + "c" * 32)
    monkeypatch.setattr(pairing, "discover", lambda _directory: raw)
    keyed = pd.new_attempt(tmp_path, "https://fleet.example")
    assert keyed["discovery"]["hostname"] == "robot-\ufffd"
    body = pd.start_request(keyed, "a.b")
    assert "\\ufffd" in json.dumps(body["discovery"], ensure_ascii=True)
    unsigned = {k: v for k, v in body.items() if k != "proof"}
    from cryptography import x509

    public_key = x509.load_pem_x509_csr(body["csr_pem"].encode()).public_key()
    assert pd.verify(public_key, pd.start_envelope(unsigned), body["proof"])


def test_hardware_nulls_stay_null_and_other_nulls_are_refused() -> None:
    fitted = pd.fit_discovery(discovery())
    assert fitted["hardware_manufacturer"] is None
    assert fitted["hardware_serial"] is None
    with pytest.raises(ValueError, match="hostname"):
        pd.fit_discovery(discovery(hostname=None))


@pytest.mark.parametrize(
    "bad", ["ctl_" + "A" * 32, "ctl_" + "a" * 33, "ctl_" + "a" * 31, "x", None]
)
def test_controller_id_is_never_truncated_only_refused(bad: object) -> None:
    with pytest.raises(ValueError, match="controller_id"):
        pd.fit_discovery(discovery(controller_id=bad))


def test_extra_or_missing_discovery_fields_are_refused() -> None:
    with pytest.raises(ValueError, match="contract"):
        pd.fit_discovery(discovery(extra="x"))
    incomplete = discovery()
    del incomplete["vcs_ref"]
    with pytest.raises(ValueError, match="contract"):
        pd.fit_discovery(incomplete)


def test_csr_is_refused_never_truncated() -> None:
    pd.check_csr("a" * 4096)
    pd.check_csr("\n" * 2304)  # 4608 escaped bytes in 2304 characters
    with pytest.raises(ValueError, match="CSR"):
        pd.check_csr("\n" * 2305)  # 4610 escaped bytes
    with pytest.raises(ValueError, match="CSR"):
        pd.check_csr("a" * 4097)


def test_start_request_refuses_an_unfitted_discovery(tmp_path: Path) -> None:
    keyed = pd.new_attempt(tmp_path, "https://fleet.example")
    with pytest.raises(ValueError, match="budget"):
        pd.start_request({**keyed, "discovery": discovery(hostname=ASTRAL * 17)}, "a.b")


def test_new_attempt_fits_discovery_before_signing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = discovery(
        **{key: ASTRAL * 100 for key in pd.DISCOVERY_ESCAPED_BUDGETS},
        controller_id="ctl_" + "b" * 32,
    )
    monkeypatch.setattr(pairing, "discover", lambda _directory: raw)
    keyed = pd.new_attempt(tmp_path, "https://fleet.example")
    for key, budget in pd.DISCOVERY_ESCAPED_BUDGETS.items():
        assert pd.escaped_size(keyed["discovery"][key]) <= budget
    body = pd.start_request(keyed, "a.b")
    assert body["discovery"] == keyed["discovery"]  # signed as fitted
    unsigned = {k: v for k, v in body.items() if k != "proof"}
    from cryptography import x509

    public_key = x509.load_pem_x509_csr(body["csr_pem"].encode()).public_key()
    assert pd.verify(public_key, pd.start_envelope(unsigned), body["proof"])


@pytest.mark.parametrize("char", ["x", BMP, ASTRAL])
def test_complete_start_body_at_every_maximum_is_at_most_7264_bytes(char: str) -> None:
    worst = pd.fit_discovery(
        discovery(
            **{key: char * 400 for key in pd.DISCOVERY_ESCAPED_BUDGETS},
            container=False,
        )
    )
    body = {
        "protocol_version": pd.PROTOCOL_VERSION,
        "request_id": "f" * 32,
        "nonce": "a" * 255 + "." + "b" * 256,  # 512 ASCII bytes
        "csr_pem": "\n" * (pd.CSR_MAX_ESCAPED // 2),  # 4608 escaped bytes
        "discovery": worst,
        "proof": "A" * pd.PROOF_MAX_LENGTH,
    }
    data = client.encode_body(body, client.START_MAX_REQUEST)
    assert len(data) <= pd.START_BODY_MAX_AT_MAXIMA
    assert len(json.dumps(body, separators=(",", ":"), ensure_ascii=True)) == len(data)
