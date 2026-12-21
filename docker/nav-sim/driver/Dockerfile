# The driver for a navigation simulator. Stage the build folder with
#   python scripts/stage_nav_sim.py toy OUTPUT_DIR
# which adds the knob catalogue (trial-params.schema.json, nav-knobs.json) next to this file.
FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY driver.py /app/driver.py
COPY trial-params.schema.json nav-knobs.json /bagel/
RUN chmod -R a+rX /app /bagel
CMD ["python", "/app/driver.py"]
