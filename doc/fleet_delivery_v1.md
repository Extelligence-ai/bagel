# Approved capture delivery (v1)

The fleet branch includes an opt-in delivery supervisor in
`bagel_mcp.sink.publish.delivery`. It runs alongside the existing MQTT fleet publisher
and MCP server; enrollment and renewal still belong to the existing identity
implementation. Each controller has one managed capture slot. Existing local
startup pipelines and streaming rules are independent.

Enable it with `FLEET_DELIVERY_SOURCES` pointing to a local JSON file. Persistent
state defaults to `~/.bagel/delivery` (`FLEET_DELIVERY_DIRECTORY`). The identity
comes from `FLEET_IDENTITY_DIRECTORY`; the HTTPS mTLS control base defaults to the
identity's `renew_url`, or an explicit `FLEET_CONTROL_URL`. The supervisor reloads
certificate pointers per request. Do not run a second supervisor for the same
installation; an exclusive state-directory lock prevents duplicate local use.

`FLEET_ENABLED=0` disables delivery as well as publishing. Unenrollment stops the
supervisor and workers before removing identity files. Server exit also stops
the process group. A credential denial is journaled and prevents offline restore
until the gateway authorizes the identity again. An already-active capture can
continue during a network outage; a new deployment requires an online check.

Example operator-owned source config (credentials stay on the robot):

```json
{"sources":{"sensors":{"sink":"mqtt","host":"sensor-broker","port":1883,
"topics":["sensors/temperature"],"args":{"discovery_seconds":2}}},
"buffer_bytes_per_topic":16777216,"artifact_quota_bytes":536870912}
```

Mount source configuration read-only and identity/state on persistent volumes.
The optional `compose.fleet-delivery.yaml` override adds the source
configuration and delivery state mounts for every ROS 2 variant and `iot`.
Layer it on `compose.fleet.yaml`, which provides the capture-ownership and
other fleet state mounts; on its own, capture ownership is lost when the
container is recreated. Its binds never create missing host directories, so
create `~/.bagel/delivery` and `~/.bagel/delivery-config` first. Run one
variant per host, because they share the host delivery directory. The opt-in
application worker keeps its delivery metadata under its `/state` volume
(`FLEET_DELIVERY_DIRECTORY=/state/delivery`).
The container user must be able to write state and read
identity; use a restart policy and allow at least 25 seconds for shutdown.

## Protocol

- `GET /v1/control/next` returns the authenticated identity, server time and latest
  desired job (or null). A job includes tenant, robot, asset, installation,
  credential generation, target ID, revision, last report sequence, expiry,
  release digest, runtime identifier and inline capture spec.
- `POST /v1/control/report` submits target/revision, persistent sequence, phase,
  actual observed digest, detail and latest execution evidence. HTTP 409 forces
  reconciliation before activation; HTTP 403 stops execution durably.
- The spec schema is `bagel.capture.v1`, runtime `bagel-standing-v1`. Canonical
  JSON uses sorted keys, compact separators, ASCII escaping and finite numbers;
  the digest is SHA-256 over its UTF-8 bytes. `contract.py` defines validation.
  No product-specific server code or database driver is bundled here.

Capture specs accept an explicit local source alias, 1–8 allowlisted topics,
periodic cadence or a numeric rising-edge field comparison, a bounded lookback,
and CSV/Parquet output. Arbitrary YAML, module paths, SQL, credentials, upload
endpoints and software installers are refused. Only the known native capture
task is compiled. The fixture in `test/sink/publish/delivery/contract-v1.json`
lets a fleet service test protocol compatibility without importing this runtime.

Preparation discovers topics and builds a worker before stopping the old worker.
Activation registers subscriptions and then reports `active`; it does not claim
healthy robot operation. Execution evidence separately contains local paths,
file sizes and content hashes. Captures stay local and are never auto-deleted.
The storage limit is an admission watermark and may be exceeded by one capture;
use filesystem quotas for a hard limit. Handoffs can have a collection gap.

