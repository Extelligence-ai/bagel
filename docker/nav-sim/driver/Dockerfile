# The driver for a navigation simulator. Stage the build folder with
#   python scripts/stage_nav_sim.py toy OUTPUT_DIR
# which adds the knob catalogue (trial-params.schema.json, nav-knobs.json) next to this file.
FROM python:3.12-alpine
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY driver.py /app/driver.py
COPY trial-params.schema.json nav-knobs.json /bagel/
RUN chmod -R a+rX /app /bagel
CMD ["python", "/app/driver.py"]
