#!/usr/bin/env python3
"""Write Golioth-shaped sample telemetry into an InfluxDB 3 database.

Stand-in for a Golioth Pipeline so the Bagel half of doc/runbooks/golioth.md
can be run without a Golioth account. It mimics what Golioth's `influxdb`
pipeline destination writes: a v2-style write
(`POST /api/v2/write?bucket=...&org=...&precision=ns`, `Authorization: Token`),
one measurement, `device_id` and `project_id` as tags, nested JSON flattened
to dotted field names, and numbers sent without an integer suffix.

Standard library only. Example (local InfluxDB 3 Core without auth):

    python3 examples/golioth/write_sample_telemetry.py

    python3 examples/golioth/write_sample_telemetry.py \
        --url https://influx.example.com:8181 --token "$INFLUXDB_TOKEN" \
        --bucket device_data --measurement env --hours 12
"""

import argparse
import math
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PROJECT_ID = "sample-fleet"
# (device_id, temperature offset in C, drift in C per hour, battery start in mV)
DEVICES = [
    ("dev-a1", 0.0, 0.0, 4100),
    ("dev-b2", 1.0, 0.0, 4050),
    ("dev-c3", -0.5, 0.0, 3980),
    ("dev-d4", 0.5, 1.2, 3900),  # runs hotter and hotter: the "outlier"
]


def line_protocol(measurement, device_id, project_id, fields, ts_ns):
    """Format like Golioth: tags first, dotted field names, no `i` suffix."""
    body = ",".join(f"{k}={v:g}" for k, v in fields.items())
    return f"{measurement},device_id={device_id},project_id={project_id} {body} {ts_ns}"


def generate(measurement, hours, step_s, seed):
    rng = random.Random(seed)
    now = time.time()
    n = int(hours * 3600 / step_s)
    lines = []
    for i in range(n):
        t = now - (n - i) * step_s
        hours_in = i * step_s / 3600
        for device_id, offset, drift, batt in DEVICES:
            temp = 22 + offset + drift * hours_in + 2 * math.sin(i / 20) + rng.gauss(0, 0.2)
            hum = 45 - 0.8 * (temp - 22) + rng.gauss(0, 0.8)
            fields = {
                "temp": round(temp, 2),
                "hum": round(hum, 2),
                # Golioth flattens nested JSON ({"battery": {"mv": ...}}) with dots.
                "battery.mv": round(batt - 0.8 * hours_in * 10 + rng.gauss(0, 3)),
            }
            lines.append(line_protocol(measurement, device_id, PROJECT_ID, fields, int(t * 1e9)))
    return lines


def write(url, token, bucket, org, lines, batch=5000):
    query = urllib.parse.urlencode({"bucket": bucket, "org": org, "precision": "ns"})
    endpoint = f"{url.rstrip('/')}/api/v2/write?{query}"
    for start in range(0, len(lines), batch):
        data = "\n".join(lines[start : start + batch]).encode()
        req = urllib.request.Request(endpoint, data=data, method="POST")
        if token:
            req.add_header("Authorization", f"Token {token}")
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status not in (200, 204):
                raise RuntimeError(f"unexpected status {resp.status}")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--url", default="http://localhost:8181")
    p.add_argument("--token", default="", help="omit for an InfluxDB started with --without-auth")
    p.add_argument("--bucket", default="device_data", help="InfluxDB 3 database name")
    p.add_argument("--org", default="golioth", help="ignored by InfluxDB 3, required by v2 clients")
    p.add_argument("--measurement", default="env", help="becomes a Bagel topic")
    p.add_argument("--hours", type=float, default=6.0, help="how far back the data reaches")
    p.add_argument("--step", type=int, default=300, help="seconds between samples")
    p.add_argument("--seed", type=int, default=7)
    a = p.parse_args()
    lines = generate(a.measurement, a.hours, a.step, a.seed)
    try:
        write(a.url, a.token, a.bucket, a.org, lines)
    except urllib.error.HTTPError as e:
        sys.exit(f"write failed: HTTP {e.code}: {e.read().decode(errors='replace')}")
    except urllib.error.URLError as e:
        sys.exit(f"write failed: {e.reason}")
    print(f"wrote {len(lines)} points for {len(DEVICES)} devices to {a.bucket}/{a.measurement}")
    print(f"sample line: {lines[0]}")


if __name__ == "__main__":
    main()
