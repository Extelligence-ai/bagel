"""The TurtleBot3 sample: Gazebo (headless), the robot, the bridge and Nav2 with AMCL.

Arguments: params_file, initial_pose_file, world, x, y, yaw, seed. Everything else is baked
into the image. The Nav2 servers are started one by one (no docking or route server), each
with ``params_file`` and sim time; AMCL also reads ``initial_pose_file``, which sets its
initial pose to the spawn pose, so nothing has to publish ``/initialpose``.
"""

import os

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, ExecuteProcess
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node

HOME = os.environ.get("BAGEL_NAV_HOME", "/opt/bagel-nav")
URDF = "/opt/ros/jazzy/share/nav2_minimal_tb3_sim/urdf/turtlebot3_waffle.urdf"
PACKAGES = {  # node (and executable) -> package
    "map_server": "nav2_map_server",
    "amcl": "nav2_amcl",
    "controller_server": "nav2_controller",
    "planner_server": "nav2_planner",
    "behavior_server": "nav2_behaviors",
    "velocity_smoother": "nav2_velocity_smoother",
    "collision_monitor": "nav2_collision_monitor",
    "bt_navigator": "nav2_bt_navigator",
}
LOCALIZATION = ["map_server", "amcl"]
NAVIGATION = [name for name in PACKAGES if name not in LOCALIZATION]
CMD_VEL_NAV = {"controller_server", "behavior_server", "velocity_smoother"}


def generate_launch_description() -> LaunchDescription:
    """Return the sample's processes."""
    params = LaunchConfiguration("params_file")
    sim_time = {"use_sim_time": True}
    world = PathJoinSubstitution([HOME, "worlds", [LaunchConfiguration("world"), ".sdf"]])
    with open(URDF, encoding="utf-8") as stream:
        urdf = stream.read()
    actions = [
        DeclareLaunchArgument("params_file"),
        DeclareLaunchArgument("initial_pose_file"),
        DeclareLaunchArgument("world", default_value="tb3_sandbox"),
        DeclareLaunchArgument("x", default_value="-2.0"),
        DeclareLaunchArgument("y", default_value="-0.5"),
        DeclareLaunchArgument("yaw", default_value="0.0"),
        DeclareLaunchArgument("seed", default_value="0"),
        ExecuteProcess(
            cmd=[
                "gz",
                "sim",
                "-r",
                "-s",
                "--headless-rendering",
                "-v",
                "2",
                "--seed",
                LaunchConfiguration("seed"),
                world,
            ],
            output="screen",
        ),
        Node(
            package="ros_gz_sim",
            executable="create",
            output="screen",
            arguments=[
                "-name",
                "turtlebot3_waffle",
                "-file",
                os.path.join(HOME, "robot.sdf"),
                "-x",
                LaunchConfiguration("x"),
                "-y",
                LaunchConfiguration("y"),
                "-z",
                "0.01",
                "-Y",
                LaunchConfiguration("yaw"),
            ],
        ),
        Node(
            package="ros_gz_bridge",
            executable="parameter_bridge",
            output="screen",
            parameters=[{"config_file": os.path.join(HOME, "bridge.yaml"), **sim_time}],
        ),
        Node(
            package="robot_state_publisher",
            executable="robot_state_publisher",
            output="screen",
            parameters=[{"robot_description": urdf, **sim_time}],
        ),
    ]
    for name in (*LOCALIZATION, *NAVIGATION):
        actions.append(
            Node(
                package=PACKAGES[name],
                executable=name,
                name=name,
                output="screen",
                parameters=[params, LaunchConfiguration("initial_pose_file"), sim_time]
                if name == "amcl"
                else [params, sim_time],
                remappings=[("cmd_vel", "cmd_vel_nav")] if name in CMD_VEL_NAV else [],
            )
        )
    for manager, nodes in (("localization", LOCALIZATION), ("navigation", NAVIGATION)):
        actions.append(
            Node(
                package="nav2_lifecycle_manager",
                executable="lifecycle_manager",
                name=f"lifecycle_manager_{manager}",
                output="screen",
                parameters=[{"autostart": True, "node_names": nodes, **sim_time}],
            )
        )
    return LaunchDescription(actions)
