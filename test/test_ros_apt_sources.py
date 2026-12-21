"""ROS images must not depend on snapshots.ros.org for apt.

The upstream EOL base images (ros:noetic, ros:iron-ros-core) ship an apt source
for http://snapshots.ros.org/<distro>/final, which has answered 403 for every
path since 2026-12-18, so the first `apt-get update` fails and the image does
not build. packages.ros.org still serves the same final builds, so each ROS
Dockerfile swaps the snapshot source for packages.ros.org before it runs apt.
"""

import pathlib
import re

ROS_DOCKERFILES = [
    path
    for path in sorted(pathlib.Path("docker").glob("Dockerfile.*"))
    if re.search(r"^FROM ros:", path.read_text(encoding="utf-8"), re.MULTILINE)
]


def _before_first_apt_get(path: pathlib.Path) -> str:
    text = path.read_text(encoding="utf-8")
    first_apt = text.index("apt-get ")
    return text[:first_apt]


def test_ros_dockerfiles_are_found() -> None:
    names = {path.name for path in ROS_DOCKERFILES}
    assert {"Dockerfile.ros1", "Dockerfile.ros2"} <= names


def test_snapshot_source_is_replaced_before_the_first_apt_get() -> None:
    offenders = []
    for path in ROS_DOCKERFILES:
        head = _before_first_apt_get(path)
        for needle, why in (
            ("-snapshots.list", "snapshots.ros.org apt source not removed"),
            ("rosdistro/master/ros.key", "packages.ros.org signing key not installed"),
            ("packages.ros.org", "packages.ros.org apt source not added"),
        ):
            if needle not in head:
                offenders.append(f"{path}: {why} before the first apt-get")
    assert not offenders, "\n".join(offenders)


def test_no_dockerfile_adds_a_snapshots_ros_org_source() -> None:
    offenders = [
        str(path)
        for path in sorted(pathlib.Path("docker").glob("Dockerfile.*"))
        if re.search(r"deb [^\n]*snapshots\.ros\.org", path.read_text(encoding="utf-8"))
    ]
    assert not offenders, offenders


def test_ros2_pin_keeps_the_final_snapshot_versions() -> None:
    # The snapshot never changed; packages.ros.org keeps updating its
    # distro-independent tools, so without a pin `apt-get upgrade` would.
    head = _before_first_apt_get(pathlib.Path("docker/Dockerfile.ros2"))
    assert "Pin: origin packages.ros.org" in head
    priority = re.search(r"Pin-Priority: (\d+)", head)
    assert priority and int(priority.group(1)) < 100
