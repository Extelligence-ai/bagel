"""A small in-memory Docker stand-in for trial executor tests.

``inspect`` output is produced by parsing the executor's own ``docker create``
arguments the way the daemon reports them, so the tests also hold the create
arguments and the field-by-field verifier to each other.
"""

from __future__ import annotations

import io
import json
import tarfile

from bagel_mcp.sink.publish.trials.engine import EngineError

DRIVER = "registry.example.com/robotics/sim-drivers/pick@sha256:" + "a" * 64
SOFTWARE = "registry.example.com/robotics/pick-controller@sha256:" + "b" * 64


def inspect_from_args(args: list[str], container_id: str) -> dict:  # noqa: C901, PLR0912, PLR0915 -- flag table
    """Build the daemon's view of a container from ``docker create`` arguments."""
    host = {
        "Privileged": False,
        "ReadonlyRootfs": False,
        "CapDrop": None,
        "CapAdd": None,
        "SecurityOpt": None,
        "Sysctls": None,
        "Dns": [],
        "DnsSearch": [],
        "DnsOptions": [],
        "ExtraHosts": None,
        "Mounts": [],
        "Tmpfs": None,
        "UsernsMode": "",
        "PidMode": "",
        "UTSMode": "",
        "RestartPolicy": {"Name": "no"},
        "LogConfig": {"Type": "json-file"},
        "MaskedPaths": ["/proc/kcore", "/proc/keys", "/sys/firmware"],
        "ReadonlyPaths": ["/proc/bus", "/proc/sys"],
        "GroupAdd": None,
        "CgroupParent": "",
        "OomScoreAdj": 0,
        "ShmSize": 67108864,
        "Ulimits": None,
    }
    config = {"Env": [], "Labels": {}, "User": ""}
    mounts = []
    i = 1
    while i < len(args) - 1:
        flag = args[i]
        value = args[i + 1] if i + 1 < len(args) else None
        step = 2
        if flag == "--read-only":
            host["ReadonlyRootfs"], step = True, 1
        elif flag == "--name":
            name = value
        elif flag == "--label":
            key, _, val = value.partition("=")
            config["Labels"][key] = val
        elif flag == "--runtime":
            host["Runtime"] = value
        elif flag == "--cap-drop":
            host["CapDrop"] = [value]
        elif flag == "--security-opt":
            host["SecurityOpt"] = [*(host["SecurityOpt"] or []), value]
        elif flag == "--user":
            config["User"] = value
        elif flag == "--pids-limit":
            host["PidsLimit"] = int(value)
        elif flag == "--memory":
            host["Memory"] = int(value)
        elif flag == "--memory-swap":
            host["MemorySwap"] = int(value)
        elif flag == "--cpus":
            host["NanoCpus"] = round(float(value) * 1e9)
        elif flag == "--tmpfs":
            path, _, opts = value.partition(":")
            host["Tmpfs"] = {path: opts}
        elif flag == "--ulimit":
            name, _, rest = value.partition("=")
            soft, _, hard = rest.partition(":")
            host["Ulimits"] = [{"Name": name, "Soft": int(soft), "Hard": int(hard or soft)}]
        elif flag == "--shm-size":
            host["ShmSize"] = int(value)
        elif flag == "--log-driver":
            host["LogConfig"] = {"Type": value, "Config": {}}
        elif flag == "--cgroupns":
            host["CgroupnsMode"] = value
        elif flag == "--ipc":
            host["IpcMode"] = value
        elif flag == "--restart":
            host["RestartPolicy"] = {"Name": value}
        elif flag == "--network":
            host["NetworkMode"] = value
        elif flag == "--ip":
            pass
        elif flag == "--dns":
            host["Dns"].append(value)
        elif flag == "--dns-search":
            host["DnsSearch"].append(value)
        elif flag == "--dns-option":
            host["DnsOptions"].append(value)
        elif flag == "--sysctl":
            key, _, val = value.partition("=")
            host["Sysctls"] = {**(host["Sysctls"] or {}), key: val}
        elif flag == "--add-host":
            host["ExtraHosts"] = [*(host["ExtraHosts"] or []), value]
        elif flag == "--mount":
            spec = dict(part.partition("=")[::2] for part in value.split(","))
            read_only = "readonly" in value.split(",")
            host["Mounts"].append(
                {
                    "Type": spec["type"],
                    "Source": spec["src"],
                    "Target": spec["dst"],
                    "ReadOnly": read_only,
                }
            )
            mounts.append(
                {
                    "Type": spec["type"],
                    "Source": spec["src"],
                    "Destination": spec["dst"],
                    "RW": not read_only,
                }
            )
        elif flag == "--env":
            config["Env"].append(value)
        else:
            raise AssertionError("unexpected flag " + flag)
        i += step
    return {
        "Id": container_id,
        "Name": "/" + name,
        "Image": args[-1],
        "HostConfig": host,
        "Config": config,
        "Mounts": mounts,
        "State": {"Status": "created", "ExitCode": 0, "OOMKilled": False},
    }


