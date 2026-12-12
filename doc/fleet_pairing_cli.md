# Controller pairing CLI

The optional fleet package includes `bagel_mcp.sink.publish.pairing`.
Run the command supplied by the fleet service in the same environment and
identity directory as the Bagel server:

```bash
python -m bagel_mcp.sink.publish.pairing --url HTTPS_ENROLLMENT_ORIGIN --code SINGLE_USE_CODE
```

The CLI preserves its key and pending request across interruptions. Use
`python -m bagel_mcp.sink.publish.pairing --resume` to resume that request.
The operator must compare the displayed public-key fingerprint with the fleet
service before confirming the pairing. The CLI refuses an already enrolled
controller; replacement remains an explicit fleet operation. Do not copy codes,
private keys, or pending request files into shared logs or reports.

With browser setup enabled, a restarted server resumes the saved attempt itself
and holds the pairing lock while it runs. A `--resume` (bare, or with the
matching `--pairing-id`) of that same attempt then changes nothing: it prints
that the pairing is already in progress, the public-key fingerprint to compare,
and the local `/fleet/connect#pairing_id=...` page to follow, and exits 0. A
wrong `--pairing-id` is still refused (exit 1). Any other lock holder gets a
busy message (exit 1). The server records the attempt it is running, public
fields only (pairing ID, public-key fingerprint and the port it serves the
setup page on), in `.pairing-active.json` beside the lock.

