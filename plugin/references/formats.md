# Formats → source arguments

| Data | Typical files | Source arguments |
|---|---|---|
| ROS 2 bag, MCAP storage | `.mcap` dirs with `metadata.yaml` | none |
| ROS 2 bag, sqlite storage | `.db3` dirs | none |
| ROS 1 bag | `.bag` | none |
| ROS text logs | `~/.ros/log/*.log` | none |
| PX4 | `.ulg` | none |
| ArduPilot | `.bin` | none |
| Betaflight | `.bbl`, `.bfl` | a `.bbl` from a flash chip holds several flights: `args={"log_index": 1}` picks one |
| CAN capture (beta) | `.blf`, `.asc` | **required**: `args={"dbc": "./path/to/bus.dbc"}`; the DBC is the bus schema, and without it the source cannot decode |
| ASAM MDF (beta) | `.mf4` | none |
| Copper (copper-rs) | app-exported `.mcap` (a raw `.copper` log must be exported by its app's log extractor first; Bagel's error message walks you through it) | none |
| CSV / JSON / Parquet | files or partitioned dirs | optional timestamp column/format args |
| Live MQTT (incl. Sparkplug B) | broker | host/port of the broker |
| Live rosbridge | websocket | host/port of the bridge |

Error messages that point at the data rather than the query: "Missing required
constructor arguments: dbc" → a CAN capture without its DBC; a typed error
naming the format → the file is corrupt or not the format its extension claims.
