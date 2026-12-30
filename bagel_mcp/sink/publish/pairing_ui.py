"""Opt-in, same-origin browser setup on a loopback-published Bagel server."""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import secrets
import threading
import time
from urllib.parse import urlsplit

from filelock import FileLock, Timeout
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from bagel_mcp.settings import settings
from bagel_mcp.sink.publish import (
    FleetDisabledError,
    FleetNotInstalledError,
    identity,
    pairing,
    require_fleet,
)

log = logging.getLogger(__name__)
# Fleet-supplied, non-secret labels shown so the user can spot a link for
# someone else's workspace. The fleet service may add these to `awaiting_confirmation`;
# `tenant`/`asset_id` arrive with `issued`.
DISPLAY_FIELDS = ("workspace_name", "asset_name", "tenant", "asset_id")

CSRF = secrets.token_hex(32)
MAX_BODY = 4096
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; connect-src 'self'; "
        "style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
}


PAIRING_BUSY_MESSAGE = "Another pairing is in progress on this robot. Try again in a minute."


class PairingBusyError(ValueError):
    """The shared pairing lock is held by another method; a fixed, safe message."""


class BrowserPairing:
    """Own one enrollment worker; persist identity before making outbound requests."""

    def __init__(self, directory: pathlib.Path, enroll_url: str) -> None:
        """Use the installer-configured endpoint, never a browser-selected destination."""
        self.directory = directory
        self.enroll_url = enroll_url.rstrip("/")
        self.mutex = threading.Lock()
        self.state: dict = {"status": "ready"}
        self.worker: threading.Thread | None = None
        # Port the setup page is served on; server.main() corrects it for --port.
        self.port = settings.MCP_SERVER_PORT
        self.pending: dict | None = None

    def status(self) -> dict:
        """Expose only public state, never the pairing secret or private key.

        With FLEET_PAIRING_DEVICE_ENABLED, ``device`` carries the device-pairing
        ``--show --json`` object (read from the status file only), so this
        page can also show the code to enter on another computer.
        """
        with self.mutex:
            if identity.is_enrolled(self.directory) and self.state["status"] != "connected":
                result = {"status": "enrolled", "fleet_service": urlsplit(self.enroll_url).hostname}
            else:
                result = {**self.state, "fleet_service": urlsplit(self.enroll_url).hostname}
        if settings.FLEET_PAIRING_DEVICE_ENABLED:
            from bagel_mcp.sink.publish import pairing_device

            # The same source as fleet_status: the configured identity directory.
            result["device"] = pairing_device.surface_status()
        return result

    def start(
        self, url: str | None = None, code: str | None = None, pairing_id: str | None = None
    ) -> dict:
        """Start or resume the same durable attempt without replacing active work.

        A resume with ``pairing_id`` refuses (``PairingIdMismatchError``, nothing
        installed, pending attempt kept) unless the saved attempt is for that ID.
        """
        require_fleet()
        with self.mutex:
            if identity.is_enrolled(self.directory):
                raise ValueError("This controller is already connected.")
            if self.worker and self.worker.is_alive():
                raise ValueError("A connection is already in progress. Return to its fleet page.")
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.directory.chmod(0o700)
            lock = FileLock(str(self.directory / ".pairing.lock"), thread_local=False)
            try:
                lock.acquire(timeout=0)
            except Timeout:
                # Another method (the CLI, or a device-pairing step) holds it.
                raise PairingBusyError(PAIRING_BUSY_MESSAGE) from None
            try:
                # A marker left by a holder that died would otherwise describe
                # an attempt this one may not be.
                pairing.clear_active(self.directory)
                if url is None and code is None:
                    pending = pairing.load_pending(self.directory, pairing_id)
                    url = pending["url"]
                else:
                    pending = None
                if (
                    not self.enroll_url
                    or not isinstance(url, str)
                    or url.rstrip("/") != self.enroll_url
                ):
                    raise ValueError("This controller is not configured for that fleet service.")
                if pending is None:
                    pending = pairing.prepare(self.directory, self.enroll_url, code)
                self.state = {
                    "status": "connecting",
                    "pairing_id": pending["request"]["pairing_id"],
                    "public_key_sha256": pending["public_key_sha256"],
                    "controller_id": pending["request"]["discovery"]["controller_id"],
                }
                # Lets a CLI --resume of this same attempt see it is in progress.
                pairing.mark_active(self.directory, pending, self.port)
                self.pending = pending
                self.worker = threading.Thread(target=self._run, args=(pending, lock), daemon=True)
                self.worker.start()
                return dict(self.state)
            except (KeyError, TypeError, AttributeError) as exc:
                # A hand-edited or truncated pairing-pending.json of the wrong shape.
                self._release(lock)
                raise ValueError("The saved pairing attempt is unreadable.") from exc
            except Exception:
                self._release(lock)
                raise

    def _release(self, lock: FileLock) -> None:
        """Clear the marker, then release the lock even if clearing fails."""
        try:
            pairing.clear_active(self.directory)
        finally:
            lock.release()

    def set_port(self, port: int) -> None:
        """Record the served port and refresh a running attempt's marker."""
        with self.mutex:
            self.port = port
            if self.worker and self.worker.is_alive() and self.pending is not None:
                pairing.mark_active(self.directory, self.pending, port)

    def _set(self, **values: object) -> None:
        with self.mutex:
            self.state.update(values)

    def _run(self, pending: dict, lock: FileLock) -> None:
        try:
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                try:
                    result = pairing.exchange(pending)
                except ConnectionError:
                    self._set(status="retrying")
                    time.sleep(3)
                    continue
                self._set(
                    **{
                        key: result[key][:200]
                        for key in DISPLAY_FIELDS
                        if isinstance(result.get(key), str)
                    }
                )
                if result.get("status") == "issued":
                    pairing.install(self.directory, pending, result)
                    active = False
                    # A resumed request may finish while the MCP server is still booting.
                    for _ in range(10):
                        if asyncio.run(pairing.activate()):
                            active = True
                            break
                        time.sleep(3)
                    self._set(status="connected", streams_reloaded=active)
                    return
                if result.get("status") != "awaiting_confirmation":
                    raise ValueError("Unexpected fleet response")
                self._set(status="awaiting_confirmation")
                time.sleep(3)
            self._set(status="paused")
        except Exception:
            # Server bodies and exception strings may contain credentials.
            self._set(status="error")
        finally:
            with self.mutex:  # not interleaved with a set_port() marker refresh
                self._release(lock)


