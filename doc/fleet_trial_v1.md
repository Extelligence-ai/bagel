# Trial obligations (`fleet.obligation.trial.v1`): contract

Status: **contract and validator only.** Nothing in Bagel executes a trial in this
change. The tests pin the fleet service's published fixture vectors and JSON Schema as
merged on its main branch (PR #750, commit `f3b9dcda`; files
`fleet/tests/fixtures/obligation_trial_v1.json` and
`docs/fleet/obligation-trial-v1.schema.json`), copied byte for byte into
`test/sink/publish/trials/` and pinned by sha256. Any difference is a contract change.

## What an obligation is

Desired state says how a robot should be configured. A trial obligation says
something one installation should do **once**: run a pinned simulation driver against
a pinned software build, with bounded parameters and limits.

- Obligations arrive beside the effective desired-state document, from the same fleet
  service channel. They are stored and validated apart from it.
- Editing a profile or a robot's configuration can never create or start one.
- The fleet service creates an obligation only from a human approval binding.
- The fleet service owns the schema. This module is Bagel's robot-side validator for it,
  and mirrors the published validator field for field.

## Shape

An obligation is one closed object with exactly these fields. Unknown or missing fields
are refused, including experiment, candidate, split or scenario names.

| Field | Rule |
|---|---|
| `schema` | `"fleet.obligation.trial.v1"` |
| `target_id` | `trl_` followed by 32 lowercase hex characters (`fullmatch`). Capture and application ids are refused. |
| `attempt` | Integer 1–1000. A retry is a new attempt issued by the fleet service. |
| `installation_id` | `ins_` followed by 32 lowercase hex characters. |
| `credential_generation`, `revision` | Integers ≥ 1. |
| `origin` | `"sim"` only. Hardware trials need their own design and approval. |
| `runtime_class` | `"candidate"` (the software under test runs under gVisor `runsc`) or `"operator"` (`runc`). Bound into the approval. |
| `isolation_profile_digest` | `sha256:` + 64 lowercase hex: the isolation profile the robot must run under. Bound into the approval. |
| `capture_compatible` | Required boolean with **no default**; absent is refused, because a digested body must not depend on a server default. Bound into the approval. |
| `driver_image`, `software_image` | Image references pinned with `@sha256:<64 hex>`. |
| `param_schema_digest` | `sha256:` + the canonical digest of the driver's parameter schema (below). |
| `params` | A flat object of at most 64 entries. Names are lower_snake_case. Values are finite numbers, booleans or strings of at most 256 characters without control characters. |
| `envelope` | `null` (exact parameters approved) or an object of `{"min", "max"}` / `{"enum": [...]}` ranges. Every parameter must have a range and lie inside it, with exact types. |
| `limits` | Exactly `wall_seconds`, `memory_bytes`, `cpus`, `pids`, `tmpfs_bytes`, `output_files`, `output_file_bytes` and `output_total_bytes`, each a bounded integer. |
| `offline_grace_seconds` | Integer 0–3600 (fleet default 120). The robot enforces the smaller of this and its local ceiling. |
| `expires_at` | UTC timestamp with six fractional digits and `+00:00`. |
| `approval_digest` | `sha256:` + 64 hex, **recomputed by the robot** (below). The fleet service also fences the claim on it. |
| `cancel` | Boolean. |

The obligation's digest is the SHA-256 of its canonical JSON (sorted keys, compact
separators, ASCII escapes, non-finite numbers rejected), the encoding shared with
`bagel.capture.v1` (`bagel_mcp/sink/publish/delivery/contract.py`).

### Approval digest

`validate_bound(body, tenant_id)` recomputes the approval digest: `sha256:` plus the
SHA-256 hex of the canonical JSON of

```
{"schema": "fleet.approval.trial.v1", "tenant_id": <tenant>,
 "approved": {"envelope": envelope} if envelope is not null else {"params": params},
 installation_id, origin, runtime_class, isolation_profile_digest, capture_compatible,
 driver_image, software_image, param_schema_digest, limits}
```

Per-attempt fields (`target_id`, `attempt`, `revision`, `credential_generation`,
`cancel`, `expires_at`, `offline_grace_seconds`) and `approval_digest` itself are not
bound, so one envelope approval covers many trials. A mismatch means re-approval is
required. The digest proves the obligation is exactly what the binding describes, not
that a person approved it; authenticity comes from the robot's verified mTLS channel
and the fleet service creating obligations only from stored human approvals. `tenant_id` comes from the robot's **own enrolled identity**, never from the
obligation: the `tenant` of `identity.load_identity(FLEET_IDENTITY_DIRECTORY)`, which is
the tenant in the client certificate's `{tenant}/{robot}` CN.

Canonical numbers are integers within ±(2^53 − 1) or non-integral decimals written
without an exponent, so every implementation produces the same bytes.

### Robot-local parameter policy

Parameters reach only the driver, as one ASCII-escaped JSON environment variable with
no shell. NUL and control characters are already refused by the schema, and everything
else arrives as `\uXXXX` escapes. On top of the schema, `check_local_params` refuses:

- `params_too_large`: an encoded value over 64 KiB. Linux refuses a single environment
  string over 128 KiB (E2BIG).
- parameter names carrying experiment, candidate, split or scenario identity (R7, defence
  in depth): such names would reach driver outputs and uploads.

The validator is a schema mirror. Robot-side **policy** — sim only, local limit
ceilings, approved registries, the isolation profile and capture exclusion — is
enforced by the executor, so no caller may rely on `validate_obligation` alone.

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

`sha256:` plus the canonical digest of the accepted schema must equal the obligation's
`param_schema_digest`, and its `params` must satisfy it.

## Module

`bagel_mcp.sink.publish.trials.contract`: `validate_obligation`, `validate_bound`,
`approval_binding`, `approval_digest`, `check_local_params`, `obligation_digest`,
`load_param_schema`, `check_driver_schema`, `validate_params` and
`effective_offline_grace`. It is pure validation, with no process, network, container
or filesystem effects. A test enforces this through the module's imports.
