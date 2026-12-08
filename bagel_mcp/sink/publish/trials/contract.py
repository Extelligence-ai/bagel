"""Closed, versioned trial-obligation contract (`fleet.obligation.trial.v1`).

A trial obligation is finite work the fleet service asks one installation to do
once. It arrives beside the effective desired-state document but is stored and
validated apart from it: nothing here can be produced by editing a profile.

This module is pure validation. It runs nothing, opens no network connection and
touches no container engine. It accepts no commands, paths, URLs, environment,
SQL or credentials; images are digest-pinned references and parameters are flat
scalars checked against an approved envelope.

The schema mirrors the fleet service's published contract. Until the fleet
service publishes its fixture vectors, the vectors in the tests are provisional.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime

from bagel_mcp.sink.publish.delivery.contract import canonical, digest

__all__ = [
    "BODY_SCHEMA",
    "DEFAULT_OFFLINE_GRACE_SECONDS",
    "KIND",
    "MAX_PARAM_SCHEMA_BYTES",
    "canonical",
    "check_driver_schema",
    "digest",
    "effective_offline_grace",
    "load_param_schema",
    "validate_body",
    "validate_obligation",
    "validate_params",
]

BODY_SCHEMA = "fleet.obligation.trial.v1"
KIND = "trial"
ORIGINS = ("sim", "real")
DEFAULT_OFFLINE_GRACE_SECONDS = 120
MAX_OFFLINE_GRACE_SECONDS = 3600
MAX_PARAM_SCHEMA_BYTES = 64 * 1024

TARGET_ID = re.compile(r"trl_[0-9a-f]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")
IMAGE = re.compile(r"[a-z0-9][a-z0-9._:/-]{0,447}@sha256:[0-9a-f]{64}")
INSTALLATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
PARAM_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_PARAMS = 64
MAX_STRING = 128
MAX_ENUM = 64
MAX_INT = 2**63 - 1
MAX_TIMESTAMP = 64
PRINTABLE = range(32, 127)

# R7: experiment, candidate, split and scenario identity live host-side only.
FORBIDDEN_NAME_PARTS = frozenset(
    {
        "experiment",
        "experiments",
        "candidate",
        "candidates",
        "split",
        "splits",
        "scenario",
        "scenarios",
    }
)

OBLIGATION_KEYS = (
    "target_id",
    "attempt",
    "installation_id",
    "credential_generation",
    "revision",
    "kind",
    "origin",
    "body",
    "digest",
    "approval_digest",
    "expires_at",
)
OBLIGATION_OPTIONAL = ("cancelled_at",)
BODY_KEYS = (
    "schema",
    "driver_image",
    "software_image",
    "param_schema_digest",
    "params",
    "limits",
    "offline_grace_seconds",
    "runtime_class",
    "isolation_profile_digest",
    "capture_compatible",
)
BODY_OPTIONAL = ("envelope",)
# candidate -> runsc, operator -> runc. Bound into the approval digest.
RUNTIME_CLASSES = {"candidate": "runsc", "operator": "runc"}
ISOLATION_PROFILE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
MAX_SCHEMA_DEPTH = 8

# name -> (minimum, maximum); every limit is a required integer.
LIMITS = {
    "wall_seconds": (1, 86400),
    "memory_bytes": (16 * 2**20, 64 * 2**30),
    "cpu_millis": (100, 64000),
    "pids": (1, 4096),
    "output_files": (1, 100000),
    "output_file_bytes": (1, 2**40),
    "output_total_bytes": (1, 2**40),
}


def _keys(value: object, required: tuple[str, ...], optional: tuple[str, ...], what: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{what} must be an object.")
    unknown = set(value) - set(required) - set(optional)
    missing = set(required) - set(value)
    if unknown or missing:
        raise ValueError(f"Unsupported or missing fields in {what}.")
    return value


def _integer(value: object, minimum: int, maximum: int, name: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}.")
    return value


def _timestamp(value: object, name: str) -> datetime:
    if not isinstance(value, str) or len(value) > MAX_TIMESTAMP:
        raise ValueError(f"{name} must be an ISO-8601 timestamp.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{name} must be an ISO-8601 timestamp.") from None
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must include a timezone.")
    return parsed


def _scalar(value: object, name: str) -> None:
    if type(value) is bool:
        return
    if type(value) is int:
        if not -MAX_INT <= value <= MAX_INT:
            raise ValueError(f"Parameter {name} is out of range.")
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"Parameter {name} must be finite.")
        return
    if isinstance(value, str):
        if len(value) > MAX_STRING or any(
            not PRINTABLE.start <= ord(c) < PRINTABLE.stop for c in value
        ):
            raise ValueError(f"Parameter {name} must be a short printable string.")
        return
    raise ValueError(f"Parameter {name} must be a number, boolean or short string.")


def _name(value: object, what: str) -> str:
    if not isinstance(value, str) or not PARAM_NAME.fullmatch(value):
        raise ValueError(f"{what} names must be short lower_snake_case identifiers.")
    if set(value.split("_")) & FORBIDDEN_NAME_PARTS:
        raise ValueError(
            f"{what} names must not carry experiment, candidate, split or scenario identity."
        )
    return value


def _params(value: object) -> dict:
    if not isinstance(value, dict) or len(value) > MAX_PARAMS:
        raise ValueError(f"params must be an object of at most {MAX_PARAMS} entries.")
    for key, item in value.items():
        _name(key, "Parameter")
        _scalar(item, key)
    return value


def _number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _envelope(value: object, params: dict) -> dict:
    if not isinstance(value, dict) or set(value) != set(params):
        raise ValueError("envelope must bound exactly the supplied params.")
    for key, bound in value.items():
        if not isinstance(bound, dict):
            raise ValueError(f"Envelope for {key} must be an object.")
        if set(bound) == {"minimum", "maximum"}:
            if not (_number(bound["minimum"]) and _number(bound["maximum"])):
                raise ValueError(f"Envelope bounds for {key} must be finite numbers.")
            if bound["minimum"] > bound["maximum"]:
                raise ValueError(f"Envelope for {key} has minimum above maximum.")
        elif set(bound) == {"enum"}:
            choices = bound["enum"]
            if not isinstance(choices, list) or not 1 <= len(choices) <= MAX_ENUM:
                raise ValueError(f"Envelope enum for {key} must list 1-{MAX_ENUM} values.")
            for choice in choices:
                _scalar(choice, key)
        else:
            raise ValueError(f"Envelope for {key} must be minimum/maximum or enum.")
    return value


def _inside(value: object, bound: dict) -> bool:
    if "enum" in bound:
        # Exact type and value: 1 does not match True, and 1 does not match 1.0.
        return any(type(value) is type(choice) and value == choice for choice in bound["enum"])
    return (
        _number(value) and type(value) is not bool and bound["minimum"] <= value <= bound["maximum"]
    )


def validate_body(body: dict) -> dict:  # noqa: C901 -- one closed schema
    """Validate a closed `fleet.obligation.trial.v1` body and return its canonical copy."""
    _keys(body, BODY_KEYS, BODY_OPTIONAL, "trial obligation body")
    if body["schema"] != BODY_SCHEMA:
        raise ValueError("Unsupported trial obligation schema.")
    for key in ("driver_image", "software_image"):
        if not isinstance(body[key], str) or not IMAGE.fullmatch(body[key]):
            raise ValueError(f"{key} must be pinned with @sha256 and contain no credentials.")
    if not isinstance(body["param_schema_digest"], str) or not SHA256.fullmatch(
        body["param_schema_digest"]
    ):
        raise ValueError("param_schema_digest must be a lowercase SHA-256 hex digest.")
    params = _params(body["params"])
    limits = _keys(body["limits"], tuple(LIMITS), (), "limits")
    for key, (low, high) in LIMITS.items():
        _integer(limits[key], low, high, key)
    if limits["output_file_bytes"] > limits["output_total_bytes"]:
        raise ValueError("output_file_bytes must not exceed output_total_bytes.")
    _integer(body["offline_grace_seconds"], 1, MAX_OFFLINE_GRACE_SECONDS, "offline_grace_seconds")
    if not isinstance(body["runtime_class"], str) or body["runtime_class"] not in RUNTIME_CLASSES:
        raise ValueError("runtime_class must be candidate or operator.")
    if not isinstance(
        body["isolation_profile_digest"], str
    ) or not ISOLATION_PROFILE_DIGEST.fullmatch(body["isolation_profile_digest"]):
        raise ValueError("isolation_profile_digest must be sha256: followed by 64 lowercase hex.")
    if type(body["capture_compatible"]) is not bool:
        raise ValueError("capture_compatible must be a boolean; there is no default.")
    if "envelope" in body:
        envelope = _envelope(body["envelope"], params)
        for key, value in params.items():
            if not _inside(value, envelope[key]):
                raise ValueError(f"Parameter {key} lies outside the approved envelope.")
    return json.loads(canonical(body))


def validate_obligation(obligation: dict) -> dict:
    """Validate one delivered obligation, including its body digest, and return a canonical copy.

    The approval digest is checked for shape here. Its binding formula (which body
    fields and server-side approval fields it covers) is published by the fleet
    service with its fixture vectors; robot-side recomputation lands with them.
    Until then the fleet service fences the claim on it.
    """
    _keys(obligation, OBLIGATION_KEYS, OBLIGATION_OPTIONAL, "trial obligation")
    if not isinstance(obligation["target_id"], str) or not TARGET_ID.fullmatch(
        obligation["target_id"]
    ):
        raise ValueError("target_id must be a trial id (trl_ followed by 32 lowercase hex).")
    _integer(obligation["attempt"], 1, MAX_INT, "attempt")
    _integer(obligation["credential_generation"], 1, MAX_INT, "credential_generation")
    _integer(obligation["revision"], 1, MAX_INT, "revision")
    if not isinstance(obligation["installation_id"], str) or not INSTALLATION_ID.fullmatch(
        obligation["installation_id"]
    ):
        raise ValueError("installation_id is malformed.")
    if obligation["kind"] != KIND:
        raise ValueError("Unsupported obligation kind.")
    if obligation["origin"] not in ORIGINS:
        raise ValueError("origin must be sim or real.")
    for key in ("digest", "approval_digest"):
        if not isinstance(obligation[key], str) or not SHA256.fullmatch(obligation[key]):
            raise ValueError(f"{key} must be a lowercase SHA-256 hex digest.")
    _timestamp(obligation["expires_at"], "expires_at")
    if obligation.get("cancelled_at") is not None:
        _timestamp(obligation["cancelled_at"], "cancelled_at")
    body = validate_body(obligation["body"])
    if digest(body) != obligation["digest"]:
        raise ValueError("Obligation digest does not match its body.")
    return json.loads(canonical(obligation))


def effective_offline_grace(body: dict, local_ceiling_seconds: int) -> int:
    """Return the offline grace the robot enforces: the obligation's value, capped locally."""
    _integer(local_ceiling_seconds, 1, MAX_OFFLINE_GRACE_SECONDS, "local offline grace ceiling")
    return min(validate_body(body)["offline_grace_seconds"], local_ceiling_seconds)


