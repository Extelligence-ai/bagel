# Trial obligations (`fleet.obligation.trial.v1`): contract

Status: **contract, validator and isolated executor.** No trial is admitted from the
fleet service yet (the claim path is a separate change). The tests pin the fleet
service's published fixture vectors and JSON Schema as merged on its main branch (PR
#750, commit `f3b9dcda`; files `fleet/tests/fixtures/obligation_trial_v1.json` and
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
obligation: the `tenant` of the identity directory the worker was given (`--identity`,
mounted at `/identity` in the shipped worker), cross-checked against the client
certificate's `{tenant}/{robot}` CN; a mismatch is refused.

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

## Isolated execution (application worker, opt-in)

The executor lives in the application worker and starts only when the worker's
read-only configuration has `"trials": {"enabled": true, ...}`. Its profile is the
operator's ceiling: approved driver and software registries, one pinned runtime per
role, a scratch filesystem, the capture state directory and limit ceilings. No
obligation can widen any of these. In this release the executor is driven by its
caller. Admission through the fleet claim is a later change, and no cloud call is
made here.

Each attempt runs the software under test (SUT) and the driver as two containers on
their own network. Trials run **detached**: each worker loop pass advances an attempt
by one bounded step. Image pulls, container removal and output collection run in the
background with deadlines.

**Application delivery always wins.** Before an application install or rollback takes
effect, the worker preempts any in-flight trial: its containers are force-removed at
once and its outputs are still collected. Nothing about trials holds application jobs.
A recovery problem, such as a container that cannot be removed, blocks only new
trials.

| Property | How it is enforced |
|---|---|
| Pinned runtime per role | `runtime_class: candidate` runs the SUT under gVisor `runsc`. `operator` runs it under `runc`, and only if the profile opts in (`runtimes.operator_sut`). The driver runs under the profile's pinned runtime. Each runtime must be installed in the engine, its configured path must name that binary, and runsc may carry only `--platform=` (debug, strace and debug-log flags are refused: they would undo the log bound). There is no list and no fallback. |
| Isolation profile digest | The robot digests its runtime names and arguments, the overhead formula, and the fixed container and network profile. It must equal the obligation's `isolation_profile_digest`. Host-specific facts (the runtime binary's path, the CPU count) are checked locally and recorded, but kept out of the digest, so one approval covers robots of any size. |
| Separate, non-root users | The driver and the SUT run as two different fixed uids from a dedicated high range (default 2147400000 and +1; 65532 `nonroot` and 65534 `nobody` are refused), neither of them Bagel's or the worker's. `--read-only`, all capabilities dropped, SecurityOpt exactly `no-new-privileges`, masked and read-only system paths, private cgroup and IPC namespaces, no extra groups, the default cgroup parent. |
| Bounded resources | Guest PIDs held by `RLIMIT_NPROC`, plus cgroup PID and memory limits that add the runtime's own overhead (below). CPU, a size-limited `/tmp`, a fixed `/dev/shm`. `--log-driver none`. |
| No egress | A per-attempt `--internal` network with IPv6 off and `inhibit_ipv4`, so the host bridge has no gateway address. DNS points at an address nothing listens on. The driver reaches the SUT through a fixed `sut` hosts entry, on the port the driver schema declares. After start the network must hold exactly the attempt's running containers. |
| Nothing from the worker | No identity, state, Docker socket, configuration or environment. The driver's only mount is its scratch directory at `/out`. The SUT has no host mounts. Images that declare `VOLUME` are refused. |
| Scratch | A dedicated, loop-mounted, fixed-size ext4 image at `scratch_host_path`. A containerized worker proves this mapping by inspecting itself. Scratch must not share a filesystem with worker state or identity. |
| Capture exclusion (fails closed) | A trial starts only if the capture supervisor's state (`capture_state_directory`) shows no capture running **or being activated**, at admission, again just before start, and **on every tick while the trial runs**: a capture that starts under a trial stops it as `capture_active`. The journal must exist (an empty or auto-created directory is unknown, never idle), and a containerized worker must show by self-inspection that the directory is a read-only mount. Skipped only when both the obligation and the profile set `capture_compatible`, or when the operator declares `capture_installed: false`. |

Before every start, the worker checks the engine's own `inspect` output for both
containers against this profile, field by field, together with the network's options
and members. Any difference refuses the attempt. An engine older than Docker 27.1, one
without seccomp, or one without the pinned runtime is refused outright.

### PID and memory ceiling

An obligation's `pids` and `memory_bytes` are the **guest** budget. The guest is held
to `pids` by `RLIMIT_NPROC`, so a fork storm gets `EAGAIN` inside the sandbox. The
container's cgroup limits add the runtime's own needs:

