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

This port includes the CLI only. It does not register `/fleet/connect` or any
browser pairing routes. A fleet service that offers both a browser setup link
and an advanced terminal command must use the terminal option with this build.
The browser link requires a separately supported browser-setup build; changing
its module name cannot supply those missing HTTP routes.
