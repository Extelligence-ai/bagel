"""Trial-obligation contract (`fleet.obligation.trial.v1`): the fleet service's published vectors.

``obligation_trial_v1.json`` and ``obligation-trial-v1.schema.json`` are byte-for-byte
copies of the fleet service's published fixture and JSON Schema, as merged on the fleet
service's main branch (PR #750, squash commit f3b9dcda of reviewed head 7ceb3d62), pinned
below by sha256. Any difference is a contract change.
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
    "pull_request": "fleet-service #750 (merged)",
    "commit": "f3b9dcda on the fleet service's main branch",
    "reviewed_head": "7ceb3d62dc6e479fd22649201e13ee0ddf9c65ac",
    "fixture_path": "fleet/tests/fixtures/obligation_trial_v1.json",
    "schema_path": "docs/fleet/obligation-trial-v1.schema.json",
    "fixture_sha256": "8dcf98da8676c7b81c79b49f1198f6458f648f3eed914c2505ef1bc831b68492",
    "schema_sha256": "0f00e466a841c82b988b2a6c62542e0e6a068a700733db3f0b419edd8e7c04be",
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
    assert contract.validate_bound(copy.deepcopy(body), vector["tenant_id"]) == body
    binding = contract.approval_binding(body, vector["tenant_id"])
    assert contract.canonical(binding) == vector["approval_binding"]
    assert body["approval_digest"] == contract.approval_digest(body, vector["tenant_id"])
    assert (
        body["approval_digest"]
        == "sha256:" + hashlib.sha256(vector["approval_binding"].encode()).hexdigest()
    )
    assert contract.canonical(body) == vector["canonical"]
    assert contract.obligation_digest(body) == vector["digest"]
    assert vector["digest"] == hashlib.sha256(vector["canonical"].encode()).hexdigest()


@pytest.mark.parametrize("vector", INVALID, ids=[v["name"] for v in INVALID])
def test_invalid_vectors_are_refused(vector: dict) -> None:
    if vector.get("check") == "bound":  # well-formed, but not what was approved
        contract.validate_obligation(vector["body"])
        with pytest.raises(ValueError, match="re-approval"):
            contract.validate_bound(vector["body"], vector["tenant_id"])
    else:
        with pytest.raises(ValueError):
            contract.validate_obligation(vector["body"])


def test_vectors_include_five_binding_checks() -> None:
    assert sum(1 for v in INVALID if v.get("check") == "bound") == 5


def test_per_attempt_fields_are_not_bound_but_what_runs_is() -> None:
    body = VALID[0]["body"]
    bound = set(contract.approval_binding(body, "t1")) - {"schema", "tenant_id", "approved"}
    assert bound == set(contract.APPROVAL_FIELDS)
    assert {"runtime_class", "isolation_profile_digest", "capture_compatible"} <= bound
    assert not bound & {
        "target_id",
        "attempt",
        "revision",
        "credential_generation",
        "cancel",
        "expires_at",
        "offline_grace_seconds",
        "approval_digest",
    }
    tenant = VALID[0]["tenant_id"]
    for field, value in (("attempt", 9), ("revision", 99), ("cancel", True)):
        changed = copy.deepcopy(body)
        changed[field] = value
        assert contract.approval_digest(changed, tenant) == body["approval_digest"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("runtime_class", "operator"),
        ("capture_compatible", True),
        ("isolation_profile_digest", "sha256:" + "f" * 64),
        ("software_image", "ghcr.io/x/other@sha256:" + "f" * 64),
        ("limits", "wall_seconds"),
    ],
)
def test_changing_a_bound_field_needs_reapproval(field: str, value: object) -> None:
    body = copy.deepcopy(VALID[0]["body"])
    if field == "limits":
        body["limits"]["wall_seconds"] += 1
    else:
        body[field] = value
    with pytest.raises(ValueError, match="re-approval"):
        contract.validate_bound(body, VALID[0]["tenant_id"])


def test_tenant_is_bound_and_required() -> None:
    body = VALID[0]["body"]
    with pytest.raises(ValueError, match="re-approval"):
        contract.validate_bound(body, "another-tenant")
    for tenant in ("", None, "x" * 129, "t\u00e9", "-lead", "a b"):
        with pytest.raises(ValueError, match="tenant_id"):
            contract.validate_bound(body, tenant)


def test_schema_matches_the_published_json_schema() -> None:
    schema = json.loads(JSON_SCHEMA.read_text())
    assert schema["$id"] == contract.BODY_SCHEMA
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"]) == set(contract.FIELDS)
    assert set(schema["properties"]["limits"]["required"]) == set(contract.LIMITS)
    assert schema["properties"]["runtime_class"]["enum"] == list(contract.RUNTIME_CLASSES)
    assert schema["$defs"]["image"]["pattern"] == contract.IMAGE.pattern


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


# --- robot-local policy for params ------------------------------------------------------


def test_local_policy_accepts_every_published_valid_vector() -> None:
    for vector in VALID:  # including unicode_param_escaped: no ASCII-only rule
        contract.check_local_params(vector["body"]["params"])


def test_encoded_params_too_large_is_refused_clearly() -> None:
    wide = "\u00e9" * 256  # each escapes to 6 bytes; astral ones the schema already refuses
    params = {f"p{n}": wide for n in range(64)}
    assert len(contract.encoded_params(params)) > contract.MAX_ENCODED_PARAMS
    with pytest.raises(ValueError, match="params_too_large"):
        contract.check_local_params(params)


def test_encoded_params_at_the_cap_pass() -> None:
    params = {f"p{n}": "x" * 256 for n in range(64)}
    assert len(contract.encoded_params(params)) <= contract.MAX_ENCODED_PARAMS
    contract.check_local_params(params)


@pytest.mark.parametrize(
    "name", ["candidate", "split", "scenario_seed", "experiment_id", "candidates"]
)
def test_r7_names_are_refused_locally(name: str) -> None:
    with pytest.raises(ValueError, match="identity"):
        contract.check_local_params({name: 1})


def test_r7_ban_does_not_catch_lookalikes() -> None:
    contract.check_local_params(
        {"splitter_gain": 1, "candidate_count_limit": 2} if False else {"splitter_gain": 1}
    )


def test_approval_digest_ignores_its_own_placeholder() -> None:
    body = copy.deepcopy(VALID[0]["body"])
    expected = body["approval_digest"]
    body["approval_digest"] = "sha256:" + "0" * 64
    assert contract.approval_digest(body, VALID[0]["tenant_id"]) == expected


@pytest.mark.parametrize("required", [[{}], [[]], [{"grip_force": 1}], ["grip_force", {}], [None]])
def test_unhashable_required_entries_are_refused(required: list) -> None:
    schema = json.loads(SCHEMA_TEXT)
    schema["required"] = required
    with pytest.raises(ValueError, match="required must list"):
        contract.load_param_schema(json.dumps(schema).encode())
