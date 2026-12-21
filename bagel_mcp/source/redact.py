"""Redact credentials from URLs/DSNs before they reach errors, logs, or metadata.

Several data sources and sinks (PostgreSQL, InfluxDB, MQTT, Slack webhooks, ...)
are configured with a URL or connection string that embeds a credential -- a
password in the userinfo (``user:pass@host``), a token in a query parameter
(``?token=...``), or the entire URL being the secret (a webhook URL). Those
raw values must never be echoed back into an exception message, a log line, or
a tool-facing ``metadata`` dict, since all three can reach an MCP client.

This module provides two small, composable helpers:

- `redact_url`: builds a *display-safe* version of a URL for use in error
  messages and metadata, keeping the scheme/host/path (useful for diagnosing
  "which database/host did this fail against") while stripping userinfo and
  known-sensitive query parameters.
- `scrub_secrets`: a defense-in-depth net for text that isn't under our
  control, e.g. an underlying driver's own exception message, which can
  re-embed the raw secret even after we've redacted our own message.
"""

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED = "***"

# Query-parameter names (case-insensitive) whose values are redacted by `redact_url`.
SENSITIVE_QUERY_PARAMS = frozenset(
    {
        "token",
        "password",
        "passwd",
        "pwd",
        "apikey",
        "api_key",
        "key",
        "secret",
        "access_key",
        "secret_key",
        "sas",
        "sig",
        "signature",
    }
)


# Schemes Bagel opens as databases or brokers (`data_source.URL_SCHEMES`, plus the
# MQTT schemes brokers are written with). Their userinfo is a credential by
# construction, so a typo'd DSN is masked up to the LAST "@" whatever it holds.
CREDENTIAL_SCHEMES = frozenset({"postgres", "postgresql", "influxdb", "mqtt", "mqtts"})


def _mask_userinfo(segment: str, *, require_colon: bool) -> str:
    """Mask a ``user:pass@host`` (or, unless `require_colon`, ``token@host``) segment.

    Anchored on the LAST ``@`` -- mirroring the netloc branch's ``rpartition`` --
    so a password that itself contains ``@`` doesn't leave its tail unredacted.
    """
    userinfo, at_sign, host_part = segment.rpartition("@")
    if not at_sign or (require_colon and ":" not in userinfo):
        return segment
    return f"{REDACTED}@{host_part}"


def _is_filesystem_path(value: str, scheme: str) -> bool:
    """Return whether the input has no scheme and starts like a path.

    A leading ``/``, ``./``, ``../`` or ``~`` marks a path, not a mistyped DSN.
    """
    return not scheme and value.startswith(("/", "./", "../", "~"))


def _redact_path_userinfo(path: str, *, scheme: str) -> str:
    """Mask userinfo in a mistyped DSN that `urlsplit` left in ``.path``.

    Covers a missing ``//`` after the scheme (``postgres:u:p@h/db``), one slash
    instead of two (``postgresql:/u:p@h/db``), a backslash or extra slashes
    after it, a password containing ``/`` (``postgres:u:pa/ss@h/db``), and a
    missing colon after the scheme (``mqtt//u:p@h``). Ordinary file paths
    containing ``@`` are left alone.
    """
    if not scheme or (len(scheme) == 1 and path.startswith(("/", "\\"))):
        # No scheme, or a Windows drive (`C:\\x`, `C:/x`; a one-letter scheme not
        # followed by a slash is a one-letter user name, `u:pass@host`, and takes
        # the scheme path below): only a segment that looks like `user:pass@` counts.
        return "/".join(_mask_userinfo(seg, require_colon=True) for seg in path.split("/"))

    stripped = path.lstrip("/")
    lead = path[: len(path) - len(stripped)]
    head, sep, tail = stripped.partition("/")
    if scheme.lower() in CREDENTIAL_SCHEMES and "@" in stripped:
        # Everything up to the last "@" is userinfo, even a token holding "/".
        return lead + f"{REDACTED}@{stripped.rpartition('@')[2]}"
    if "@" in head:
        # `scheme:user:pass@host/db`, or `scheme:token@host/db` (bare token).
        return lead + _mask_userinfo(head, require_colon=False) + sep + tail
    # A password containing "/": the userinfo runs from the start up to the last
    # "@", and its first segment carries the `user:` part. (A bare token with a
    # "/" cannot be told from `scheme:dir/file@name`, so that is left alone.)
    last_at = stripped.rfind("@")
    if last_at != -1 and ":" in head:
        return lead + f"{REDACTED}@{stripped[last_at + 1 :]}"
    return path