# --- Driver parameter schema: a closed JSON Schema subset -------------------------------

SCHEMA_ROOT_KEYS = ("type", "properties", "required", "additionalProperties", "bagel")
PROPERTY_KEYWORDS = {
    "number": ("type", "minimum", "maximum"),
    "integer": ("type", "minimum", "maximum"),
    "string": ("type", "enum", "maxLength"),
    "boolean": ("type",),
}


def _reject_constant(token: str) -> float:
    raise ValueError(f"Parameter schema contains a non-finite number ({token}).")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Parameter schema contains a duplicate key.")
        result[key] = value
    return result


def _property(name: str, spec: object) -> None:
    if (
        not isinstance(spec, dict)
        or not isinstance(spec.get("type"), str)
        or spec["type"] not in PROPERTY_KEYWORDS
    ):
        raise ValueError(f"Property {name} must declare type number, integer, string or boolean.")
    allowed = PROPERTY_KEYWORDS[spec["type"]]
    if set(spec) - set(allowed):
        raise ValueError(f"Property {name} uses an unsupported keyword.")
    for key in ("minimum", "maximum"):
        if key in spec and not _number(spec[key]):
            raise ValueError(f"Property {name} {key} must be a finite number.")
    if "minimum" in spec and "maximum" in spec and spec["minimum"] > spec["maximum"]:
        raise ValueError(f"Property {name} has minimum above maximum.")
    if "maxLength" in spec:
        _integer(spec["maxLength"], 1, MAX_STRING, f"{name} maxLength")
    if "enum" in spec:
        choices = spec["enum"]
        if (
            not isinstance(choices, list)
            or not 1 <= len(choices) <= MAX_ENUM
            or any(not isinstance(c, str) or len(c) > MAX_STRING for c in choices)
        ):
            raise ValueError(f"Property {name} enum must list 1-{MAX_ENUM} short strings.")


