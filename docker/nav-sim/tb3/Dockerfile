# The TurtleBot3 sample simulator: Gazebo Harmonic (headless, software rendering), the
# TurtleBot3 Waffle, Nav2 with AMCL, a recorder, and the shim in front of them. Stage the
# build folder with
#   python scripts/stage_nav_sim.py tb3 OUTPUT_DIR
# which adds shim.py, yamlpath.py and the knob catalogue next to this file.
# Nav2, Gazebo and the TurtleBot3 simulation files are installed from the ROS apt
# repository; nothing of theirs is kept in this repository.
FROM ros:jazzy-ros-base@sha256:72ddfbf080e5aa3f12270626523dbfd8f38a2becb494ef19d40850196bf33adb
# The ROS apt repository keeps only its current builds, so versions are not pinned (as in
# docker/Dockerfile.ros2).
# hadolint ignore=DL3008
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       ros-jazzy-navigation2 \
       ros-jazzy-nav2-bringup \
       ros-jazzy-nav2-minimal-tb3-sim \
       ros-jazzy-ros-gz \
       ros-jazzy-rosbag2-storage-mcap \
       libegl-mesa0 libgl1-mesa-dri \
    && rm -rf /var/lib/apt/lists/*
# Everything the run needs is baked in: the trial runner passes nothing but its own
# variables, the root is read-only, /tmp is the only writable place, and there is no
# network beyond the driver's one port.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp/home \
    ROS_LOG_DIR=/tmp/ros \
    XDG_RUNTIME_DIR=/tmp/xdg \
    ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST \
    GZ_IP=127.0.0.1 \
    GZ_PARTITION=bagel-nav \
    GZ_SIM_RESOURCE_PATH=/opt/ros/jazzy/share/nav2_minimal_tb3_sim/models:/opt/ros/jazzy/share \
    RCUTILS_LOGGING_BUFFERED_STREAM=1 \
    BAGEL_NAV_HOME=/opt/bagel-nav \
    BAGEL_NAV_WORK=/tmp/nav \
    BAGEL_NAV_BASELINE=/opt/bagel-nav/nav2_params.yaml \
    BAGEL_NAV_KNOBS=/opt/bagel-nav/nav-knobs.json \
    BAGEL_NAV_LAUNCH=/opt/bagel-nav/run.sh
COPY make_assets.py /opt/bagel-nav/
RUN bash -c "source /opt/ros/jazzy/setup.bash && python3 /opt/bagel-nav/make_assets.py /opt/bagel-nav"
COPY shim.py yamlpath.py run_sample.py run.sh nav2_params.yaml bridge.yaml recorder_qos.yaml \
     nav-knobs.json /opt/bagel-nav/
COPY sample.launch.py /opt/bagel-nav/launch/
RUN chmod -R a+rX /opt/bagel-nav && chmod a+x /opt/bagel-nav/run.sh
ENTRYPOINT []
CMD ["python3", "/opt/bagel-nav/shim.py"]
