"""Trial-obligation contract (`fleet.obligation.trial.v1`): the fleet service's published vectors.

``obligation_trial_v1.json`` and ``obligation-trial-v1.schema.json`` are byte-for-byte
copies of the fleet service's published fixture and JSON Schema (fleet-service PR #750
at da375bcf646cbf8515eb9ccdaeb9597581cffd4f), pinned below by sha256. Re-pin them
against the merged files; any difference is a contract change.
"""

import ast
import copy
import hashlib
import json
from pathlib import Path

import pytest

from bagel_mcp.sink.publish.delivery import contract as capture_contract
from bagel_mcp.sink.publish.trials import contract

HERE = Path(__file__).parent
FIXTURE = HERE / "obligation_trial_v1.json"
JSON_SCHEMA = HERE / "obligation-trial-v1.schema.json"
SOURCE = {
    "pull_request": "fleet-service #750",
    "head": "da375bcf646cbf8515eb9ccdaeb9597581cffd4f",
    "fixture_sha256": "86706cebf0e2f76179085f42dfabd0087e87e6f64a58b25fb2c6173b8140d211",
    "schema_sha256": "ea44322e3f978c6faa4684ae0d24ca0837c0eb306a1178cf8731cfb2e40c2ac0",
}
VECTORS = json.loads(FIXTURE.read_text())
VALID = VECTORS["valid"]
INVALID = VECTORS["invalid"]
DRIVER_SCHEMA = {
    "type": "object",
    "properties": {
        "grip_force": {"type": "number", "minimum": 0.5, "maximum": 60.25},
        "approach": {"type": "string", "enum": ["top", "side"]},
        "seed": {"type": "integer", "minimum": 0, "maximum": 1000000},
        "use_damping": {"type": "boolean"},
    },
    "required": ["grip_force", "approach"],
    "additionalProperties": False,
    "bagel": {"sut_port": 8080},
}
SCHEMA_TEXT = json.dumps(DRIVER_SCHEMA, indent=2)


def _schema() -> dict:
    return json.loads(SCHEMA_TEXT)


def test_pinned_copies_are_unchanged() -> None:
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == SOURCE["fixture_sha256"]
    assert hashlib.sha256(JSON_SCHEMA.read_bytes()).hexdigest() == SOURCE["schema_sha256"]
    assert VECTORS["schema"] == contract.BODY_SCHEMA == "fleet.obligation.trial.v1"


def test_reuses_fleet_canonical_encoding() -> None:
    assert contract.canonical is capture_contract.canonical
    assert contract.digest is capture_contract.digest


@pytest.mark.parametrize("vector", VALID, ids=[v["name"] for v in VALID])
def test_valid_vectors_byte_for_byte(vector: dict) -> None:
    body = vector["body"]
    assert contract.validate_obligation(copy.deepcopy(body)) == body
    assert contract.canonical(body) == vector["canonical"]
    assert contract.obligation_digest(body) == vector["digest"]
    assert vector["digest"] == hashlib.sha256(vector["canonical"].encode()).hexdigest()


@pytest.mark.parametrize("vector", INVALID, ids=[v["name"] for v in INVALID])
def test_invalid_vectors_are_refused(vector: dict) -> None:
    with pytest.raises(ValueError):
        contract.validate_obligation(vector["body"])


def test_schema_matches_the_published_json_schema() -> None:
    schema = json.loads(JSON_SCHEMA.read_text())
    assert schema["$id"] == contract.BODY_SCHEMA
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"]) == set(contract.FIELDS)
    assert set(schema["properties"]["limits"]["required"]) == set(contract.LIMITS)
    assert schema["properties"]["runtime_class"]["enum"] == list(contract.RUNTIME_CLASSES)


def test_vectors_cover_both_runtime_classes_and_capture_values() -> None:
    assert {v["body"]["runtime_class"] for v in VALID} == set(contract.RUNTIME_CLASSES)
    assert {v["body"]["capture_compatible"] for v in VALID} == {True, False}


def _body() -> dict:
    return copy.deepcopy(VALID[0]["body"])


