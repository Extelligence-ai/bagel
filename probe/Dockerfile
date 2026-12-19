FROM ros:jazzy-ros-base
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ros-jazzy-navigation2 ros-jazzy-nav2-bringup ros-jazzy-nav2-minimal-tb3-sim \
    ros-jazzy-ros-gz ros-jazzy-rosbag2-storage-mcap libegl-mesa0 libgl1-mesa-dri libglx-mesa0 \
    && rm -rf /var/lib/apt/lists/*