| Runtime | PID overhead | Memory overhead | Why |
|---|---|---|---|
| `runsc` | 64 + 4 × engine CPUs + 2 × guest `pids` (default formula) | 128 MiB | gVisor's sentry, gofer and systrap stubs run as host tasks charged to the container's cgroup. Without headroom, a guest storm starves the sentry and the whole sandbox exits with a bare exit code. |
| `runc` | 0 | 0 | Guest processes are the only processes in the cgroup. |

Operators may override the overhead (`runtime_pid_overhead`,
`runtime_memory_overhead`). The overhead is part of the isolation profile digest. CI
proves, under runsc on amd64 and arm64, that 32 concurrent processes fit a 64-process
budget, that a 2000-process storm in either container is refused inside its sandbox
(gVisor enforces `RLIMIT_NPROC`; the guest gets `EAGAIN` and the sandbox survives), and
that a container that does reach its host ceiling is reported as `pids_exceeded`.

### Exit classes

The executor reads **both** containers and the cgroup `pids.events` and
`memory.events` counters, which it watches while the containers run.

| Class | Meaning |
|---|---|
| `ok` | The driver exited 0. |
| `driver_error` | The driver exited non-zero. |
| `sut_exited` | The software under test exited first. When both containers have exited by the time the worker looks, the earlier `State.FinishedAt` decides (a driver that finished first gives `ok` or `driver_error`); on a tie or an unusable timestamp the result is `sut_exited` with `exit_order_ambiguous: true`. |
| `pids_exceeded` | A container hit its host PID ceiling (cgroup `pids.events`). A fork refused inside the guest budget is the program's own business: it sees `EAGAIN` and carries on. |
| `oom` | A container was OOM-killed (cgroup `memory.events` or the engine's flag). |
| `timeout` | The wall-clock limit was reached. A detached timer kills the containers at the deadline, independent of the worker's tick. It stays armed until removal of the containers is confirmed. It counts only the time left until the deadline recorded before the containers were
started, so a slow start never extends the limit. When it fires it records which
containers had already exited by themselves (each look bounded to 2 s, then it kills); if one had, that exit ended the trial and decides the class (even when the next tick comes later), otherwise the class is `timeout`. The tick reads the timer's record once and decides every
branch from that value. If the timer saw an exit that the tick's earlier inspect did
not, the tick decides on its next pass, from fresh state, but only once: a container
removed from outside never reappears, and the step-based deadline check still decides.
After a `removal_failed` end with a live container the timer stays armed, so the
survivor still gets its deadline kill; any other end disarms it. The timer's own observation decides, never a wall-clock comparison, so a clock step cannot change the class. |
| `cancelled`, `preempted` | Stopped on request, or for an application install or rollback. |
| `isolation_violation` | The network changed under the trial. |
| `capture_active` | A capture started (or began activating) while the trial ran; the trial was stopped. |
| `engine_error` | The container engine failed while the trial ran; it was stopped. Ends `interrupted` with `failure` attached, never `cancelled`. |
| `executor_error` | Any other executor failure while the trial ran (for example a journal write). Ends `interrupted` with `failure` attached. |
| `pids_unmonitored` | The container's cgroup could not be watched, so the trial was stopped. |

Watching cgroups needs the host's cgroup tree readable at `host_cgroup_root`. A
containerized worker mounts the host `/sys/fs/cgroup` read-only.

### Collection and recovery

Admission (`submit`) recomputes the approval digest with `validate_bound` for the
tenant of the robot's **own enrolled identity** (`identity.yaml` `tenant`, the
certificate CN tenant) and applies the local params policy (`check_local_params`).

