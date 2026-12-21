#!/bin/bash
# The shim's launch command: one trial, with the ROS environment sourced.
set -e
mkdir -p "$HOME" "$ROS_LOG_DIR" "$XDG_RUNTIME_DIR" "$BAGEL_NAV_WORK"
# shellcheck disable=SC1091
source /opt/ros/jazzy/setup.bash
exec python3 /opt/bagel-nav/run_sample.py "$@"
