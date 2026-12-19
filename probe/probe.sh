#!/bin/bash
# Run inside the probe container: start the stock headless TB3 sim, measure /scan rate and RTF.
source /opt/ros/jazzy/setup.bash
mkdir -p $HOME $ROS_LOG_DIR $XDG_RUNTIME_DIR
ros2 launch nav2_bringup tb3_simulation_launch.py headless:=True use_rviz:=False > /tmp/launch.log 2>&1 &
sleep ${WARM:-90}
python3 - <<'PY'
import time, rclpy
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import LaserScan
from rosgraph_msgs.msg import Clock
rclpy.init(); n = Node('probe')
scans=[]; clocks=[]
n.create_subscription(LaserScan,'/scan',lambda m: scans.append((time.monotonic(), m.header.stamp.sec+m.header.stamp.nanosec*1e-9)),qos_profile_sensor_data)
n.create_subscription(Clock,'/clock',lambda m: clocks.append((time.monotonic(), m.clock.sec+m.clock.nanosec*1e-9)),10)
end=time.monotonic()+20
while time.monotonic()<end: rclpy.spin_once(n,timeout_sec=0.1)
w = clocks[-1][0]-clocks[0][0] if len(clocks)>1 else 0
s = clocks[-1][1]-clocks[0][1] if len(clocks)>1 else 0
print(f"PROBE scans={len(scans)} wall_hz={len(scans)/20:.2f} sim_hz={(len(scans)/s) if s else 0:.2f} rtf={(s/w) if w else 0:.3f}")
PY
grep -iE "error|egl|ogre|render|fail" /tmp/launch.log | sort | uniq -c | sort -rn | head -25
