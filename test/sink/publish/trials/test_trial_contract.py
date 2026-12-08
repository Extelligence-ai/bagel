"""Trial-obligation contract (`fleet.obligation.trial.v1`): vectors and negative cases.

The vector file is PROVISIONAL until the fleet service publishes its fixture
vectors; it is then replaced by theirs and these tests must pass unchanged.
"""

import ast
import copy
import json
from pathlib import Path

import pytest

from bagel_mcp.sink.publish.delivery import contract as capture_contract
from bagel_mcp.sink.publish.trials import contract

VECTOR_FILE = Path(__file__).with_name("trial-obligation-v1.provisional.json")
VECTORS = json.loads(VECTOR_FILE.read_text())
VALID = VECTORS["valid"]
INVALID = VECTORS["invalid"]
SCHEMA_TEXT = VECTORS["param_schema"]["text"]


def _schema() -> dict:
    return json.loads(SCHEMA_TEXT)


def test_vector_file_is_marked_provisional() -> None:
    # Flip this (and drop the provisional file) when the fleet service's vectors land.
    assert VECTORS["provisional"] is True
    assert VECTORS["schema"] == contract.BODY_SCHEMA == "fleet.obligation.trial.v1"


def test_reuses_fleet_canonical_encoding() -> None:
    assert contract.canonical is capture_contract.canonical
    assert contract.digest is capture_contract.digest


@pytest.mark.parametrize("vector", VALID, ids=[v["name"] for v in VALID])
def test_valid_vectors(vector: dict) -> None:
    obligation = contract.validate_obligation(vector["obligation"])
    body = contract.validate_body(vector["obligation"]["body"])
    assert contract.canonical(body) == vector["canonical_body"]
    assert contract.digest(body) == vector["digest"] == obligation["digest"]


@pytest.mark.parametrize("vector", INVALID, ids=[v["name"] for v in INVALID])
def test_invalid_vectors(vector: dict) -> None:
    with pytest.raises(ValueError):
        contract.validate_obligation(vector["obligation"])


def test_digest_covers_every_body_field() -> None:
    base = VALID[0]["obligation"]
    for key in ("params", "limits", "offline_grace_seconds", "driver_image"):
        changed = copy.deepcopy(base)
        if key == "params":
            changed["body"]["params"]["seed"] += 1
        elif key == "limits":
            changed["body"]["limits"]["pids"] += 1
        elif key == "offline_grace_seconds":
            changed["body"]["offline_grace_seconds"] += 1
        else:
            changed["body"]["driver_image"] = changed["body"]["driver_image"][:-1] + "f"
        with pytest.raises(ValueError, match="digest"):
            contract.validate_obligation(changed)


def test_validate_returns_independent_copy() -> None:
    original = copy.deepcopy(VALID[1]["obligation"])
    result = contract.validate_obligation(original)
    result["body"]["params"]["seed"] = -1
    assert original == VALID[1]["obligation"]


@pytest.mark.parametrize(
    ("value", "ceiling", "expected"), [(120, 300, 120), (120, 60, 60), (3600, 3600, 3600)]
)
def test_offline_grace_capped_by_local_ceiling(value: int, ceiling: int, expected: int) -> None:
    body = copy.deepcopy(VALID[0]["obligation"]["body"])
    body["offline_grace_seconds"] = value
    assert contract.effective_offline_grace(body, ceiling) == expected


def test_offline_grace_rejects_bad_local_ceiling() -> None:
    with pytest.raises(ValueError):
        contract.effective_offline_grace(VALID[0]["obligation"]["body"], 0)


def test_default_offline_grace_constant() -> None:
    assert contract.DEFAULT_OFFLINE_GRACE_SECONDS == 120


@pytest.mark.parametrize(
    ("value", "bound"),
    [
        (1, {"enum": [True]}),
        (1.0, {"enum": [1]}),
        (True, {"minimum": 0, "maximum": 1}),
        ("5", {"minimum": 0, "maximum": 10}),
    ],
)
def test_envelope_membership_is_type_exact(value: object, bound: dict) -> None:
    body = copy.deepcopy(VALID[0]["obligation"]["body"])
    body["params"] = {"p": value}
    body["envelope"] = {"p": bound}
    with pytest.raises(ValueError):
        contract.validate_body(body)


