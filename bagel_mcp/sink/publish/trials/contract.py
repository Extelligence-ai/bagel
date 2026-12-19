"""Robot-side validator for ``fleet.obligation.trial.v1`` (the fleet service's trial contract).

A trial obligation is finite work the fleet service asks one installation to do
once. It arrives beside the effective desired-state document but is stored and
validated apart from it: nothing here can be produced by editing a profile.

The obligation rules below mirror the fleet service's published validator field
for field, and the tests pin its published fixture vectors byte for byte
(``test/sink/publish/trials/obligation_trial_v1.json``, with its source and
sha256 recorded beside it). Canonical JSON and the digest are the shared fleet
encoding from ``delivery/contract.py``.

This module is pure validation. It runs nothing, opens no network connection and
touches no container engine. Robot-side *policy* (sim only, local ceilings,
approved registries, isolation profile, capture exclusion) is enforced by the
executor, not here, so no caller may rely on this validator alone for it.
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
    "FIELDS",
    "LIMITS",
    "MAX_PARAM_SCHEMA_BYTES",
    "RUNTIME_CLASSES",
    "approval_binding",
    "approval_digest",
    "canonical",
    "check_driver_schema",
    "check_local_params",
    "digest",
    "effective_offline_grace",
    "load_param_schema",
    "obligation_digest",
    "validate_bound",
    "validate_obligation",
    "validate_params",
]

BODY_SCHEMA = "fleet.obligation.trial.v1"
DEFAULT_OFFLINE_GRACE_SECONDS = 120
MAX_OFFLINE_GRACE_SECONDS = 3600
MAX_PARAM_SCHEMA_BYTES = 64 * 1024
MAX_SCHEMA_DEPTH = 8

TARGET_ID = re.compile(r"trl_[0-9a-f]{32}")
INSTALLATION_ID = re.compile(r"ins_[0-9a-f]{32}")
SHA256_REF = re.compile(r"sha256:[0-9a-f]{64}")
# OCI distribution reference grammar: optional registry host[:port]/, then path components
# joined by single "/", then a digest. Identical to the published JSON Schema pattern.
_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_HOST = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
IMAGE = re.compile(
    rf"^(?=.{{1,255}}@)(?:{_HOST}/)?{_COMPONENT}(?:/{_COMPONENT})*@sha256:[0-9a-f]{{64}}$"
)
PARAM_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
TIMESTAMP = re.compile(  # ASCII digits only
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}\+00:00"
)
# candidate -> runsc, operator -> runc (the robot-side mapping). Bound into the approval.
RUNTIME_CLASSES = {"candidate": "runsc", "operator": "runc"}
ORIGINS = ("sim",)  # hardware trials need their own design and approval
LIMITS = {
    "wall_seconds": (1, 86400),
    "memory_bytes": (1 << 20, 1 << 40),
    "cpus": (1, 256),
    "pids": (1, 65536),
    "tmpfs_bytes": (0, 1 << 34),
    "output_files": (0, 100000),
    "output_file_bytes": (0, 1 << 40),
    "output_total_bytes": (0, 1 << 40),
}
FIELDS = (
    "schema",
    "target_id",
    "attempt",
    "installation_id",
    "credential_generation",
    "revision",
    "origin",
    "runtime_class",
    "isolation_profile_digest",
    "capture_compatible",
    "driver_image",
    "software_image",
    "param_schema_digest",
    "params",
    "envelope",
    "limits",
    "offline_grace_seconds",
    "expires_at",
    "approval_digest",
    "cancel",
)
MAX_PARAMS, MAX_ENUM, MAX_STRING = 64, 64, 256
SAFE_INT = 2**53 - 1  # exact in IEEE-754 doubles; also the bound for revision
APPROVAL_SCHEMA = "fleet.approval.trial.v1"
# What a human approval covers. Per-attempt fields (target_id, attempt, revision,
# credential_generation, cancel, expires_at, offline_grace_seconds) and approval_digest
# itself are not bound; everything that decides what runs, where and how isolated is.
APPROVAL_FIELDS = (
    "installation_id",
    "origin",
    "runtime_class",
    "isolation_profile_digest",
    "capture_compatible",
    "driver_image",
    "software_image",
    "param_schema_digest",
    "limits",
)
# ASCII only, so it escapes identically in every language.
TENANT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
# Robot-local policy for params, on top of the published schema. Params reach only the
# driver, as one ASCII-escaped JSON environment variable (no shell). Linux refuses a
# single environment string over 128 KiB (E2BIG), so the encoded form is capped well
# below that; and R7 identity names are refused again here as defence in depth.
MAX_ENCODED_PARAMS = 64 * 1024
R7_NAME_PARTS = frozenset(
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


def _keys(value: object, required: tuple[str, ...], optional: tuple[str, ...], what: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{what} must be an object.")
    if set(value) - set(required) - set(optional) or set(required) - set(value):
        raise ValueError(f"Unsupported or missing fields in {what}.")
    return value


def _integer(value: object, minimum: int, maximum: int, name: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}.")
    return value


def _number(value: object) -> bool:
    """Return whether every implementation writes ``value`` identically in canonical JSON.

    An integer within +-(2^53 - 1), or a non-integral float whose shortest form has no
    exponent (1e-4 <= |x| < 1e16).
    """
    if type(value) is int:
        return -SAFE_INT <= value <= SAFE_INT
    return (
        type(value) is float
        and math.isfinite(value)
        and not value.is_integer()
        and "e" not in repr(value)
        and "E" not in repr(value)
    )


_REFUSED_CHARACTERS = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff\U00010000-\U0010ffff]")


def _printable(text: str) -> bool:
    """No C0/C1 controls or DEL, and Basic Multilingual Plane only (no surrogates)."""
    return _REFUSED_CHARACTERS.search(text) is None


def _scalar(value: object, name: str) -> None:
    if isinstance(value, bool) or _number(value):
        return
    if isinstance(value, str) and len(value) <= MAX_STRING and _printable(value):
        return
    raise ValueError(
        f"{name} must be a canonical number, a boolean or a short string"
        " without control characters."
    )


def _match(value: object, pattern: re.Pattern, name: str) -> None:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"{name} is malformed.")


def _name(value: object, what: str) -> str:
    _match(value, PARAM_NAME, what + " name")
    return value


def _params(value: object) -> dict:
    if not isinstance(value, dict) or len(value) > MAX_PARAMS:
        raise ValueError(f"params must be an object of at most {MAX_PARAMS} entries.")
    for key, item in value.items():
        _name(key, "A parameter")
        _scalar(item, f"params.{key}")
    return value


def _envelope(value: object) -> None:
    if value is None:
        return
    if not isinstance(value, dict) or not value or len(value) > MAX_PARAMS:
        raise ValueError("envelope must be null or an object of 1 to 64 parameter ranges.")
    for key, rule in value.items():
        _name(key, "An envelope parameter")
        if isinstance(rule, dict) and set(rule) == {"min", "max"}:
            low, high = rule["min"], rule["max"]
            if not (_number(low) and _number(high)) or low > high:
                raise ValueError(f"envelope.{key} needs canonical numbers with min <= max.")
        elif isinstance(rule, dict) and set(rule) == {"enum"}:
            if not isinstance(rule["enum"], list) or not 0 < len(rule["enum"]) <= MAX_ENUM:
                raise ValueError(f"envelope.{key}.enum must list 1 to {MAX_ENUM} values.")
            for item in rule["enum"]:
                _scalar(item, f"envelope.{key}.enum")
            if len({canonical(v) for v in rule["enum"]}) != len(rule["enum"]):
                raise ValueError(f"envelope.{key}.enum has duplicates.")
        else:
            raise ValueError(f"envelope.{key} is either {{min, max}} or {{enum}}.")


def _inside(params: dict, envelope: dict) -> None:
    """Every parameter has a range in the envelope and lies inside it (exact types)."""
    for key, item in params.items():
        rule = envelope.get(key)
        if rule is None:
            raise ValueError(f"params.{key} is outside the approved envelope.")
        if "enum" in rule:
            if not any(type(item) is type(v) and item == v for v in rule["enum"]):
                raise ValueError(f"params.{key} is not one of the approved values.")
        elif isinstance(item, bool) or not _number(item) or not rule["min"] <= item <= rule["max"]:
            raise ValueError(f"params.{key} is outside the approved range.")


def validate_obligation(body: dict) -> dict:  # noqa: C901 -- one closed schema
    """Validate exactly one ``fleet.obligation.trial.v1`` obligation; return a canonical copy.

    ``approval_digest`` is checked for shape. The fleet service binds it over the
    approved fields (including ``runtime_class``, ``isolation_profile_digest`` and
    ``capture_compatible``) and fences the claim on it.
    """
    if not isinstance(body, dict) or set(body) != set(FIELDS):
        raise ValueError("An obligation has exactly the documented fields.")
    if body["schema"] != BODY_SCHEMA:
        raise ValueError("Unsupported obligation schema.")
    _match(body["target_id"], TARGET_ID, "target_id")
    _integer(body["attempt"], 1, 1000, "attempt")
    _match(body["installation_id"], INSTALLATION_ID, "installation_id")
    _integer(body["credential_generation"], 1, 2**31 - 1, "credential_generation")
    _integer(body["revision"], 1, SAFE_INT, "revision")
    if body["origin"] not in ORIGINS:
        raise ValueError("origin must be sim.")
    if not isinstance(body["runtime_class"], str) or body["runtime_class"] not in RUNTIME_CLASSES:
        raise ValueError("runtime_class must be candidate or operator.")
    for name in ("isolation_profile_digest", "param_schema_digest", "approval_digest"):
        _match(body[name], SHA256_REF, name)
    for name in ("capture_compatible", "cancel"):
        if type(body[name]) is not bool:
            raise ValueError(f"{name} must be true or false; there is no default.")
    for name in ("driver_image", "software_image"):
        _match(body[name], IMAGE, name + " (an image pinned by @sha256)")
    _params(body["params"])
    _envelope(body["envelope"])
    if body["envelope"] is not None:
        _inside(body["params"], body["envelope"])
    limits = _keys(body["limits"], tuple(LIMITS), (), "limits")
    for name, (low, high) in LIMITS.items():
        _integer(limits[name], low, high, f"limits.{name}")
    _integer(body["offline_grace_seconds"], 0, MAX_OFFLINE_GRACE_SECONDS, "offline_grace_seconds")
    _match(body["expires_at"], TIMESTAMP, "expires_at (UTC, six fractional digits, +00:00)")
    try:
        datetime.fromisoformat(body["expires_at"])
    except ValueError:
        raise ValueError("expires_at is not a real date and time.") from None
    return json.loads(canonical(body))


def approval_binding(body: dict, tenant_id: str) -> dict:
    """Return the approval record a robot recomputes.

    It holds the bound obligation fields, the robot's tenant, and what was approved:
    the envelope when there is one, otherwise the exact params.
    """
    _match(tenant_id, TENANT_ID, "tenant_id")
    approved = (
        {"envelope": body["envelope"]}
        if body["envelope"] is not None
        else {"params": body["params"]}
    )
    return {
        "schema": APPROVAL_SCHEMA,
        "tenant_id": tenant_id,
        "approved": approved,
        **{name: body[name] for name in APPROVAL_FIELDS},
    }


def approval_digest(body: dict, tenant_id: str) -> str:
    """Return "sha256:" + the SHA-256 hex of the canonical approval binding.

    The body is fully validated first; its own approval_digest is not bound, so it may
    be a placeholder. This proves the obligation is exactly what the binding describes,
    not that a person approved it: authenticity comes from the obligation arriving over
    the robot's verified mTLS channel, and the fleet service creates obligations only
    from a stored human approval with that digest.
    """
    validate_obligation({**body, "approval_digest": "sha256:" + "0" * 64})
    return "sha256:" + digest(approval_binding(body, tenant_id))


def validate_bound(body: dict, tenant_id: str) -> dict:
    """Validate the obligation and check its approval_digest for this robot's tenant.

    ``tenant_id`` must come from the robot's own enrolled identity, never from the
    obligation: the ``tenant`` of ``identity.load_identity(FLEET_IDENTITY_DIRECTORY)``,
    which is the tenant in the client certificate's ``{tenant}/{robot}`` CN. A mismatch
    means the obligation is not what was approved for this tenant: re-approval is required.
    """
    canonical_body = validate_obligation(body)
    if body["approval_digest"] != approval_digest(body, tenant_id):
        raise ValueError(
            "approval_digest does not match the binding of these fields: they are not what was"
            " approved; re-approval is required."
        )
    return canonical_body


def encoded_params(params: dict) -> str:
    """Return the exact environment value the driver receives (canonical, ASCII-escaped)."""
    return canonical(params)


def check_local_params(params: dict) -> None:
    """Robot-local policy for params, refused with a clear error before any container.

    - ``params_too_large``: the encoded value must fit ``MAX_ENCODED_PARAMS`` bytes.
    - R7: parameter names must not carry experiment, candidate, split or scenario
      identity (they would reach driver outputs and uploads).
    """
    _params(params)
    for key in params:
        if set(key.split("_")) & R7_NAME_PARTS:
            raise ValueError(
                f"params.{key}: names must not carry experiment, candidate, split or scenario"
                " identity."
            )
    size = len(encoded_params(params).encode())
    if size > MAX_ENCODED_PARAMS:
        raise ValueError(
            f"params_too_large: encoded params are {size} bytes; at most {MAX_ENCODED_PARAMS}."
        )


def obligation_digest(body: dict) -> str:
    """Return the SHA-256 hex digest of the obligation's canonical form."""
    return digest(validate_obligation(body))


def effective_offline_grace(body: dict, local_ceiling_seconds: int) -> int:
    """Return the offline grace the robot enforces: the obligation's value, capped locally."""
    _integer(local_ceiling_seconds, 1, MAX_OFFLINE_GRACE_SECONDS, "local offline grace ceiling")
    return min(validate_obligation(body)["offline_grace_seconds"], local_ceiling_seconds)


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
    # Validate every entry's type before building a set: unhashable entries must be
    # refused, not raise TypeError.
    if (
        not isinstance(required, list)
        or any(not isinstance(r, str) or r not in properties for r in required)
        or len(set(required)) != len(required)
    ):
        raise ValueError("required must list distinct declared properties.")
    bagel = _keys(schema["bagel"], ("sut_port",), (), "parameter schema bagel block")
    _integer(bagel["sut_port"], 1, 65535, "sut_port")
    return schema


def check_driver_schema(body: dict, schema: dict) -> None:
    """Bind a loaded driver schema to an obligation body: digest first, then its params."""
    body = validate_obligation(body)
    if "sha256:" + digest(schema) != body["param_schema_digest"]:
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
