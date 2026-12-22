# One simulated fleet robot's ROS side: the TurtleBot3 sample's Gazebo Harmonic world,
# robot and Nav2 stack (docker/nav-sim/tb3), driven around a patrol without end, recorded
# into rotated MCAP segments, with rosbridge for the robot's Bagel. The same image runs a
# replay robot (replay_robot.sh, docker/fleet-sim/compose.replay.yaml). Build from the
# repository root (docker/fleet-sim/compose.yaml does):
#   docker build -f docker/fleet-sim/Dockerfile -t bagel-fleet-sim-tb3 .
# Same base and packages as docker/nav-sim/tb3/Dockerfile, plus rosbridge.
FROM ros:jazzy-ros-base@sha256:72ddfbf080e5aa3f12270626523dbfd8f38a2becb494ef19d40850196bf33adb
# The ROS apt repository keeps only its current builds, so versions are not pinned.
# hadolint ignore=DL3008
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       ros-jazzy-navigation2 \
       ros-jazzy-nav2-bringup \
       ros-jazzy-nav2-minimal-tb3-sim \
       ros-jazzy-ros-gz \
       ros-jazzy-rosbag2-storage-mcap \
       ros-jazzy-rosbridge-server \
       libegl-mesa0 libgl1-mesa-dri \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp/home \
    ROS_LOG_DIR=/tmp/ros \
    XDG_RUNTIME_DIR=/tmp/xdg \
    ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST \
    GZ_IP=127.0.0.1 \
    GZ_PARTITION=bagel-fleet-sim \
    GZ_SIM_RESOURCE_PATH=/opt/ros/jazzy/share/nav2_minimal_tb3_sim/models:/opt/ros/jazzy/share \
    RCUTILS_LOGGING_BUFFERED_STREAM=1 \
    BAGEL_NAV_HOME=/opt/bagel-nav \
    BAGEL_NAV_WORK=/tmp/nav \
    FLEET_SIM_RECORD_DIR=/recordings
COPY docker/nav-sim/tb3/make_assets.py /opt/bagel-nav/
RUN bash -c "source /opt/ros/jazzy/setup.bash && python3 /opt/bagel-nav/make_assets.py /opt/bagel-nav"
COPY docker/nav-sim/tb3/run_sample.py \
     docker/nav-sim/tb3/config/nav2_params.yaml \
     docker/nav-sim/tb3/config/bridge.yaml \
     docker/nav-sim/tb3/config/recorder_qos.yaml \
     /opt/bagel-nav/
COPY docker/nav-sim/tb3/launch/sample.launch.py /opt/bagel-nav/launch/
COPY docker/fleet-sim/live_robot.py docker/fleet-sim/live_robot.sh \
     docker/fleet-sim/replay_robot.py docker/fleet-sim/replay_robot.sh /opt/bagel-nav/
RUN chmod -R a+rX /opt/bagel-nav \
    && chmod a+x /opt/bagel-nav/live_robot.sh /opt/bagel-nav/replay_robot.sh \
    && mkdir -p /recordings
# Live: healthy once Nav2 is active, AMCL has a pose, the recorder runs and rosbridge
# listens. Replay: once rosbridge listens and the first file plays.
HEALTHCHECK --interval=10s --timeout=5s --start-period=600s --retries=3 \
    CMD test -f /tmp/nav/ready
ENTRYPOINT []
CMD ["/opt/bagel-nav/live_robot.sh"]
