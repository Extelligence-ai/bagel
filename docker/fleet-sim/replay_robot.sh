#!/bin/bash
# Start one replay robot with the ROS environment sourced.
set -e
rm -f /tmp/nav/ready
mkdir -p "$HOME" "$ROS_LOG_DIR" "$XDG_RUNTIME_DIR" "$BAGEL_NAV_WORK"
# shellcheck disable=SC1091
source /opt/ros/jazzy/setup.bash
exec python3 /opt/bagel-nav/replay_robot.py "$@"