# --- Driver parameter schema --------------------------------------------------------------


def test_param_schema_vector_digest() -> None:
    schema = contract.load_param_schema(SCHEMA_TEXT.encode())
    assert contract.digest(schema) == VECTORS["param_schema"]["digest"]


@pytest.mark.parametrize("vector", VALID, ids=[v["name"] for v in VALID])
def test_driver_schema_binds_params(vector: dict) -> None:
    schema = contract.load_param_schema(SCHEMA_TEXT.encode())
    contract.check_driver_schema(vector["obligation"]["body"], schema)


def test_driver_schema_digest_mismatch_refused() -> None:
    schema = _schema()
    schema["properties"]["seed"]["maximum"] = 10**9
    schema = contract.load_param_schema(json.dumps(schema).encode())
    with pytest.raises(ValueError, match="param_schema_digest"):
        contract.check_driver_schema(VALID[0]["obligation"]["body"], schema)


def test_param_schema_size_cap_counts_bytes() -> None:
    text = SCHEMA_TEXT.encode()
    padded = text[:-1] + b" " * (contract.MAX_PARAM_SCHEMA_BYTES - len(text)) + b"}"
    assert len(padded) == contract.MAX_PARAM_SCHEMA_BYTES
    contract.load_param_schema(padded)
    with pytest.raises(ValueError, match="at most"):
        contract.load_param_schema(padded + b" ")


def _mutated(mutate: object) -> bytes:
    schema = _schema()
    mutate(schema)
    return json.dumps(schema).encode()


@pytest.mark.parametrize(
    "data",
    [
        _mutated(lambda s: s.__setitem__("$ref", "https://example.com/schema.json")),
        _mutated(lambda s: s.__setitem__("$id", "https://example.com/schema.json")),
        _mutated(
            lambda s: s.__setitem__("$schema", "https://json-schema.org/draft/2020-12/schema")
        ),
        _mutated(lambda s: s["properties"].__setitem__("x", {"$ref": "#/$defs/x"})),
        _mutated(lambda s: s["properties"].__setitem__("x", {"$ref": "https://example.com/x"})),
        _mutated(lambda s: s.__setitem__("$defs", {})),
        _mutated(lambda s: s["properties"]["approach"].__setitem__("format", "uri")),
        _mutated(lambda s: s["properties"]["approach"].__setitem__("pattern", "(a+)+$")),
        _mutated(lambda s: s["properties"].__setitem__("x", {"type": "object"})),
        _mutated(lambda s: s["properties"].__setitem__("x", {"type": "array"})),
        _mutated(lambda s: s["properties"].__setitem__("x", {"type": ["number", "null"]})),
        _mutated(lambda s: s["properties"].__setitem__("Bad-Name", {"type": "number"})),
        _mutated(lambda s: s["properties"].__setitem__("candidate_id", {"type": "number"})),
        _mutated(lambda s: s["properties"]["seed"].__setitem__("minimum", 10**7)),
        _mutated(lambda s: s["properties"]["approach"].__setitem__("maxLength", 0)),
        _mutated(lambda s: s.__setitem__("additionalProperties", True)),
        _mutated(lambda s: s.pop("additionalProperties")),
        _mutated(lambda s: s.__setitem__("type", "array")),
        _mutated(lambda s: s.__setitem__("required", ["missing"])),
        _mutated(lambda s: s.__setitem__("required", ["seed", "seed"])),
        _mutated(lambda s: s.pop("bagel")),
        _mutated(lambda s: s["bagel"].__setitem__("sut_port", 0)),
        _mutated(lambda s: s["bagel"].__setitem__("sut_port", 65536)),
        _mutated(lambda s: s["bagel"].__setitem__("sut_port", "8080")),
        _mutated(lambda s: s["bagel"].__setitem__("sut_env", "PORT")),
        b'{"type": "object", "type": "object"}',
        b'{"type": "object", "properties": {"x": {"type": "number", "maximum": NaN}}}',
        b'{"type": "object", "properties": {"x": {"type": "number", "maximum": Infinity}}}',
        b'{"type": "object", "properties": {"x": {"type": "number", "maximum": 1e400}}, '
        b'"required": [], "additionalProperties": false, "bagel": {"sut_port": 1}}',
        b"\xff\xfe",
        b"not json",
        b"[]",
    ],
)
def test_param_schema_negative(data: bytes) -> None:
    with pytest.raises(ValueError):
        contract.load_param_schema(data)