class FakePull:
    def __init__(self, code: int = 0) -> None:
        self.code = code
        self.killed = False

    def poll(self) -> int | None:
        return self.code

    def kill(self) -> None:
        self.killed = True


def schema_tar(text: str) -> bytes:
    data = text.encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("trial-params.schema.json")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class FakeEngine:
    def __init__(self, schema_text: str) -> None:
        self.calls: list[list[str]] = []
        self.version = "28.5.1"
        self.components = ["Engine"]
        self.runtimes = {
            "runc": {"path": "runc"},
            "runsc": {"path": "/usr/local/bin/runsc", "runtimeArgs": ["--platform=systrap"]},
        }
        self.ncpu = 4
        self.security = ["name=seccomp,profile=builtin", "name=cgroupns"]
        self.schema = schema_tar(schema_text)
        self.images = {
            ref: {
                "Id": "sha256:" + ref[-64:].replace("a", "1").replace("b", "2"),
                "RepoDigests": [ref],
                "Config": {"Env": ["PATH=/usr/bin"], "Volumes": None},
            }
            for ref in (DRIVER, SOFTWARE)
        }
        self.containers: dict[str, dict] = {}
        self.networks: dict[str, dict] = {}
        self.pull_code = 0
        self.network_inhibit = "true"
        self.tamper = None  # callable(inspect_dict) applied to container inspects
        self.sticky = False  # containers survive rm
        self.fail_network_create = 0
        self.cgroup_root = None  # a Path: start() then creates each container's cgroup

    def oom_event(self, role: str, count: int = 1) -> None:
        for container in self.containers.values():
            if container["Config"]["Labels"].get("bagel.trial.role") == role:
                cgroup = self.cgroup_root / "system.slice" / f"docker-{container['Id']}.scope"
                (cgroup / "memory.events").write_text(f"oom 1\noom_kill {count}\n")

    def pids_hit(self, role: str, count: int = 7) -> None:
        for container in self.containers.values():
            if container["Config"]["Labels"].get("bagel.trial.role") == role:
                cgroup = self.cgroup_root / "system.slice" / f"docker-{container['Id']}.scope"
                (cgroup / "pids.events").write_text(f"max {count}\n")

    # Engine API ---------------------------------------------------------------------------

    def json(self, args: list[str], timeout: float = 60) -> object:
        self.calls.append(args)
        if args[0] == "version":
            return {"Version": self.version, "Components": [{"Name": n} for n in self.components]}
        if args[0] == "info":
            return {
                "OSType": "linux",
                "Architecture": "aarch64",
                "DockerRootDir": "/var/lib/docker",
                "SecurityOptions": self.security,
                "Runtimes": self.runtimes,
                "NCPU": self.ncpu,
            }
        raise AssertionError(args)

    def spawn(self, args: list[str]) -> FakePull:
        self.run(args, check=False)
        return FakePull(0)

    def pull(self, image: str, platform: str) -> FakePull:
        self.calls.append(["pull", image, platform])
        return FakePull(self.pull_code)

    def run_limited(self, args: list[str], limit: int, *, timeout: float = 60) -> bytes:
        self.calls.append(args)
        assert args[0] == "cp"
        if len(self.schema) > limit:
            raise EngineError("Docker output exceeded its limit: cp")
        return self.schema

    def inspect(self, kind: str, name: str, timeout: float = 60) -> dict | None:
        if kind == "image":
            return json.loads(json.dumps(self.images.get(name))) if name in self.images else None
        if kind == "network":
            return self.networks.get(name)
        found = self.containers.get(name)
        if found is None:
            return None
        value = json.loads(json.dumps(found))
        if self.tamper:
            self.tamper(value)
        return value

    def labelled(self, kind: str, label: str) -> list[str]:
        key, _, val = label.partition("=")
        pool = self.containers if kind == "container" else self.networks
        result = []
        for name, item in pool.items():
            labels = item["Config"]["Labels"] if kind == "container" else item["Labels"]
            if key in labels and (not val or labels[key] == val):
                result.append(name)
        return result

    def run(self, args: list[str], *, timeout: float = 60, check: bool = True) -> bytes:  # noqa: C901, PLR0912, PLR0915
        self.calls.append(args)
        if args[:2] == ["network", "create"]:
            if self.fail_network_create:
                self.fail_network_create -= 1
                raise EngineError("Docker operation failed: network create")
            name = args[-1]
            subnet = args[args.index("--subnet") + 1]
            labels = dict(
                args[i + 1].partition("=")[::2] for i, a in enumerate(args) if a == "--label"
            )
            self.networks[name] = {
                "Name": name,
                "Driver": "bridge",
                "Internal": "--internal" in args,
                "EnableIPv6": False,
                "Options": {"com.docker.network.bridge.inhibit_ipv4": self.network_inhibit},
                "IPAM": {"Config": [{"Subnet": subnet}]},
                "Labels": labels,
                "Containers": {},
            }
        elif args[0] == "pull":
            if args[-1] not in self.images:
                raise EngineError("Docker operation failed: pull")
        elif args[:2] == ["network", "rm"]:
            if not self.sticky:
                self.networks.pop(args[2], None)
        elif args[0] == "create":
            name = args[args.index("--name") + 1]
            if "--network" in args and args[args.index("--network") + 1] == "none":
                self.containers[name] = {
                    "Id": name,
                    "Config": {
                        "Labels": dict(
                            args[i + 1].partition("=")[::2]
                            for i, a in enumerate(args)
                            if a == "--label"
                        )
                    },
                    "State": {"Status": "created"},
                }
                return b""
            container = inspect_from_args(args, "id-" + name)
            image = next((i for i in self.images.values() if i["Id"] == args[-1]), {})
            # Like the daemon, the container environment starts from the image's own.
            container["Config"]["Env"] = [
                *image.get("Config", {}).get("Env", []),
                *container["Config"]["Env"],
            ]
            self.containers[name] = container
        elif args[0] == "start":
            container = self.containers[args[1]]
            if self.cgroup_root is not None:
                cgroup = self.cgroup_root / "system.slice" / f"docker-{container['Id']}.scope"
                cgroup.mkdir(parents=True, exist_ok=True)
                (cgroup / "pids.events").write_text("max 0\n")
            container["State"]["Status"] = "running"
            network = self.networks[container["HostConfig"]["NetworkMode"]]
            network["Containers"][container["Id"]] = {}
        elif args[0] == "kill":
            for name in args[1:]:
                # Like the daemon: killing a container that is not running changes nothing.
                if (
                    name in self.containers
                    and self.containers[name]["State"].get("Status") == "running"
                ):
                    self.containers[name]["State"] = {
                        "Status": "exited",
                        "ExitCode": 137,
                        "OOMKilled": False,
                        "Error": "",
                    }
                    container = self.containers[name]
                    network = self.networks.get(container["HostConfig"]["NetworkMode"])
                    if network:  # a stopped container leaves its network, as in Docker
                        network["Containers"].pop(container["Id"], None)
        elif args[0] == "stop":
            for name in args[3:]:
                if (
                    name in self.containers
                    and self.containers[name]["State"]["Status"] == "running"
                ):
                    self.containers[name]["State"]["Status"] = "exited"
        elif args[0] == "rm":
            if not self.sticky:
                for name in args[1:]:
                    if not name.startswith("--"):
                        container = self.containers.pop(name, None)
                        if container and container.get("HostConfig"):
                            net = self.networks.get(container["HostConfig"]["NetworkMode"])
                            if net:
                                net["Containers"].pop(container["Id"], None)
        else:
            raise AssertionError(args)
        return b""

    # Test helpers -------------------------------------------------------------------------

    def finish_driver(self, exit_code: int = 0, oom: bool = False, error: str = "") -> None:
        self.finish("driver", exit_code, oom, error)

    def finish(
        self,
        role: str,
        exit_code: int = 0,
        oom: bool = False,
        error: str = "",
        finished_at: str | None = None,
    ) -> None:
        for container in self.containers.values():
            if container["Config"]["Labels"].get("bagel.trial.role") == role:
                container["State"] = {
                    "Status": "exited",
                    "ExitCode": exit_code,
                    "OOMKilled": oom,
                    "Error": error,
                }
                if finished_at is not None:
                    container["State"]["FinishedAt"] = finished_at
                network = self.networks.get(container["HostConfig"]["NetworkMode"])
                if network:
                    network["Containers"].pop(container["Id"], None)