Restart restores only the durable active release, never a pending one. Rollback
is a new approved server revision targeting an earlier release. This is capture
delivery, not general software/configuration installation or an OTA service.

## Desired state (fleet.desired.v1)

The same supervisor polls `GET /v1/desired/next` on its loop, with the same
mTLS identity as `/v1/control/*`. The document is configuration only: a closed
set of bounded keys (`recorder.level`, `recorder.max_bytes`, `upload.threshold`,
`labels`) that select robot-owned local settings. No key can carry topics,
paths, code or credentials. Keys outside the closed set, and keys this agent
cannot apply yet, are never applied and are reported as `unsupported`. Today
only `labels` is applied. `recorder.*` arrives with recorder levels, and
`upload.threshold` arrives with the upload gate.

- The last effective document and its digest live in `desired.json` in the
  delivery state directory. They are applied at boot without network, after
  checking the digest and that the enrollment is the same. If the local identity
  cannot be read yet, the document is kept and applied on a later tick.
  A corrupt `desired.json` is renamed to `desired.json.corrupt`, logged and
  counted, and the client starts fresh; the managed capture keeps running. A new installation
  or credential generation discards them and restarts the report sequence.
- `POST /v1/desired/report` is sent after every new document, every change in
  per-key status and every gap (`apply_failed`, and later
  recorder gaps). The sequence is persisted before sending, and it resumes
  after the cloud's `last_accepted_sequence` when the cloud returns one.
- HTTP 403 keeps the persisted state and retries on the reloaded certificate.
  503 and network errors back off, up to 5 minutes. A 409 resumes the sequence
  and refetches. 400 and 422 are never resent: the report is dropped and
  counted locally (`dropped_reports` in `desired.json`, plus a log line). A 413
  is rebuilt once with shorter details, then dropped the same way. Reports carry
  at most 32 keys; key names the fleet service would refuse are counted locally
  (`unreportable_keys`) instead of reported.
- Desired-state failures never deny or stop the managed capture.

### Recorder levels (`recorder.level`, `recorder.max_bytes`)

The operator names what each level records in an optional `recorder` section
of the same local sources file. The cloud only picks `normal` or `detailed`
and sets a byte cap; it never sends topics, rates or paths.

```json
"recorder": {"levels": {
  "normal":   {"topics": [], "min_interval_seconds": 60},
  "detailed": {"topics": ["sensors/pressure"], "min_interval_seconds": 5}}}
```

- A level records the managed capture's own topics plus its listed topics,
  which must be approved for the capture's source, at most one capture per
  `min_interval_seconds`. Both levels must be present.
- Every level's topics are subscribed when the capture activates, so switching
  levels changes only which pipeline the trigger runs: the capture is not
  restarted. A replacement capture starts at the desired level.
- `recorder.max_bytes` is a soft cap per detailed window. It counts the bytes
  each capture leaves on disk, and a capture can go over it once before the
  next trigger is stopped. The first capture it stops sends one
  `truncated_at_max_bytes` gap; if the cap is then raised past the window and
  is hit again, that stop sends another. The window restarts on every level change and
  with every new capture worker (a replacement, a restart or a recovery), so
  the cap does not bound disk across them. The artifact quota is the real disk
  bound, at every level.
- Detailed never runs without the cap the document asks for. If
  `recorder.max_bytes` is invalid or cannot be installed, the level is held at
  normal and `recorder.level` is reported failed.
- A `recorder` section that does not fit a capture never stops that capture.
  This covers level topics that are not approved for its source or are not
  available now, too many topics for one capture, or storage limits the extra
  topics would break. The capture prepares at normal only, the supervisor logs
  a warning with a fixed reason code, and `recorder.level` is reported failed
  with that reason.
- Without a `recorder` section, both keys are reported as `unsupported`.

The state directory must be on a persistent volume (see the
`compose.fleet-delivery.yaml` override), or the robot cannot restore its last
document after a restart.

