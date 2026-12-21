"""Write the sample's world and robot files from the installed TurtleBot3 simulation package.

Run once while the image is built. Nothing upstream is kept in the repository: this reads
the installed ``nav2_minimal_tb3_sim`` files and writes our variants into ``OUT``:

* ``worlds/tb3_sandbox.sdf``: the sandbox world, headless.
* ``robot.sdf``: the TurtleBot3 Waffle without its depth camera (nothing reads it, and
  rendering it costs CPU), plus a ground-truth odometry publisher
  (``/ground_truth/odom``, the true pose in the world frame, which is the map frame).

python3 make_assets.py OUT
"""

import os
import subprocess
import sys
import xml.etree.ElementTree as ET

SHARE = "/opt/ros/jazzy/share/nav2_minimal_tb3_sim"

GROUND_TRUTH = """
<plugin filename="gz-sim-odometry-publisher-system" name="gz::sim::systems::OdometryPublisher">
  <odom_frame>map</odom_frame>
  <robot_base_frame>base_footprint</robot_base_frame>
  <odom_topic>/ground_truth/odom</odom_topic>
  <tf_topic>/ground_truth/tf</tf_topic>
  <dimensions>2</dimensions>
  <odom_publish_frequency>30</odom_publish_frequency>
</plugin>
"""


def xacro(path: str, *args: str) -> ET.Element:
    """Expand an installed xacro file."""
    command = ["xacro", path, *args]
    text = subprocess.run(command, check=True, capture_output=True, text=True).stdout  # noqa: S603 -- build time, installed files
    return ET.fromstring(text)  # noqa: S314 -- the image's own installed package files


def write(root: ET.Element, path: str) -> None:
    """Write an SDF file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ET.ElementTree(root).write(path, encoding="unicode", xml_declaration=True)


def robot() -> ET.Element:
    """Return the Waffle without its depth camera, with ground truth."""
    root = xacro(f"{SHARE}/urdf/gz_waffle.sdf.xacro", "namespace:=")
    for link in root.iter("link"):
        for sensor in list(link.findall("sensor")):
            if sensor.get("type") == "depth":
                link.remove(sensor)
    model = root.find("model")
    model.append(ET.fromstring(GROUND_TRUTH))  # noqa: S314 -- our constant
    lidars = [s for s in root.iter("sensor") if s.get("type") == "gpu_lidar"]
    if len(lidars) != 1:
        raise SystemExit("expected one gpu_lidar on the robot")
    return root


def world() -> ET.Element:
    """Return the sandbox world, headless."""
    return xacro(f"{SHARE}/worlds/tb3_sandbox.sdf.xacro", "headless:=true")


def main() -> int:
    """Write the files into the folder named on the command line."""
    out = sys.argv[1]
    write(robot(), os.path.join(out, "robot.sdf"))
    write(world(), os.path.join(out, "worlds", "tb3_sandbox.sdf"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
