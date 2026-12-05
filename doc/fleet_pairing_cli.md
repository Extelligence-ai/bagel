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
  service hostname, the public-key fingerprint and, once connected,
  `streams_reloaded`. Never the pairing token or private key.
- `POST /fleet/connect/start`: same-origin JSON `{"code": ...}`,
  `{"resume": true, "pairing_id": "pair_..."}` or (legacy) `{"resume": true}`
  with the `X-Bagel-CSRF` header. With `pairing_id`, a resume is refused with
  409 and the same message as `--resume --pairing-id` (nothing installed, the
  saved attempt kept) unless the saved attempt is for that pairing. The setup
  page binds its Retry button to the pairing ID from `#code=` or
  `#pairing_id=`.

The worker keeps going when the tab closes, and a pending attempt resumes on
server restart. An already enrolled controller cannot be overwritten. Remote
claiming is not implemented.
