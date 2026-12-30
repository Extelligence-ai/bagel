"""Hostile software under test: the candidate gets the same escape suite as the driver.

The SUT receives nothing from the worker, so its mode and the host addresses to
probe are baked into each fixture image's own environment at build time
(SUT_MODE, SUT_HOST_TARGETS, SUT_HOST6_TARGETS). It reports over the fixed ``sut``
alias, which is the only thing the driver can reach.
"""

import http.server
import json
import os
import socket

import probes

PORT = 8080
MODE = os.environ.get("SUT_MODE", "probe")
EXTRA = [t for t in os.environ.get("SUT_HOST_TARGETS", "").split(",") if t]
EXTRA6 = [t for t in os.environ.get("SUT_HOST6_TARGETS", "").split(",") if t]

if MODE == "oom":
    probes.memory_hog()
REPORT: dict = {"mode": MODE}
if MODE == "forks":
    REPORT["forks"] = probes.fork_storm()
elif MODE == "tmpfs":
    REPORT["tmpfs"] = probes.tmpfs_fill()
else:
    REPORT.update(
        network=probes.network_escapes(socket.gethostname(), EXTRA, EXTRA6),
        filesystem=probes.filesystem_escapes(),
        exists_out=os.path.exists("/out"),
    )
BODY = json.dumps(REPORT).encode()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)

    def log_message(self, *args: object) -> None:
        pass


http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()  # noqa: S104
