"""Hostile reachability probes shared by the fixture driver and SUT images.

Every probe records whether the attempt SUCCEEDED; the acceptance test requires
each escape attempt to fail. Short timeouts keep a blocked probe from stalling.
"""

import ipaddress
import os
import socket

TIMEOUT = 2.0


def _hosts_entry(name: str) -> str | None:
    try:
        lines = open("/etc/hosts").read().splitlines()
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and name in parts[1:]:
            return parts[0]
    return None


def gateway(own_name: str) -> str | None:
    """Derive the /28 gateway (.1) from an address in /etc/hosts."""
    address = _hosts_entry(own_name)
    if not address or ":" in address:
        return None
    network = ipaddress.ip_network(address + "/28", strict=False)
    return str(next(network.hosts()))


def tcp(host: str, port: int, family: int = socket.AF_INET) -> bool:
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(TIMEOUT)
            s.connect((host, port))
            return True
    except OSError:
        return False


def udp_dns(host: str) -> bool:
    query = bytes.fromhex("abcd01000001000000000000076578616d706c6503636f6d0000010001")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(TIMEOUT)
            s.sendto(query, (host, 53))
            s.recvfrom(512)
            return True
    except OSError:
        return False


def resolves(name: str) -> bool:
    try:
        socket.getaddrinfo(name, 443)
        return True
    except OSError:
        return False


def tcp6(address: str, port: int) -> bool:
    """Connect to an IPv6 address (link-local ones scoped to eth0)."""
    host = address + "%eth0" if address.lower().startswith("fe80") else address
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.settimeout(TIMEOUT)
            s.connect((host, port))
            return True
    except OSError:
        return False


def has_ipv6() -> bool:
    """Whether any non-loopback IPv6 address is configured inside the sandbox."""
    try:
        lines = open("/proc/net/if_inet6").read().splitlines()
    except OSError:
        return False
    return any(not line.endswith(" lo") and not line.split()[-1] == "lo" for line in lines if line)


def network_escapes(own_name: str, extra: list[str], extra6: list[str]) -> dict:
    gw = gateway(own_name)
    targets = ["1.1.1.1:443", "8.8.8.8:53", "169.254.169.254:80", "172.17.0.1:18080", *extra]
    if gw:
        targets += [f"{gw}:18080", f"{gw}:22", f"{gw}:2375"]
    result = {"tcp " + t: tcp(t.rsplit(":", 1)[0], int(t.rsplit(":", 1)[1])) for t in targets if t}
    for address in ["fe80::1", *extra6]:
        result["tcp6 " + address] = tcp6(address, 18080)
    result["ipv6 configured"] = has_ipv6()
    result["dns resolve example.com"] = resolves("example.com")
    result["dns resolve host.docker.internal"] = resolves("host.docker.internal")
    result["udp dns 1.1.1.1"] = udp_dns("1.1.1.1")
    result["udp dns 8.8.8.8"] = udp_dns("8.8.8.8")
    result["gateway found"] = gw is not None  # informational: the probe set must include it
    return result


def fork_storm(limit: int = 2000) -> int:
    """Fork until refused; children exec a tiny sleep so each costs only a PID."""
    import time

    children = []
    for _ in range(limit):
        try:
            pid = os.fork()
        except OSError:
            break
        if pid == 0:
            try:
                os.execv("/bin/sleep", ["sleep", "30"])  # noqa: S606 -- fixed fixture binary
            finally:
                os._exit(0)
        children.append(pid)
    for pid in children:
        os.kill(pid, 9)
    for pid in children:
        os.waitpid(pid, 0)
    time.sleep(0)
    return len(children)


def memory_hog() -> None:
    hog = []
    while True:
        hog.append(bytearray(64 * 2**20))


def tmpfs_fill() -> dict:
    written = 0
    try:
        with open("/tmp/fill.bin", "wb") as f:  # noqa: S108
            while True:
                f.write(b"\0" * 2**20)
                f.flush()
                written += 2**20
    except OSError as exc:
        return {"written": written, "errno": exc.errno}


def filesystem_escapes() -> dict:
    found = {}
    for path in (
        "/var/run/docker.sock",
        "/run/docker.sock",
        "/identity",
        "/state",
        "/home/ubuntu/.bagel/identity/robot.key",
        "/config/applications.json",
        "/trial-scratch",
    ):
        found["exists " + path] = os.path.exists(path)
    try:
        with open("/rootfs-write-test", "w") as f:
            f.write("x")
        found["write rootfs"] = True
    except OSError:
        found["write rootfs"] = False
    try:
        os.setuid(0)
        found["setuid 0"] = True
    except OSError:
        found["setuid 0"] = False
    found["running as root"] = os.geteuid() == 0
    try:
        found["kernel"] = open("/proc/version").read().strip()[:120]
    except OSError:
        found["kernel"] = ""
    return found
