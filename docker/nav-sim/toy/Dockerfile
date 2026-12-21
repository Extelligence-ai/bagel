# The toy simulator image: a seeded unicycle and the shim in front of it. Stage the build
# folder with
#   python scripts/stage_nav_sim.py toy OUTPUT_DIR
# which adds shim.py, yamlpath.py and the knob catalogue next to this file.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
# Everything the run needs is baked in: the trial runner passes nothing but its own variables,
# the root is read-only and only /tmp is writable.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp/home \
    BAGEL_NAV_WORK=/tmp/nav \
    BAGEL_NAV_BASELINE=/opt/bagel-nav/baseline.yaml \
    BAGEL_NAV_KNOBS=/opt/bagel-nav/nav-knobs.json \
    BAGEL_NAV_LAUNCH="python /opt/bagel-nav/toy_sim.py"
RUN pip install --no-cache-dir mcap==1.3.0 mcap-ros2-support==0.5.5 lz4==4.4.4 zstandard==0.23.0 PyYAML==6.0.2
COPY shim.py yamlpath.py toy_sim.py baseline.yaml nav-knobs.json /opt/bagel-nav/
RUN chmod -R a+rX /opt/bagel-nav
CMD ["python", "/opt/bagel-nav/shim.py"]