## Build and verification

The normal Dockerfiles copy the delivery package with the rest of `src` and start
it through `server.py` when configured. For development with a cached fleet
platform image, `docker/Dockerfile.fleet-review` copies this branch's source and
refuses to build unless both `pyproject.toml` and `uv.lock` exactly match the
platform image. It removes the platform image's `bagel_mcp` and `doc` trees before
copying, so it never combines files from a different source branch. `BAGEL_BASE`
is required and must name the cached platform image, never the review tag this
build produces. Only pass a commit reference for a clean checkout; uncommitted
review builds omit that reference. The review image clears inherited
platform-image provenance.

```sh
docker build --platform linux/amd64 -f docker/Dockerfile.fleet-review \
  --build-arg BAGEL_BASE="$BAGEL_PLATFORM_IMAGE" \
  --build-arg BAGEL_VCS_REF="$(git rev-parse HEAD)" \
  -t bagel-fleet-delivery:review .
```

The host suite covers contract vectors, expired/foreign/superseded requests,
lost acknowledgments, durable recovery, activation failure cleanup, the fleet
kill switch, rotated certificate pointers and stop-before-unenroll ordering.
Tests live under `test/sink/publish/delivery`, already included by the host CI
job's `test/sink` path. Product integration tests belong in the fleet service's
repository and should exercise mTLS against this branch image.

This is local development work, not a published version or production rollout.
Capture contents still remain local; ROS2 hardware acceptance and a supported
production install/recovery path remain open.

## Known limitations

- **Delayed packets versus a source clock reset.** When a topic's timestamps
  fall more than the ring horizon (the largest `pre_seconds + post_seconds`
  among its rules, plus 5 s) behind the newest sample, the event engine holds
  that sample. Only the very next far-behind sample can confirm a clock reset,
  and only if it does not run backward and lies within the ring horizon of the
  held one. On a reset, pending events flush with the data buffered so far,
  the topic restarts on the new clock with the held samples replayed in
  timestamp order, and a condition already true there fires once as the new
  run's own edge. A sample back on the old clock means the held ones were
  stragglers, and they are dropped. Samples carry only their source timestamp,
  not their arrival time, so two consecutive, ascending delayed packets close
  together (for example a backlog flushed after a link drop) still read as a
  reset. They end pending captures early, and if the stale packets satisfy a
  predicate they emit a duplicate event for an edge already reported on the
  live clock. A topic whose samples are further apart than its ring horizon
  cannot confirm a reset; it stays on the old clock until its timestamps
  catch up. A genuine reset whose first two samples arrive descending, with
  no further sample before the stream stops, is never confirmed, so an edge
  in those held samples is lost. Arrival timestamps would separate these
  cases (EXT-39).
- **Ring size caps during a capture.** Samples a pending capture needs survive
  the ring's sample and byte caps up to twice their configured value. Past
  that the oldest go anyway, so memory stays bounded even if source time
  stalls. A single sample larger than twice the byte cap is never buffered.
  When the caps drop a sample inside a pending event's window, that event
  reports `window_truncated: true`. Samples dropped before the edge occurred
  are tracked only by the newest dropped timestamp: the flag is set only if
  that timestamp falls inside the window when the event is released, so a
  later drop outside the window hides an earlier pre-window loss. An event
  without the flag can still miss pre-window samples.
- **Selftest versus a resuming live service.** The selftest refuses to start
  while a live session is connected, watches for one throughout the run, and
  checks the watch immediately before publishing its fixture schema. A live
  service that publishes in the moment between that check and the publish can
  still have its schema replaced until it republishes. Closing this gap over
  MQTT would need the live service to cooperate. Pause the fleet service
  before running the selftest.
- **Spool partial writes.** A spool append that raises after part of its line
  reached disk is not rolled back. The event emitter retries a failed append
  for an event that has not been delivered, as the router and heartbeat paths
  do, so a write that failed partway can leave a torn line before the retried
  record. Only a torn final line is tolerated on recovery.