def _redact(value: str) -> tuple[str, bool]:
    """Return ``(display-safe value, whether anything was masked)``."""
    try:
        parts = urlsplit(value)
    except ValueError:
        # Value isn't parseable as a URL at all (e.g. malformed IPv6 host).
        # We have no safe way to reconstruct a redacted version of it, and
        # `value` itself may well be (or contain) the raw credential -- so
        # fail SAFE and hand back a fixed placeholder, never the input.
        return REDACTED, True

    netloc = parts.netloc
    if "@" in netloc:
        _, _, host_part = netloc.rpartition("@")
        netloc = f"{REDACTED}@{host_part}" if host_part else REDACTED

    path = parts.path
    if not parts.netloc and not _is_filesystem_path(value, parts.scheme):
        path = _redact_path_userinfo(path, scheme=parts.scheme)

    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        query = urlencode(
            [(k, REDACTED if k.lower() in SENSITIVE_QUERY_PARAMS else v) for k, v in pairs],
            safe="*",
        )

    # Fragments aren't used by any current call site, and unlike the path/query
    # we don't have a safe way to know whether a fragment carries a credential
    # (some APIs stuff tokens there, e.g. OAuth implicit-grant redirects) --
    # so drop it unconditionally rather than passing it through unredacted.
    masked = (
        netloc != parts.netloc or path != parts.path or query != parts.query or bool(parts.fragment)
    )
    if not masked:
        # Nothing to hide: hand the input back byte for byte rather than the
        # urlsplit round trip, which lower-cases `C:\` and turns `file:/x`
        # into `file:///x`.
        return value, False
    return urlunsplit((parts.scheme, netloc, path, query, "")), True


def redact_url(value: str) -> str:
    """Return a display-safe version of a URL/DSN with credentials removed.

    Userinfo is replaced wholesale (``user:pass@host`` -> ``***@host``), and
    any query parameter whose name matches `SENSITIVE_QUERY_PARAMS` (case
    insensitive) has its value replaced with `REDACTED`. The scheme, host,
    port, path, and any non-sensitive query parameters are preserved so the
    result stays useful for diagnostics (e.g. "which host/db was this?"). Any
    URL fragment is dropped unconditionally: no current call site uses
    fragments, and some APIs (e.g. OAuth implicit-grant redirects) stuff
    credentials there, so there's no safe way to tell a benign fragment from
    a sensitive one.

    A value with no userinfo, no sensitive query parameters, and no fragment
    -- including a plain filesystem path -- is returned unchanged. Input that
    is plainly a path (no scheme and a leading ``/``,
    ``./``, ``../`` or ``~``) is never scanned for userinfo, so file names like
    ``/data/run:v2@final.mcap`` are not mangled.
    """
    return _redact(value)[0]


def was_redacted(value: str) -> bool:
    """Return whether `redact_url` masked or dropped anything in `value`."""
    return _redact(value)[1]


def scrub_secrets(text: str, *secrets: str | None) -> str:
    """Replace literal occurrences of each secret in `text` with `REDACTED`.

    Defense in depth for text we don't fully control -- most commonly the
    `str()` of an exception raised by an underlying driver (e.g. DuckDB's
    postgres extension embeds the *raw* connection string, password
    included, in its own connection-failure message). Pass the credential(s)
    actually used to connect (a password, a token, ...) and any verbatim
    occurrence in `text` is stripped, regardless of where it came from.

    Empty/`None` secrets are ignored (so callers can pass an optional token
    without an `if` guard).
    """
    scrubbed = text
    for secret in secrets:
        if secret:
            scrubbed = scrubbed.replace(secret, REDACTED)
    return scrubbed