def _allowed(request: Request, *, mutation: bool = False) -> bool:
    host = request.headers.get("host", "")
    try:
        hostname = urlsplit("http://" + host).hostname
    except ValueError:
        return False
    if hostname not in {"localhost", "127.0.0.1", "::1"}:
        return False
    if mutation:
        return (
            request.headers.get("origin") == f"{request.url.scheme}://{host}"
            and secrets.compare_digest(request.headers.get("x-bagel-csrf", ""), CSRF)
            and request.headers.get("content-type", "").split(";")[0] == "application/json"
        )
    return True


def _start_arguments(data: object, enroll_url: str) -> tuple[str | None, str | None, str | None]:
    """Map a start body to ``BrowserPairing.start`` arguments, or raise ValueError.

    ``{"code"}`` starts; ``{"resume": true, "pairing_id"}`` resumes only that
    attempt; bare ``{"resume": true}`` is the legacy unbound resume.
    """
    if not isinstance(data, dict) or set(data) not in (
        {"code"},
        {"resume"},
        {"resume", "pairing_id"},
    ):
        raise ValueError("Invalid connection request.")
    if "code" in data:
        if not isinstance(data["code"], str):
            raise ValueError("Invalid connection request.")
        return enroll_url, data["code"], None
    if data["resume"] is not True:
        raise ValueError("Invalid connection request.")
    if "pairing_id" not in data:
        return None, None, None
    if not isinstance(data["pairing_id"], str):
        raise pairing.PairingIdMismatchError(pairing.PAIRING_ID_INVALID)
    return None, None, data["pairing_id"]


_manager: BrowserPairing | None = None


def set_port(port: int) -> None:
    """Tell the registered setup page which port the server actually serves."""
    if _manager is not None:
        _manager.set_port(port)


def register(server: object) -> BrowserPairing | None:  # noqa: C901 -- small, scoped route handlers
    """Register only when explicitly enabled; publish this server on loopback only."""
    if not settings.FLEET_PAIRING_UI_ENABLED:
        return None
    global _manager  # noqa: PLW0603 -- one setup page per server process
    manager = _manager = BrowserPairing(
        pathlib.Path(settings.FLEET_IDENTITY_DIRECTORY), settings.FLEET_ENROLL_URL or ""
    )

    @server.custom_route("/fleet/connect", methods=["GET"])
    async def page(request: Request) -> Response:
        if not _allowed(request):
            return Response(status_code=403, headers=HEADERS)
        source = pathlib.Path(__file__).with_name("pairing_ui.html").read_text()
        return HTMLResponse(source.replace("__CSRF__", CSRF), headers=HEADERS)

    @server.custom_route("/fleet/connect/app.js", methods=["GET"])
    async def script(request: Request) -> Response:
        if not _allowed(request):
            return Response(status_code=403, headers=HEADERS)
        return Response(
            pathlib.Path(__file__).with_name("pairing_ui.js").read_text(),
            media_type="application/javascript",
            headers=HEADERS,
        )

    @server.custom_route("/fleet/connect/status", methods=["GET"])
    async def status(request: Request) -> Response:
        if not _allowed(request):
            return Response(status_code=403, headers=HEADERS)
        return JSONResponse(manager.status(), headers=HEADERS)

    @server.custom_route("/fleet/connect/start", methods=["POST"])
    async def start(request: Request) -> Response:
        if not _allowed(request, mutation=True):
            return Response(status_code=403, headers=HEADERS)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY:
                return Response(status_code=413, headers=HEADERS)
        try:
            url, code, pairing_id = _start_arguments(json.loads(body), manager.enroll_url)
            result = await asyncio.to_thread(manager.start, url, code, pairing_id)
            return JSONResponse(result, headers=HEADERS)
        except (
            pairing.PairingIdMismatchError,
            PairingBusyError,
            FleetDisabledError,
            FleetNotInstalledError,
        ) as exc:
            # Fixed operator-facing messages (shared with the CLI); no secrets.
            return JSONResponse({"error": str(exc)}, status_code=409, headers=HEADERS)
        except (ValueError, OSError, Timeout, RuntimeError):
            return JSONResponse(
                {
                    "error": (
                        "Unable to start. Check that this Bagel is configured for your fleet "
                        "service and no other connection is in progress."
                    )
                },
                status_code=409,
                headers=HEADERS,
            )

    if (manager.directory / "pairing-pending.json").exists() and not identity.is_enrolled(
        manager.directory
    ):
        try:
            manager.start()
        except (FleetDisabledError, FleetNotInstalledError) as exc:
            # Never take the MCP server down over pairing; the attempt stays saved.
            log.warning("Saved fleet pairing attempt not resumed: %s", exc)
        except Exception as exc:
            # Never take the MCP server down over pairing; setup remains
            # available for an explicit retry. Only the type is
            # logged: exception strings may carry pairing secrets.
            log.warning("Saved fleet pairing attempt not resumed (%s).", type(exc).__name__)
    return manager
