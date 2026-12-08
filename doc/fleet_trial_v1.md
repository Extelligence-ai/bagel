# Trial obligations (`fleet.obligation.trial.v1`): contract

Status: **contract and validator only.** Nothing in Bagel executes a trial yet. The
fixture vectors in `test/sink/publish/trials/` are **provisional** until the fleet
service publishes its own. Those will then replace Bagel's vectors, and the tests must
pass against them byte for byte.

## What an obligation is

Desired state says how a robot should be configured. A trial obligation says
something one installation should do **once**: run a pinned simulation driver against
a pinned software build, with bounded parameters and limits.

- Obligations arrive beside the effective desired-state document, from the same fleet
  service channel. They are stored and validated apart from it.
- Editing a profile or a robot's configuration can never create or start one.
- The fleet service creates an obligation only from a human approval binding.
- The fleet service owns the schema. This module is Bagel's robot-side validator for it.

## Shape

The delivered obligation is a closed object. Unknown or missing fields are rejected.

| Field | Rule |
|---|---|
| `target_id` | `trl_` followed by 32 lowercase hex characters, checked with `fullmatch`. Capture (`tgt_`) and application ids are refused. |
| `attempt`, `revision`, `credential_generation` | Integers ≥ 1. A retry is a new attempt issued by the fleet service. |
| `installation_id` | The enrolled installation's id. |
| `kind` | `"trial"` |
| `origin` | `"sim"` or `"real"`. The fleet service sets it. This validator accepts both as a schema mirror; the **executor** refuses anything except `sim` in the first slice, so no caller may rely on `validate_obligation` alone for that gate. |
| `body` | A `fleet.obligation.trial.v1` body (below). |
| `digest` | SHA-256 of the body's canonical JSON. It must match. |
| `approval_digest` | The SHA-256 of the approval binding, which covers the body (including the three binding fields) and server-side approval fields. The robot checks its shape now; robot-side recomputation lands with the fleet service's published binding formula and vectors. The fleet service fences claims on it. |
| `expires_at`, optional `cancelled_at` | ISO-8601 with an explicit timezone. |

The body is also closed:

| Field | Rule |
|---|---|
| `schema` | `"fleet.obligation.trial.v1"` |
| `driver_image`, `software_image` | Image references pinned with `@sha256:<64 hex>`, with no embedded credentials. |
| `param_schema_digest` | SHA-256 of the driver's canonical parameter schema (below). |
| `params` | A flat object of at most 64 entries. Names are lower_snake_case. Values are finite numbers, booleans or printable-ASCII strings of at most 128 characters. |
| `envelope` (envelope approvals) | Bounds exactly the supplied params: `{"minimum", "maximum"}` for numbers, or `{"enum": [...]}`. Each param must lie inside its bound, and the type must match exactly. |
| `limits` | Exactly `wall_seconds`, `memory_bytes`, `cpu_millis`, `pids`, `output_files`, `output_file_bytes` and `output_total_bytes`, each a bounded integer. |
| `offline_grace_seconds` | An integer from 1 to 3600. The fleet service's default is 120. The robot enforces the smaller of this value and its local ceiling. |
| `runtime_class` | Required: `"candidate"` (the software under test runs under gVisor `runsc`) or `"operator"` (`runc`). Bound into the approval digest. |
| `isolation_profile_digest` | Required: `sha256:` followed by 64 lowercase hex characters. The digest of the isolation profile the robot must run under. Bound into the approval digest. |
| `capture_compatible` | Required boolean with **no default**: an absent field is refused, because a digested body must not depend on a server default. Bound into the approval digest. |

The body has no fields for commands, entrypoints, environment, mounts, paths, URLs, SQL
or credentials, so it cannot express them. Parameter and envelope names must not
carry experiment, candidate, split or scenario identity. That identity stays on the host side.

Canonical JSON and the digest are the existing fleet encoding: sorted keys, compact
separators, ASCII escapes, and non-finite numbers rejected. They are shared with
`bagel.capture.v1` (`bagel_mcp/sink/publish/delivery/contract.py`).

## Driver parameter schema

A driver image declares its parameters in `/bagel/trial-params.schema.json`. The file is
read with a hard cap of 64 KiB and accepted only as a closed JSON Schema subset:

- the root has exactly `type: "object"`, `properties`, `required`,
  `additionalProperties: false`, and `bagel: {"sut_port": 1..65535}`;
- each property has a `type` of `number`, `integer`, `string` or `boolean`. Numbers may
  add `minimum`/`maximum`. Strings may add `enum`/`maxLength`;
- `$ref`, `$id`, `$schema`, `$defs`, `format`, `pattern`, nested objects and arrays,
  duplicate keys, non-finite numbers and nesting deeper than 8 levels are all refused. **Nothing is resolved, locally or
  remotely.**

The canonical digest of the accepted schema must equal the body's
`param_schema_digest`, and the body's `params` must satisfy it.

## Module

`bagel_mcp.sink.publish.trials.contract`: `validate_obligation`, `validate_body`,
`load_param_schema`, `check_driver_schema`, `validate_params` and
`effective_offline_grace`. It is pure validation, with no process, network, container
or filesystem effects. A test enforces this through the module's imports.