## Package layout and transport

The receiver lives in `bagel_mcp.sink.publish.delivery`; start its supervisor
with `python -m bagel_mcp.sink.publish.delivery.main`. The application companion
is `bagel_mcp.sink.publish.applications.main`. Integrators that previously
checked `src/sink/publish/delivery/main.py` must check
`bagel_mcp/sink/publish/delivery/main.py` instead. Build the current source with
`docker/Dockerfile.iot`, selecting the target architecture explicitly.

Capture control uses the enrolled certificate and CA over HTTPS:
`GET /v1/control/next`, `POST /v1/control/report`, and
`POST /v1/control/inventory`. Requests send `X-Capture-Protocol: 2`. Inventory
contains `protocol: 2`, `runtime: bagel-standing-v1`, locally configured
`sources` (alias to topic list), and `current_digest` (SHA-256 or null).
A trusted gateway derives tenant and robot identity from the verified leaf
certificate, replacing client-supplied identity headers. Telemetry remains on
the existing MQTT transport and enrolled broker URL; it is separate from
capture control and paired-identity file uploads.

Application control uses the same enrolled identity on
`/v1/applications/next`, `/v1/applications/inventory`, and
`/v1/applications/report`. The installer is a separate opt-in companion with
operator-owned configuration; capture definitions cannot install software.


### Capture ownership and retained storage

Completed pipeline file outputs are stamped with the installation active before
writing, and their byte checksum. Metadata lives beside the delivery directory
in `capture-ownership`, outside `ARTIFACT_DIRECTORY`, and must be persisted with
the delivery state. Uploads never infer an owner for old unstamped files,
directory artifacts, or installations without an installation ID. Such files,
changed files, and captures from another enrollment remain local (quarantined
from upload); task logs report the count. No capture is deleted by quarantine.
Run IDs must remain stable for retries; receipts distinguish installations so a
new enrollment may reuse a run name without inheriting old data.

Each capture target has a separate release directory, even when specifications
match. Execution evidence supplies `release_id` for resolving artifact paths.
The storage quota counts retained outputs, buffers, caches and receipt metadata
across targets. Once a worker has terminated, its own cache is reclaimed after
checking its job manifest; artifacts, upload receipts and rollback job files are
preserved. Recovered workers refill their source buffers. It intentionally stops capture when retained
outputs reach the cap. Confirming an upload does not delete local evidence:
operators must archive retained data and adjust capacity before resuming; there
is no automatic broad deletion of old release directories.

Unenrollment stops capture/telemetry and removes device credentials, but retains
running application containers and rollback data. The tool reports this policy
explicitly. The application worker cannot admit or recover work without current
identity authorization; local operators remain responsible for stopping retained
applications when needed. A replacement installation never automatically adopts
or deletes the former installation's containers.

### Managed storage accounting

Every worker incarnation has a separate release directory keyed by target,
credential generation and a unique instance identifier. A terminated worker
removes only its own transient cache, preserving artifacts, upload receipts and
job metadata. The supervisor reclaims orphan caches only after acquiring their
persisted worker lease; live workers inherit that lease. Legacy release roots
without leases remain retained for operator reconciliation and still count as
occupied storage.

Capture counts actual files throughout managed releases. Preparation uses the
same accounting except for the active predecessor cache, which is reclaimed
before replacement subscriptions start; retained predecessor artifacts still
count. Failed owned preparations are removed only when they contain no capture
files; retries do not accumulate empty release roots.
Configuration must allow more than two configured JSONL buffer segments per
selected topic, and preparation rejects storage already at quota. This is a
capture refusal threshold, not a filesystem hard quota or a promise that every
accepted configuration can capture: a single message may exceed a segment,
serialized outputs can expand, and other workloads consume disk. Failed captures
remain visible in execution reports. Do not discard retained artifacts or
exclude legacy caches to make admission appear successful.
