# Golioth device data (via InfluxDB 3)

[Golioth](https://golioth.io) is a device-management cloud for microcontroller
fleets. Devices send telemetry to Golioth, and Golioth
[Pipelines](https://docs.golioth.io/data-routing/) route it to a destination.
Bagel does not call Golioth's API. Instead, a Pipeline writes the telemetry into
an InfluxDB 3 database you run, and Bagel reads that database through its
existing [`influxdb://` source](./iot_influxdb.md). No Bagel code or plugin is
involved: every routed measurement becomes a topic, and every device is a
`device_id` value you can group and filter by.

```
device --/.s/env--> Golioth Pipeline --influxdb destination--> InfluxDB 3 <--influxdb://-- Bagel
```

**Next to Golioth's `tinymcp`**: [tinymcp](https://github.com/golioth/tinymcp)
is for live device control (it turns tool calls into RPCs on one device). Bagel
is for history and analysis across the fleet. They complement each other.

> **Status:** the Bagel half (InfluxDB 3 to Bagel) was run end to end against a
> local InfluxDB 3 Core, using data written the way Golioth's destination
> documents. The Golioth half (account, device, Pipeline, delivery to InfluxDB)
> follows Golioth's public docs and has not yet been run end to end.

## What you get, and what you don't

- Only data your Pipeline routes. If a message doesn't match the Pipeline's
  filter, it never reaches InfluxDB, and Bagel cannot see it.
- Streaming telemetry only. Device logs and LightDB State are not routed by this
  Pipeline, so Bagel does not see them.
- You run InfluxDB 3, and Golioth's cloud must be able to reach it (a public
  HTTPS URL). Golioth bills Pipeline traffic; see their pricing.
- Bagel reads InfluxDB over plain `http` today, so Influx Cloud and other
  HTTPS-only hosts do not work with Bagel.
- The setup that satisfies both sides: self-hosted InfluxDB 3 **Core** listening
  on `http` at a private address (for example `:8181`), with a TLS reverse proxy
  or tunnel (Caddy, nginx, Cloudflare Tunnel) in front of it that gives Golioth
  its public HTTPS URL. Golioth writes through the proxy; Bagel connects to the
  private `http` address directly.
- Retention, and InfluxDB 3 **Core**'s roughly 72 hour query window, are
  yours to manage (see the [InfluxDB notes](./iot_influxdb.md#notes-and-limits-v1)).

## 1. Golioth: project and device

In the [Golioth console](https://console.golioth.io): create a project, then add
a device (Devices, Add Device). Keep the device's **PSK ID** and **PSK**. A
laptop can stand in for the device in step 3. Create a Pipeline secret named
`INFLUXDB_TOKEN` under Credentials, Secrets, holding your InfluxDB token.

## 2. Golioth: Pipeline to InfluxDB

In the console, open Pipelines and add this (the shape follows Golioth's
[InfluxDB CBOR example](https://docs.golioth.io/data-routing/examples/influxdb-cbor)
and [`influxdb` destination](https://docs.golioth.io/data-routing/destinations/influxdb),
minus the CBOR step because we send JSON):

```yaml
filter:
  path: "/env"
  content_type: application/json
steps:
  - name: to-influx
    destination:
      type: influxdb
      version: v1
      parameters:
        url: https://influx.example.com            # the public HTTPS proxy/tunnel URL in front of InfluxDB
        token: $INFLUXDB_TOKEN
        bucket: device_data                    # becomes the database in the Bagel URL
        measurement: env                       # becomes the Bagel topic
```

Golioth injects `device_id` and `project_id` as **tags**, and flattens nested
JSON into dotted field names. Per Golioth's docs, `{"temp": 32, "sensor":
{"counter": 2}}` is written as:

```
temp,device_id=12345678987654321,project_id=my-first-project temp=32,sensor.counter=2 1556813561098000000
```

`measurement` is fixed per destination, so use one Pipeline (and one `path`)
per measurement you want as a Bagel topic.

## 3. Publish sample data (a laptop as the device)

Golioth's [`coap` CLI](https://docs.golioth.io/reference/coap) can post as the device:

```bash
coap --path /.s/env -m POST --psk-id <psk-id>@<project-id> --psk <psk> \
  --host coap.golioth.io --format json \
  -b '{"temp": 24.1, "hum": 41.0, "battery": {"mv": 3980}}'
```

Post a few messages from a few device credentials, then confirm they landed in
InfluxDB (`influxdb3 query --database device_data "SELECT * FROM env LIMIT 5"`).

### No Golioth account? Run the Bagel half with sample data

[`examples/golioth/write_sample_telemetry.py`](../../examples/golioth/write_sample_telemetry.py)
writes Golioth-shaped telemetry for four devices straight into InfluxDB 3, with
the same write shape (v2-style `/api/v2/write`, `device_id` and `project_id`
tags, dotted field names, floats). It needs only the Python standard library.

```bash
docker run -d --name influx -p 8181:8181 influxdb:3-core \
  influxdb3 serve --node-id node0 --object-store memory --without-auth

python3 examples/golioth/write_sample_telemetry.py
# wrote 288 points for 4 devices to device_data/env
```

## 4. Describe and query in Bagel

Start Bagel with the `iot` image (or `uvx --from "bagel-mcp[iot]" bagel-mcp
--transport stdio`) and connect your MCP client as described in the
[README](../../README.md). If InfluxDB runs on your host and Bagel in Docker, use
`host.docker.internal` instead of `localhost`.

> Describe the data source `influxdb://localhost:8181/device_data`.

You should see one topic, `env`, with the measurement's columns. Schema as Bagel
reports it for the sample data:

```
measurement env (timestamp column: time)
  battery.mv: double
  device_id: string      (tag)
  hum: double
  project_id: string     (tag)
  temp: double
  time: timestamp[ns]
```

With a token (Core started with auth), use `influxdb://<token>@host:8181/device_data`,
or pass `{"token": "..."}` in `args`. Use the private `http` address of Core
here, not the public proxy URL from step 2 (for example
`influxdb://<token>@10.0.0.5:8181/device_data`). Bagel connects over plain `http`
and a token does not turn on TLS, so `influxdb://<token>@host` sends the token in
clear text: keep that hop on localhost or a private network.

Example fleet questions, with the SQL Bagel runs. Fields live under the topic
name; dotted field names need double quotes.

> Which device runs hottest?

```sql
SELECT env.device_id AS device, ROUND(AVG(env.temp), 2) AS avg_temp,
       ROUND(MAX(env.temp), 2) AS max_temp
FROM env GROUP BY 1 ORDER BY max_temp DESC
```

With the sample data, `dev-d4` leads (avg 27.13, max 29.07) and the other three
average 22.6 to 24.1.

> Which device's battery is lowest?

```sql
SELECT env.device_id AS device, MIN(env."battery.mv") AS min_mv
FROM env GROUP BY 1 ORDER BY min_mv
```

> Is any device drifting warmer over time? Show hourly averages for `dev-d4`.

```sql
SELECT date_trunc('hour', env.time) AS hour, ROUND(AVG(env.temp), 2) AS avg_temp
FROM env WHERE env.device_id = 'dev-d4' GROUP BY 1 ORDER BY 1
```

Keep time filters in the SQL (`WHERE timestamp_seconds > epoch(now()) - 3600`,
or on `env.time`) rather than the `start_seconds` / `end_seconds` tool
parameters: with InfluxDB 3 Core 3.12.4 those parameters currently fail
(`to_timestamp` rejects the float).

## Notes

- **Timestamps**: by default Golioth stamps a message when it reaches Golioth.
  To use the device's own time, add Golioth's
  [`extract-timestamp` transformer](https://docs.golioth.io/data-routing/transformers/extract-timestamp)
  as a step before the destination.
- **Numbers**: Golioth's documented output writes `temp=32` with no integer
  suffix, so numbers arrive as floats. The sample script does the same.
- **Limits Golioth publishes**: its public docs and OpenAPI spec do not state a
  rate limit or a maximum `perPage` for the stream query API (the spec lists
  `page` and `perPage` without bounds). That API is not used here; Bagel reads
  InfluxDB, so only your InfluxDB's limits apply.