Exit 0 from such a `--resume` means "in progress, nothing installed yet", not
"paired": automation should wait for enrolment (for example the identity files
or the setup page's `connected` status) rather than chain on the exit code.
The link names the server's own port; behind a Docker port mapping use the
published host port instead. If `.pairing-active.json` is replaced by a
directory, both the CLI and the browser flow stop with an error until it is
removed (only the identity directory's owner can create it).

## Browser setup

An installer can enable the local browser flow with
`FLEET_PAIRING_UI_ENABLED=true` and the trusted `FLEET_ENROLL_URL`. Publish the
server port on loopback only, for example `127.0.0.1:8000:8000` in Docker. Do not
expose this unauthenticated local setup service on a network interface.

The fleet portal opens `/fleet/connect#code=PAIRING_CODE` on that local server.
The user clicks **Connect this Bagel**, compares the fingerprint on the portal,
and approves there. Bagel creates the key, polls for approval, installs the
certificate, and reloads the existing stream configuration, using the same
durable pending request as the CLI. The page removes the fragment from history,
keeps no secret in browser storage, and requires an explicit click before
starting. The start endpoint accepts no service URL from the browser; it always
uses the installer-configured enrollment service.

Routes (registered only when enabled, and only for `localhost`, `127.0.0.1` or
`::1` Host headers):

- `GET /fleet/connect`: setup page carrying a per-process CSRF token in
  `<meta name="bagel-csrf">`.
- `GET /fleet/connect/status`: public state (`ready`, `connecting`, `retrying`,
  `awaiting_confirmation`, `connected`, `enrolled`, `paused`, `error`), the fleet
  service hostname, the `pairing_id` of the attempt in progress, the public-key
  fingerprint, any fleet-supplied `workspace_name`, `asset_name`, `tenant` and
  `asset_id` labels and, once connected, `streams_reloaded`. Never the pairing
  token or private key.
- `POST /fleet/connect/start`: same-origin JSON `{"code": ...}`,
  `{"resume": true, "pairing_id": "pair_..."}` or (legacy) `{"resume": true}`
  with the `X-Bagel-CSRF` header. With `pairing_id`, a resume is refused with
  409 and the same message as `--resume --pairing-id` (nothing installed, the
  saved attempt kept) unless the saved attempt is for that pairing. Fleet unavailable
  (`FLEET_ENABLED=0` or the fleet extra missing) is also a 409, and a saved
  attempt is then left in place rather than stopping the server.

The page never starts on its own: a `#code=` link shows the fleet service and
pairing ID with a warning, and nothing is sent until **Connect this Bagel** is
clicked. It replaces the code in the address bar with `#pairing_id=`, so a
reload keeps resuming only that attempt; without a pairing ID it offers no
Retry and asks the user to start again from the robot's page.

Known limitation: after installing the certificate, both the CLI and the
browser flow reload streaming through `pairing.activate()`, which always calls
the local SSE endpoint at `http://127.0.0.1:MCP_SERVER_PORT/sse`. A server
started with `--port` or a streamable-http-only transport still gets its
identity, but `streams_reloaded` is false and the page asks for attention;
restart the Bagel server to load the new identity.

The worker keeps going when the tab closes, and a pending attempt resumes on
server restart. An already enrolled controller cannot be overwritten. Remote
claiming is not implemented.

## Device-code pairing (pair from your own computer)

Device-code pairing is off by default. Turn it on with
`FLEET_PAIRING_DEVICE_ENABLED=true` and the fleet service's `FLEET_ENROLL_URL`.
Do **not** also set `FLEET_ENROLL_TOKEN`: first-boot token enrolment is a
separate method, and the two would race to enrol the same robot. With the flag
off, the server imports and starts nothing for device pairing.

When the flag is on and the robot is not enrolled, a background worker asks
the fleet service for a short code. It logs a WARNING banner with:
- the code;
- the URL where you enter it;
- the robot's public-key fingerprint, which you compare on the confirm screen;
- the minutes left before the code expires.

A new code appears automatically when one expires. On the robot, read the
current code with the read-only show command:

```bash
python -m bagel_mcp.sink.publish.pairing_device --show [--json]
# In the Docker images, from /home/ubuntu/runtime:
.venv/bin/python -m bagel_mcp.sink.publish.pairing_device --show --json
```

| Exit | Meaning |
|---|---|
| 0 | A code is shown |
| 1 | Error |
| 2 | Enrolled |
| 3 | No status, or pairing disabled |
| 4 | Stale (the worker is not running) |
| 5 | Stopped (see below) |
| 6 | Conflict |
| 7 | Working, no code yet |

`--show` never writes anything. The status file can also carry a fixed
`diagnostic`, for example "proxy refused the tunnel".

### Stopped pairing and `--new`

Pairing stops, and shows as stopped (exit 5), in these cases:
- the fleet service denies the code;
- the service answers a request with 413 (too large);
- the start request cannot fit its size budget;
- `FLEET_ENROLL_URL` changes while a code is pending.

A 413 is remembered across restarts, so the same request is never sent again.
To start again, run:

```bash
python -m bagel_mcp.sink.publish.pairing_device --new
```

`--new` keeps the robot's key, except after a service change: then it drops
the old service's request, and the next code comes from the configured service
with a new key. A conflict (exit 6) is never cleared by `--new`, not even
after a service change: it keeps the request that recovery needs, and only an
explicit replacement may discard it. A running worker picks up `--new` within a minute.

### Browser setup and the CLI together

The worker takes the shared `.pairing.lock` only for one short step at a
time, and releases it while it waits. While another method holds it, the
status shows no code (exit 7). Browser setup and
`pair --url/--resume` can therefore run at any time. The first method to enrol
the robot wins. The device worker then stops without touching that identity,
and the CLI refuses to overwrite an enrolled robot.

### Identity directory requirements

The worker refuses an identity directory another user could control:
- The directory must be owned by the effective uid of the Bagel process.
- A symlink owned by another user is never followed.
- The parent (after resolving symlinks) must be owned by that uid or by root.
- The parent must not be world-writable, even with the sticky bit.

The worker logs the reason and retries every minute until it is fixed.

In Docker the container user is uid 1000, so the bind-mounted identity
directory must appear as uid 1000 inside the container. Check with
`stat -c %u <identity dir>` and `id -u` in the container.

On the device-pairing acceptance host (Docker Desktop on macOS, default
settings), a read-only check at 2026-12-10T01:37:54Z inside each of the three
simulated-robot containers gave `id -u` = 1000 and `stat -c %u` of the identity
mount = 1000. Both commands exited 0 and there was no mismatch. Repeat the check
whenever the image or the container setup is replaced. Rootless
Docker, Podman, or user-namespace remapping (`userns-remap`) changes the uid
the container sees, and pairing then refuses with "owned by uid X, not this
process". Fix the mount's ownership for the in-container uid, or run the
container with a matching `user:`. Do not relax the check.

### Proxy

HTTPS requests honour `HTTPS_PROXY` and `NO_PROXY` from the environment only:
- An `http://` proxy is supported, optionally with credentials. The worker opens
  a CONNECT tunnel through it.
- TLS is always verified against the fleet service, never the proxy.
- Every request, including the tunnel, fits the same 15 s total deadline.