def test_absent_capture_compatible_is_refused() -> None:
    body = _body()
    del body["capture_compatible"]
    with pytest.raises(ValueError, match="exactly the documented fields"):
        contract.validate_obligation(body)


@pytest.mark.parametrize("value", [None, 0, 1, "false", "true"])
def test_capture_compatible_must_be_a_real_boolean(value: object) -> None:
    body = _body()
    body["capture_compatible"] = value
    with pytest.raises(ValueError, match="no default"):
        contract.validate_obligation(body)


@pytest.mark.parametrize(
    "value", ["a" * 64, "sha256:" + "A" * 64, "sha256:" + "a" * 63, "sha512:" + "a" * 64, 7]
)
def test_bad_isolation_profile_digest_is_refused(value: object) -> None:
    body = _body()
    body["isolation_profile_digest"] = value
    with pytest.raises(ValueError, match="isolation_profile_digest"):
        contract.validate_obligation(body)


@pytest.mark.parametrize("value", ["kata", "runsc", "Candidate", None, ""])
def test_unknown_runtime_class_is_refused(value: object) -> None:
    body = _body()
    body["runtime_class"] = value
    with pytest.raises(ValueError, match="runtime_class"):
        contract.validate_obligation(body)


def test_runtime_class_maps_to_runtimes() -> None:
    assert contract.RUNTIME_CLASSES == {"candidate": "runsc", "operator": "runc"}


@pytest.mark.parametrize("field", ["experiment_id", "candidate_id", "split", "scenario", "extra"])
def test_unknown_fields_are_refused(field: str) -> None:
    body = _body()
    body[field] = "x"
    with pytest.raises(ValueError, match="exactly the documented fields"):
        contract.validate_obligation(body)


def test_unknown_limit_is_refused() -> None:
    body = _body()
    body["limits"]["gpus"] = 1
    with pytest.raises(ValueError, match="limits"):
        contract.validate_obligation(body)


def test_validate_returns_independent_copy() -> None:
    original = _body()
    result = contract.validate_obligation(original)
    result["params"]["grip_force"] = -1
    assert original == VALID[0]["body"]


@pytest.mark.parametrize(
    ("value", "ceiling", "expected"), [(120, 300, 120), (120, 60, 60), (3600, 3600, 3600)]
)
def test_offline_grace_capped_by_local_ceiling(value: int, ceiling: int, expected: int) -> None:
    body = _body()
    body["offline_grace_seconds"] = value
    assert contract.effective_offline_grace(body, ceiling) == expected


def test_offline_grace_rejects_bad_local_ceiling() -> None:
    with pytest.raises(ValueError):
        contract.effective_offline_grace(_body(), 0)


def test_default_offline_grace_constant() -> None:
    assert contract.DEFAULT_OFFLINE_GRACE_SECONDS == 120


# --- Driver parameter schema --------------------------------------------------------------


def _bound_body(schema: dict) -> dict:
    body = _body()
    body["params"] = {"grip_force": 12.5, "approach": "top"}
    body["param_schema_digest"] = "sha256:" + contract.digest(schema)
    return body


def test_driver_schema_binds_params() -> None:
    schema = contract.load_param_schema(SCHEMA_TEXT.encode())
    contract.check_driver_schema(_bound_body(schema), schema)


def test_driver_schema_digest_mismatch_refused() -> None:
    schema = contract.load_param_schema(SCHEMA_TEXT.encode())
    body = _bound_body(schema)
    other = _schema()
    other["properties"]["seed"]["maximum"] = 10**9
    other = contract.load_param_schema(json.dumps(other).encode())
    with pytest.raises(ValueError, match="param_schema_digest"):
        contract.check_driver_schema(body, other)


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


def test_deeply_nested_schema_is_a_value_error() -> None:
    with pytest.raises(ValueError, match="nested too deeply"):
        contract.load_param_schema(b"[" * 60000)
    nested: dict = {"type": "object"}
    for _ in range(12):
        nested = {"x": nested}
    with pytest.raises(ValueError):
        contract.load_param_schema(json.dumps(nested).encode())