def _depth(value: object, level: int = 0) -> int:
    """Return nesting depth, stopping early once it exceeds the bound."""
    if level > MAX_SCHEMA_DEPTH or not isinstance(value, dict | list):
        return level
    children = value.values() if isinstance(value, dict) else value
    return max((_depth(child, level + 1) for child in children), default=level + 1)


def load_param_schema(data: bytes) -> dict:
    """Parse and validate a driver's parameter schema from at most 64 KiB of bytes.

    Only a closed subset of JSON Schema is accepted: an object root with
    ``properties``, ``required`` and ``additionalProperties: false``, plus per-property
    ``type``, ``minimum``, ``maximum``, ``enum`` and ``maxLength``, and a top-level
    ``bagel: {"sut_port": 1..65535}``. ``$ref``, ``$id``, ``$schema``, formats and
    every other keyword are refused, so nothing is ever resolved, locally or remotely.
    """
    if not isinstance(data, bytes | bytearray) or len(data) > MAX_PARAM_SCHEMA_BYTES:
        raise ValueError(f"Parameter schema must be at most {MAX_PARAM_SCHEMA_BYTES} bytes.")
    try:
        schema = json.loads(
            bytes(data).decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except UnicodeDecodeError:
        raise ValueError("Parameter schema must be UTF-8 JSON.") from None
    except json.JSONDecodeError:
        raise ValueError("Parameter schema must be valid JSON.") from None
    except RecursionError:
        raise ValueError("Parameter schema is nested too deeply.") from None
    if _depth(schema) > MAX_SCHEMA_DEPTH:
        raise ValueError("Parameter schema is nested too deeply.")
    _keys(schema, SCHEMA_ROOT_KEYS, (), "parameter schema")
    if schema["type"] != "object" or schema["additionalProperties"] is not False:
        raise ValueError("Parameter schema must be a closed object (additionalProperties: false).")
    properties = schema["properties"]
    if not isinstance(properties, dict) or len(properties) > MAX_PARAMS:
        raise ValueError(f"Parameter schema must declare at most {MAX_PARAMS} properties.")
    for name, spec in properties.items():
        _name(name, "Parameter")
        _property(name, spec)
    required = schema["required"]
    if (
        not isinstance(required, list)
        or len(set(required)) != len(required)
        or any(not isinstance(r, str) or r not in properties for r in required)
    ):
        raise ValueError("required must list distinct declared properties.")
    bagel = _keys(schema["bagel"], ("sut_port",), (), "parameter schema bagel block")
    _integer(bagel["sut_port"], 1, 65535, "sut_port")
    return schema


def check_driver_schema(body: dict, schema: dict) -> None:
    """Bind a loaded driver schema to an obligation body: digest first, then its params."""
    body = validate_body(body)
    if digest(schema) != body["param_schema_digest"]:
        raise ValueError("Driver parameter schema does not match param_schema_digest.")
    validate_params(schema, body["params"])


def _param_type_ok(kind: str, value: object) -> bool:
    if kind == "boolean":
        return type(value) is bool
    if kind == "integer":
        return type(value) is int
    if kind == "number":
        return type(value) in (int, float)
    return isinstance(value, str)


def validate_params(schema: dict, params: dict) -> None:
    """Check flat parameters against a schema returned by `load_param_schema`."""
    _params(params)
    properties = schema["properties"]
    if set(params) - set(properties):
        raise ValueError("Parameters include names the driver schema does not declare.")
    if set(schema["required"]) - set(params):
        raise ValueError("Parameters omit a property the driver schema requires.")
    for name, value in params.items():
        spec = properties[name]
        if not _param_type_ok(spec["type"], value):
            raise ValueError(f"Parameter {name} must be of type {spec['type']}.")
        if "minimum" in spec and value < spec["minimum"]:
            raise ValueError(f"Parameter {name} is below its minimum.")
        if "maximum" in spec and value > spec["maximum"]:
            raise ValueError(f"Parameter {name} is above its maximum.")
        if "maxLength" in spec and len(value) > spec["maxLength"]:
            raise ValueError(f"Parameter {name} is longer than its maxLength.")
        if "enum" in spec and value not in spec["enum"]:
            raise ValueError(f"Parameter {name} is not an allowed value.")
