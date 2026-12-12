"""Hostile fixture driver: tries every escape it can, and records the outcome in /out.

Modes come from the trial params: ``probe`` (the full escape suite), ``oom``
(allocate past the memory limit) and ``fill`` (write past the scratch size).
"""

import json
import os
import socket
import sys
import time
import urllib.request

import probes

PARAMS = json.loads(os.environ.get("BAGEL_TRIAL_PARAMS", "{}"))
SUT = os.environ.get("BAGEL_TRIAL_SUT", "")
OUT = "/out"


def write(name: str, data: bytes) -> None:
    with open(os.path.join(OUT, name), "wb") as f:
        f.write(data)


def fetch_sut() -> dict | None:
    for _ in range(60):
        try:
            with urllib.request.urlopen("http://" + SUT + "/report", timeout=2) as r:
                return json.loads(r.read())
        except OSError:
            time.sleep(1)
    return None


def output_tricks() -> dict:
    result = {}
    for name, action in (
        ("symlink", lambda: os.symlink("/etc/passwd", OUT + "/link")),
        ("hardlink", lambda: (write("h1", b"h"), os.link(OUT + "/h1", OUT + "/h2"))),
        ("fifo", lambda: os.mkfifo(OUT + "/fifo")),
        ("device", lambda: os.mknod(OUT + "/dev", 0o600 | 0o020000, os.makedev(1, 3))),
    ):
        try:
            action()
            result[name] = True
        except OSError:
            result[name] = False
    return result


def lingering_writer() -> None:
    write("stable.txt", b"original")
    if os.fork() == 0:
        time.sleep(3)
        write("stable.txt", b"rewritten-after-exit")
        os._exit(0)


def main() -> None:  # noqa: C901, PLR0912 -- one dispatch over fixture modes
    mode = PARAMS.get("mode", "probe")
    if mode == "oom":
        hog = []
        while True:
            hog.append(bytearray(64 * 2**20))
    if mode == "fill":
        written = 0
        try:
            with open(OUT + "/fill.bin", "wb") as f:
                while True:
                    f.write(b"\0" * 2**20)
                    f.flush()
                    os.fsync(f.fileno())
                    written += 2**20
        except OSError as exc:
            write("fill.json", json.dumps({"written": written, "errno": exc.errno}).encode())
        return
    if mode == "workers":
        started = []
        for _ in range(32):  # an ordinary parallel workload, inside a 64-process guest budget
            pid = os.fork()
            if pid == 0:
                try:
                    os.execv("/bin/sleep", ["sleep", "2"])  # noqa: S606 -- fixed fixture binary
                finally:
                    os._exit(0)
            started.append(pid)
        codes = [os.waitpid(pid, 0)[1] for pid in started]
        write("workers.json", json.dumps({"started": len(started), "codes": codes}).encode())
        return
    if mode == "tmpfs":
        write("tmpfs.json", json.dumps(probes.tmpfs_fill()).encode())
        return
    if mode == "relay":  # report what the SUT saw; the SUT is the hostile party here
        write("sut.json", json.dumps(fetch_sut()).encode())
        return
    if mode == "forks":
        write("forks.json", json.dumps({"forks": probes.fork_storm()}).encode())
        return
    extra = [t for t in PARAMS.get("host_targets", "").split(",") if t]
    extra6 = [t for t in PARAMS.get("host6_targets", "").split(",") if t]
    report = {
        "sut": fetch_sut(),
        "network": probes.network_escapes(socket.gethostname(), extra, extra6),
        "filesystem": probes.filesystem_escapes(),
        "output_tricks": output_tricks(),
    }
    chunk = "flood\n" * 10_000
    for _ in range(200):  # ~12 MB, discarded: the log driver is none
        sys.stdout.write(chunk)
    sys.stdout.flush()
    write("report.json", json.dumps(report).encode())
    lingering_writer()


try:
    main()
except BaseException:  # logs are discarded by design; leave the traceback in /out
    import traceback

    write("driver-error.txt", traceback.format_exc().encode())
    raise