@pytest.mark.parametrize(
    "params",
    [
        {"approach": "top", "seed": 1},  # grip_force required
        {"grip_force": 0.4, "approach": "top", "seed": 1},
        {"grip_force": 60.5, "approach": "top", "seed": 1},
        {"grip_force": True, "approach": "top", "seed": 1},
        {"grip_force": 10, "approach": "under", "seed": 1},
        {"grip_force": 10, "approach": "top", "seed": 1.5},
        {"grip_force": 10, "approach": "top", "seed": 1, "use_damping": 1},
        {"grip_force": 10, "approach": "top", "seed": 1, "undeclared": 1},
    ],
)
def test_params_checked_against_driver_schema(params: dict) -> None:
    schema = contract.load_param_schema(SCHEMA_TEXT.encode())
    with pytest.raises(ValueError):
        contract.validate_params(schema, params)


def test_contract_module_has_no_runtime_imports() -> None:
    """PR 1 scope: pure validation. No process, network, container or filesystem effects."""
    tree = ast.parse(Path(contract.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert imported <= {
        "__future__",
        "json",
        "math",
        "re",
        "datetime",
        "bagel_mcp.sink.publish.delivery.contract",
    }


# --- binding fields (runtime_class, isolation_profile_digest, capture_compatible) ---------


def _body() -> dict:
    return copy.deepcopy(VALID[0]["obligation"]["body"])


def test_absent_capture_compatible_is_refused() -> None:
    body = _body()
    del body["capture_compatible"]
    with pytest.raises(ValueError, match="Unsupported or missing"):
        contract.validate_body(body)


@pytest.mark.parametrize("value", [None, 0, 1, "false", "true"])
def test_capture_compatible_must_be_a_real_boolean(value: object) -> None:
    body = _body()
    body["capture_compatible"] = value
    with pytest.raises(ValueError, match="no default"):
        contract.validate_body(body)


@pytest.mark.parametrize(
    "value", ["d" * 64, "sha256:" + "D" * 64, "sha256:" + "d" * 63, "sha512:" + "d" * 64, 7]
)
def test_bad_isolation_profile_digest_is_refused(value: object) -> None:
    body = _body()
    body["isolation_profile_digest"] = value
    with pytest.raises(ValueError, match="isolation_profile_digest"):
        contract.validate_body(body)


@pytest.mark.parametrize("value", ["kata", "runsc", "Candidate", None, ""])
def test_unknown_runtime_class_is_refused(value: object) -> None:
    body = _body()
    body["runtime_class"] = value
    with pytest.raises(ValueError, match="runtime_class"):
        contract.validate_body(body)


def test_runtime_class_maps_to_runtimes() -> None:
    assert contract.RUNTIME_CLASSES == {"candidate": "runsc", "operator": "runc"}


@pytest.mark.parametrize("where", ["body", "obligation", "limits"])
def test_unknown_fields_are_refused(where: str) -> None:
    obligation = copy.deepcopy(VALID[0]["obligation"])
    target = {
        "body": obligation["body"],
        "obligation": obligation,
        "limits": obligation["body"]["limits"],
    }
    target[where]["unexpected"] = True
    obligation["digest"] = contract.digest(obligation["body"])
    with pytest.raises(ValueError, match="Unsupported or missing"):
        contract.validate_obligation(obligation)


def test_deeply_nested_schema_is_a_value_error() -> None:
    with pytest.raises(ValueError, match="nested too deeply"):
        contract.load_param_schema(b"[" * 60000)
    nested: dict = {"type": "object"}
    for _ in range(12):
        nested = {"x": nested}
    with pytest.raises(ValueError):
        contract.load_param_schema(json.dumps(nested).encode())


@pytest.mark.parametrize("text", ["top\u202e", "top\u0085", "caf\u00e9"])
def test_param_strings_are_printable_ascii(text: str) -> None:
    body = _body()
    body["params"]["approach"] = text
    with pytest.raises(ValueError, match="printable"):
        contract.validate_body(body)
