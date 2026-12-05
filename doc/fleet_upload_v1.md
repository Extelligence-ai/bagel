# Fleet file upload v1

Paired devices can send captured files to their fleet workspace without cloud
access keys. Managed fleet captures queue uploads automatically. Other pipelines
can add `bagel_mcp.pipeline.tasks.upload.fleet` with source, run_id, origin, and optional
provenance (build, capture times, triggers, anomaly labels, and pipeline revision).
Generic S3/GCS/Azure tasks keep their existing behavior.

The client uses the HTTPS origin of the saved enrollment URL. POST
`/fleet/uploads/presigned` with certificate PEM, Unix timestamp, payload, and a
base64 ECDSA SHA-256 signature over UTF-8:
`fleet-upload-v1\nPOST\n<route>\n<timestamp>\n<canonical payload>`.
Canonical JSON sorts keys, uses compact separators and ASCII escapes, and rejects
nonfinite numbers. The service must verify both possession and active recorded
issuance; a certificate string alone is not authentication.

The payload includes filename (relative path), size_bytes, SHA-256 hex digest,
run_id, and origin (real/sim/synthetic). The service assigns organization, robot,
bucket, and immutable object key. Send the returned PUT URL and headers, including
the checksum and If-None-Match, then POST `/fleet/uploads/confirm` with upload_id.
A PUT 412 after a lost response is safe to confirm; the service verifies the
existing object. Requests expire after five minutes; every retry obtains fresh
proof and authorization. The current transport supports single files up to 5 GiB.

Managed captures persist receipts alongside their release artifacts. The upload
thread retries independently of capture/control reconciliation and preserves
receipts across worker stops and process restarts. Enrollment mismatches retain
files locally. Successful confirmation renames the receipt to `.confirmed`;
source artifacts remain under the existing disk quota. Failed receipts rotate
behind unattempted work. No new credential or customer terminal step is required.

Capture ownership stamps also bind the local file version (device, inode,
modification and change timestamps). Byte-identical rewrites cannot reuse a prior
installation stamp when a replacement stamp fails. Previous-format stamps lack
this version and are conservatively quarantined until reconciled; they are not
automatically attributed to the current enrollment. Failed stamp writes remove
the prior stamp before replacement. Unreadable sources are counted as quarantined
without stopping other files in the batch.

A durable upload receipt whose source file was moved or removed can still request
server confirmation of an existing immutable object. The server verifies checksum,
size, metadata and installation ownership; if that verification fails, the local
receipt is retained for retry and no success is reported.

Remote recovery requires an explicit `confirmed: true` from the presigned-receipt
endpoint. A successful confirm response with `status: queued` alone does not
retire the local receipt; the robot re-reads the receipt and leaves it pending
if confirmation is absent or false.