Collection begins only after every container of the attempt has been removed. It
opens files with `O_NOFOLLOW` relative to a directory descriptor, accepts only
regular, single-link files with plain names, copies and hashes each one (completing
short writes), and counts the bytes actually copied against the limits. Its work is
bounded too, not only what it keeps: every entry it visits (kept, refused or
discarded, directories included) counts against `output_files`, every byte it writes
(kept or discarded) counts against `output_total_bytes`, and directories are
streamed rather than listed whole; once the budget is spent the walk stops. The manifest lists files sorted by path, so it is the same for
every collection of the same outputs (filesystem order can differ between a retry
and a recovery re-collection); when the budget truncates a flooded tree, which
entries were kept can still depend on that order, and `truncated` is recorded. The walk is
depth-first and closes each directory descriptor once its entries are processed, so
open descriptors are bounded by the depth limit, not by how many siblings a driver
creates (the collector shares the application worker's descriptor limit). It collects into a fresh directory that is
renamed into place, so a retry or a restart never trips over a half-collected attempt.
After three failed collections the attempt ends `interrupted` with its scratch
retained. The count is journaled before each collection starts, so a collection that
crashes the worker every time also stops at the cap (`collect_attempts_exhausted`),
unless that last collection had already published its artifacts and manifest, in
which case the attempt finishes with them. A collection that finishes after its
attempt ended is discarded (fenced), so evidence never changes after a terminal state.
The commit's writes (rename, ownership stamps, manifest) and the fence share one lock,
and only after them is the commit decided against the fence, under a second lock that
is never held across I/O: a commit is recorded only once its outputs are stamped.
Either the commit is recorded and the attempt finishes with it, or the fence wins and
the collector invalidates its stamps, rolls its writes back and leaves the scratch in
place. A failed stamp fails the collection (retried, then `interrupted`), never
`executed` with unstamped outputs: the real stamper
(`capture_metadata.stamp_outputs`) logs a per-file `OSError` or `ValueError`, leaves
that output unstamped (not uploadable, fail-safe), stamps the rest and returns the
failed paths, and the trials stamper raises on any, so the collection rolls back
every stamp instead of committing. One invariant covers evidence that no result
reports, enforced at the single exit point: when an attempt ends with a result that does
not reference a published manifest as its outputs, `_end()` discards `artifacts/` and
the manifest before journaling the end. The one exception is
`commit_timeout`, which means storage is hung: no I/O on it from the worker's thread.
Its collector rolls its writes back once the fence refuses the commit, and recovery
discards them if the worker dies first. A manifest that is absent or invalid counts as
unpublished; one that cannot be read right now (for example `EIO`) is never treated as
unpublished anywhere: nothing is discarded, the skip is logged, and a later collection
retries the read. For an ending with no files, `_end()` on the worker's tick thread
reads `manifest.json` and, when it discards, walks and removes `artifacts/`; both are
bounded by `output_files`, and both are skipped for `commit_timeout`. This is
acceptable; a change that moves any larger read (or any I/O that can hang, as under
`commit_timeout`) onto that path must take it off the tick instead. If `_end()` itself
skips the discard on an unreadable manifest, it journals `discard_pending` on the
attempt, and the discard is retried once the manifest reads again: by `recover()` at
the next start, and by the tick at most once a minute while no trial is in flight (it
stays owed while the read still fails). Every file on disk is walked and its ownership
record deleted (never re-hashed, so this is cheap on the worker's thread), then the
directory is removed. A missing record already counts as unstamped for the uploader and
the edge query. Recovery applies the same discard to non-terminal attempts without a
readable published manifest, to `commit_timeout` attempts (whose collector may have
written after the end was journaled) and to `discard_pending` attempts; it never re-reads
or touches any other terminal attempt, so a transient read error at startup cannot delete a finished trial's evidence. Re-collecting an already published collection goes
through the same lock and decision; at the collection cap, a published collection gets
one more detached, deadline-bounded collection to (re)stamp it (for journals written
by older executors), never stamping on the worker's thread. A failed re-stamp there is
retried twice after short pauses (unless the attempt is fenced) before the collection
rolls back, since its scratch may already be gone and cannot be collected again. If that collection is
fenced, a valid collection is rolled back and the attempt ends without evidence; this
is accepted, like the `commit_timeout` case. If the worker dies after journaling
`commit_timeout` but before the rollback, recovery discards those writes.
`scratch_retained` is recorded only when the scratch directory actually exists. The worker's tick never waits for that lock: while the
collector holds it, the tick looks again next time, so slow storage cannot stall the
worker loop or application delivery. That wait is bounded: a commit still hung on
storage 60 s after the collection deadline ends the attempt `interrupted`
(`commit_timeout`), and the result never references a commit that completes later. Failure classes (`engine_error`,
`executor_error`) are never overwritten by resource-limit evidence such as a
non-fatal PID event. Only the copies are stamped, in `CAPTURE_OWNERSHIP_DIRECTORY` on the worker's
state volume.

On restart, recovery runs before any request. It journals every transition first and
only then removes every labelled trial container and network, so an unreachable engine
cannot leave an attempt in a phase whose in-memory state (pulls, watches, deadlines) is
gone. It returns at once: a started attempt goes back through the survivor-checked
`removing` step (or straight to `stopped` if removal had already finished), and the
normal detached collection, bounded by the collection deadline, gathers its partial
output as evidence on later ticks before the attempt ends `interrupted`. A slow or huge
recovery therefore never delays application reconciliation (installs and rollbacks).
If the worker died after publishing a manifest but before removing scratch, the
reused manifest still finishes that cleanup.

Collection never runs while a container of the attempt may still be running. If
removal fails and a survivor has exited, its output is collected (`removal_failed:
true`); if a survivor may still run, the attempt ends `interrupted` (`removal_failed`)
with its scratch retained and nothing collected.

### Attempt lifecycle

Every terminal state is written in one place, and **a recorded cancel request wins**:
an attempt that would otherwise end `executed`, `rejected` or `interrupted` ends
`cancelled`, with `ended_as` and `cancel_reason` recording both facts and its evidence
kept. A failure after start is recorded as `failure`, never as a cancel request, and an
attempt stopped by a failure (`engine_error`, `executor_error`) ends `interrupted`.
Cancel requests come from `cancel()` and `preempt()`; the trial's own decisions
(`capture_active`, `pids_unmonitored`) are recorded the same way.

| Phase | cancel | preempt (install or rollback) | crash, then restart | timeout | engine error |
|---|---|---|---|---|---|
| `seen` | `cancelled` | `cancelled` | `cancelled` if requested, else `interrupted` | none | `rejected`; retained scratch that leaves no room: `rejected` (`scratch_full`) |
| `pulling` | pulls killed; `cancelled` | pulls killed; `cancelled` | as `seen` | pull deadline: pulls killed; `rejected` | pulls killed; `rejected` |
| `pulled` (creating) | `cancelled`, nothing created | `cancelled` | as `seen`; labelled resources removed | none | created resources removed; `rejected` |
| `verified` (starting) | containers removed; `cancelled` | `cancelled` | as `pulled` | none | as `pulled` |
| `running` | stop; `cancelled` with evidence | removed now; `removing`; `cancelled` with evidence | `removing` (recovered); `cancelled` if requested, else `interrupted` with partial evidence | wall clock: stop; `timeout` | stop (`engine_error`); `interrupted` with `failure`; then as `stopping` |
| `stopping` | evidence kept; `cancelled` | removed now; pids/oom still classified; `cancelled` | as `running` | none | retried with backoff (see below) |
| `removing` | as `stopping` | as `stopping` | as `running` | removal deadline: killed, survivors checked | retried with backoff (see below) |
| `stopped` | as `stopping` | evidence kept; `cancelled` | `stopped` (recovered) | none | retried with backoff (see below) |
| `collecting` | collection kept; `cancelled` | collection kept; `cancelled` | as `stopped`; a published manifest is reused and scratch removed | collection deadline: fenced; `interrupted` | collection retried (3 attempts), then `interrupted` |

Recovery entry points: `recover()` at process start (above); a collection thread lost
across a restart (`collecting` restarts collection, idempotently); pull state lost
(`pulling` without pulls ends `rejected`, or `cancelled` if requested); removal state
lost (`removing` proceeds to the survivor check).

**Engine unavailable.** A *running* trial is stopped on its first engine error
(exit class `engine_error`): it cannot be supervised without the engine. The later
phases (`stopping`, `removing`) keep retrying their step rather than ending, with a
backoff that doubles from 1 s up to 60 s; `stopped` and `collecting` need no engine.
It is logged once when the engine becomes unavailable and once when it comes back,
not every tick. It blocks only new trials (`accepting()` is false), never application
delivery, and `status()["engine_unavailable"]` says why, with when and the last error.
It clears on the next successful engine call, never only at restart: a step that
actually reached the engine (a removing step still waiting on `rm` does not count), or,
when no attempt is retrying (for example the engine was down at startup), a probe on
the same backoff. If recover() could not reach the engine, it journals
`recovery_unswept`; once nothing is in flight, the tick runs the sweep it owed and
decides `recovery_blocked` again from what survives, whichever engine call succeeded
first. A host reboot with Docker coming up after the worker therefore never leaves new
trials refused until a restart.

**Retained scratch and `scratch_full`.** An `interrupted` attempt keeps its scratch as
evidence until an operator removes the directory, which is the only way to free it.
Its size is measured once, when it is retained, by a walk bounded at 200,000 entries.
`status()` lists every retained attempt (`execution_id` and `bytes`) and the total, so
the cloud can show that cleanup is needed (`status()` never raises; a directory it
cannot stat counts as still retained). Admission is cheap: after the image and limit
checks (so an over-ceiling obligation reports the limit it broke), the first step sums those
recorded sizes and makes one `statvfs` call. If the configured `scratch_max_bytes` less
retained scratch (or the filesystem's free space, whichever is smaller) cannot hold the
obligation's `output_total_bytes`, the trial is refused before anything is pulled,
ending `rejected` with reason `scratch_full` and the retained list. The configured size
stays a hard limit.

## LocalBackend (developer simulator adapter)

`bagel_mcp.sink.publish.trials.local.LocalBackend` runs one simulator trial on a
developer's machine through **the same executor and isolation** as a robot: the
candidate under runsc, the field-by-field inspect check, no egress, loop-mounted
scratch, capture exclusion and owned-output collection. It refuses whenever isolation
cannot be verified.

It has no fleet or hardware authority, by construction: it never claims, reports,
uploads or contacts a service. The trial modules import no fleet transport or upload
code; identity code is reached only through the fleet executor's default owner, tenant
and stamp hooks, all of which LocalBackend replaces (tests enforce both). Its
obligations carry a fixed sentinel approval digest (the sha256 of `bagel-local-dev`),
which a fleet executor refuses. Its outputs are not ownership-stamped,
so fleet upload would quarantine them. The synthetic obligation is `origin: sim` with a
local approval marker. Results carry a typed `bagel.trial.provenance.v1` record with a
`local:` run id and `origin: local-dev`. Trial, attempt and candidate ids live only in
that record's typed fields, never in a free-form context. Its `installation_id`
(`LOCAL_INSTALLATION`) is a fixed local marker, the same on every machine and never
issued by the fleet, not a real installation.

**It does not share a host's trials with the fleet worker.** Every executor labels the
containers and networks it creates with `bagel.trial.owner`, and recovery and survivor
checks select their own by that label alone (never by inspecting, so a failed inspect
can never make another executor's resource look like ours). The fleet executor's owner
value is the constant `fleet`, so moving the worker's `--state` root strands nothing;
it also removes trial resources with no owner label, left by older versions. Run one
fleet trial worker per Docker daemon: fleet executors share the `fleet` owner value
and would sweep each other's trials.
LocalBackend's owner value is `local-` plus a digest of its state root, and it never
touches unlabelled resources: if a developer moves or deletes a LocalBackend state
directory while a trial's containers survive, those stay until removed by hand
(`docker rm -f` on the `bagel.trial.owner=local-…` label). A fleet executor claims its
scratch mount with `.bagel-trials-owner.json`, and LocalBackend refuses to start on a
claimed mount, or where an enrolled fleet identity (`identity.yaml`) exists in the
identity directory: `FLEET_IDENTITY_DIRECTORY` by default, or the robot's own path via
the CLI's `--identity` (the worker's identity file, or its directory). On a Dockerised robot the host cannot see the worker's
identity volume, so there the scratch claim is the only guard.

`run()` cancels the trial once at its timeout, and has a hard bound (timeout plus a
grace, 120 s by default): past it, for example with the engine down, it preempts and
returns `timed_out`. Any exit before a terminal state, Ctrl-C included, preempts
whatever is in flight (the new trial or one recovered from an earlier session), so no
sandbox is left running. Attempts recovered from a previous session are
finished before a new trial is admitted. The driver's schema pull uses the profile's
registry policy and the engine's platform, inside the run's timeout.

An optional `Scorer` scores a **private copy** of the collected outputs (and a deep
copy of the result, so it cannot change journaled data) for the
developer, only for a clean run (executed, `ok`, images verified, nothing truncated),
so it cannot change the evidence the provenance digests. Scores are named finite
numbers (ints or floats, `1.0` and `1e-8` included). A scorer that raises or returns
anything else is recorded as a scoring error, and the provenance record is written
either way. Such a score is never a score of record. The outputs are derived from
candidate code: a `Scorer` runs in-process and must treat them as **untrusted input**.

```sh
python -m bagel_mcp.sink.publish.trials.local --config trials.json --trial trial.json --state ./local-trials
```

The driver and software images must be pinned by digest in a registry the profile
approves. A local `registry:2` is enough.

## Hard gate: real robot compute before any hardware lane

The CI evidence comes from GitHub's hosted `ubuntu-24.04` (amd64) and
`ubuntu-24.04-arm` (arm64, no KVM) runners, with runsc on the systrap platform. That
evidence covers the **simulator-only** slice and nothing more.

**Before any hardware lane, and before any trial runs on a physical robot,** the same
real-engine suite must pass on the actual robot compute, for example an arm64
Jetson-class board. That suite is `test/sink/publish/trials/test_trial_isolation_engine.py`:
the hostile SUT and driver, no-egress, `inhibit_ipv4`, and memory, tmpfs, scratch and
PID limits. The record must include the board's kernel version, cgroup version,
container engine version and runsc version. If runsc does not run there, trials stay
refused on that hardware. Kata is not assumed, because it needs hardware virtualization
that most robot SoCs lack.
