# Command-aware surprise with Biscuit (beta prototype)

Keep the log windows where the robot's joints did something other than what they were
commanded to do, each with a machine-readable record of which joint and by how much.

> Watch the arm's commands and joint readings. When a joint stops following its command
> the way it normally does, keep those 10 seconds and label them.

The `biscuit_surprise` gate runs a [Biscuit](https://github.com/Extelligence-ai/biscuit)
model on the robot. The model was trained on this robot's own recordings to forecast
what each joint reads shortly after each command. Every feature step (e.g. 50 ms) the
gate compares that forecast with the actual readings, against bands calibrated on held-out
data, and keeps the windows where they disagree.

The difference from the [`anomaly` gate](./anomaly_detection.md): that gate screens each
signal against a rolling baseline and does not know what the robot was commanded to do,
so an intended fast move and an unintended bump can look alike. This gate compares each
reading with what the command implies.

> **Beta prototype. Detection quality has not been measured on real incidents.** The
> gate has only run on a synthetic command/response log in Bagel's tests, with a stub
> model. Biscuit's evaluation on real recordings with known fault onsets (injected
> faults on public SO-100 data and physical faults on a DOFBOT arm, against this
> `anomaly` gate as the comparator) is pre-registered but not yet scored; until it
> passes, treat every alarm as "worth a look", not as a measured detector. The model
> export, the alarm settings format and the record fields may change between releases.

## How it works

```text
every window (e.g. 10 s)
  │
  ├─ resample ───── command and state topics onto the model's grid (e.g. 20 Hz),
  │                  last value held, with the age of every reading
  │
  ├─ forecast ───── for every feature step: from the last H readings and commands
  │                  and the K commands since, predict the next K readings
  │                  (an ensemble of models, ONNX on the CPU)
  │
  ├─ score ──────── per joint: z = (reading - forecast) / forecast std,
  │                  band_ratio = |residual| / calibrated band
  │                  → one biscuit.surprise/1 record per step, with a status
  │                    (first match wins):
  │                    abstain  a reading in the window is missing or stale
  │                             (reason: stale_input)
  │                    ood      the command (or state) is outside what the model was
  │                             trained on: no alarm decision (reason: ood_command,
  │                             ood_embedding or ood_both)
  │                    abstain  the ensemble disagrees (reason: disagreement)
  │                    alarm    beyond the calibrated bands for k of the last n steps
  │                    ok       within them
  │
  └─ pass? ──────── yes if any step is alarm
        │
        ├─ snippet.mcap        cut the window
        ├─ write_annotations   the strongest alarm record next to it
        └─ upload.* / decide   unchanged
```

`ood` and `abstain` windows are not passed and not dropped either: their records are
written for review (see [Review files](#review-files)). `alarm` means "look here", never
"stop": the gate only observes and never touches robot commands. It does not name the
fault in words; chain the [`decide` gate](./anomaly_detection.md#asking-your-own-question-the-decide-gate)
or Jev for that.

## Set it up

1. Install the extra. It brings ONNX Runtime and NumPy, nothing else: no PyTorch, no
   MuJoCo.

   ```bash
   pip install 'bagel-mcp[biscuit]'     # uv sync --extra biscuit in a checkout
   ```

   Without it, building the pipeline fails with a message naming the extra.
2. Get two files from Biscuit for this robot: the exported model (`.onnx`) and its
   calibrated alarm settings (`.json`). The gate refuses a model that is not the one the
   settings were calibrated for (by SHA-256).
3. Write the pipeline:

```yaml
name: arm_surprise
site: lab
asset: so100_left
path: ./data/logs/session_012.mcap
allow_failure: false
cadence:
  topic: /arm/state
  when: {every: 10, unit: second}
gates:
  - module: bagel_mcp.pipeline.gates.biscuit_surprise
    lookback: {last: 10, unit: second}
    args:
      command:
        topic: /arm/command
        fields: [position[0], position[1], position[2], position[3], position[4], position[5]]
      state:
        topic: /arm/state
        fields: [position[0], position[1], position[2], position[3], position[4], position[5]]
      joints: [shoulder_pan, shoulder_lift, elbow_flex, wrist_flex, wrist_roll, gripper]
      units: [deg, deg, deg, deg, deg, percent]
      model_path: ./models/so100_left/forecaster.onnx
      alarm_settings_path: ./models/so100_left/alarm_settings.json
tasks:
  - module: bagel_mcp.pipeline.tasks.snippet.mcap
    lookback: {last: 10, unit: second}
  - module: bagel_mcp.pipeline.tasks.write_annotations
```

4. Run it: `uv run bagel-run arm_surprise.yaml`.

## Settings

| Arg | What it does |
| --- | --- |
| `command` | `{topic, fields}`: the topic carrying joint commands and one field per joint, in `joints` order. A field is a dotted path with an optional list index: `position[2]`, `arm.elbow`. |
| `state` | The same for joint readings. |
| `joints` | Joint names in the order the model was trained on. Must match the model. |
| `units` | One unit for all joints, or one per joint. Declared, never guessed: must equal the units the model was trained in, or the pipeline refuses to build. |
| `model_path` | The exported Biscuit model (ONNX). |
| `alarm_settings_path` | Its calibrated alarm settings: sample rate, history and horizon, bands, the alarm threshold and k-of-n rule, the out-of-distribution and abstain thresholds. Thresholds are chosen on calibration data only; tune them in Biscuit, not here. |

The gate needs a time-based `lookback`; it scores the feature steps inside it, using
data from just before the window as model context, and never scores a step twice when
windows overlap.

## The label file

`write_annotations` writes the strongest alarm record of the window under the gate's
name, as a `biscuit.surprise/1` record. From the synthetic test log (a 0.3 rad bump on
`shoulder_lift`), rounded:

```json
{
  "asof_seconds": 1700000030.0,
  "biscuit_surprise": {
    "schema": "biscuit.surprise/1",
    "t": 1700000023.05,
    "status": "alarm",
    "reason": null,
    "score": 1.0,
    "per_joint": [
      {"joint": "shoulder_pan", "z": -0.14, "band_ratio": -0.07},
      {"joint": "shoulder_lift", "z": 14.96, "band_ratio": 7.48}
    ],
    "likely_joint": "shoulder_lift",
    "ood": {"embedding": null, "command_novelty": 1.02, "threshold": 3.0},
    "epistemic": {"disagreement": null, "threshold": 1.0, "members": 1},
    "provenance": {
      "model_sha256": "10a23775…",
      "calibration_sha256": "15b55a65…",
      "dataset_manifest_sha256": "e5ceae89…",
      "code_commit": "…"
    }
  }
}
```

The record follows Biscuit's frozen `biscuit.surprise/1` JSON Schema (with the `reason` field), vendored in
`bagel_mcp/pipeline/biscuit/biscuit.surprise-1.schema.json` with its source commit.
There is no natural-language text in it.

| Field | Meaning |
| --- | --- |
| `t` | Data time of the feature step, on the log's clock. |
| `status` | Precedence: stale-input `abstain` > `ood` > disagreement `abstain` > `alarm` > `ok`. |
| `reason` | Why there is no alarm decision: `stale_input` or `disagreement` for `abstain`; `ood_command`, `ood_embedding` or `ood_both` for `ood`; null for `ok` and `alarm`. |
| `score` | P(fault) in [0, 1]; null exactly when `reason` is `stale_input`. |
| `per_joint` | Per joint, the mean signed `z` and `band_ratio` over the readings the step scored; `abs(band_ratio) > 1` is outside the calibrated band. Null for a joint with a missing or stale reading. |
| `likely_joint` | The joint with the largest `abs(z)`. A pointer for review, not a diagnosis. |
| `ood` | Embedding distance and command novelty, both in units of their median on calibration data (about 1 is typical); `ood` when either is above `threshold`. |
| `epistemic` | Ensemble disagreement; `abstain` when above `threshold`. Null for a single model. |
| `provenance` | Hashes of the model, the calibration and the training-data manifest, and the Biscuit commit, so every label traces to what produced it. |

> **Until Biscuit's runtime ships, two fields come from a Bagel-side stand-in.**
> `score` is the two-sided normal probability of the largest `abs(z)`, not Biscuit's
> classifier head, so it saturates at 1.0 for any clear deviation; `model_sha256` hashes
> the ONNX file rather than Biscuit's model bundle manifest.

## Review files

Windows with any `ood` or `abstain` step write their records to
`pipeline=<name>/task=biscuit_surprise/.../<timestamp>.json`, whether or not the window
also alarmed, with a count per status and per reason. The gate also logs a warning
naming the counts and reasons:

```json
{"asof_seconds": 1700000050.0, "counts": {"ok": 139, "alarm": 0, "ood": 61, "abstain": 0},
 "reasons": {"ood_command": 61},
 "records": [{"schema": "biscuit.surprise/1", "status": "ood", "reason": "ood_command", "...": "..."}],
 "beta": true}
```

Many `ood` steps mean the robot is doing something the model never saw (a new task, a
new range of motion): retrain on recordings that include it. `stale_input` means a
topic stopped publishing or publishes slower than the model's rate; `disagreement`
means the ensemble's members do not agree on this input. Upload tasks pick these
files up with the rest of the pipeline's artifacts.

## Limits

- **Beta prototype:** detection quality not yet measured on real incidents; see the
  note at the top. Not advertised until Biscuit's pre-registered evaluation passes.
- **Recorded logs only so far.** The gate has not been run on a live subscription.
- **One model per robot.** Train and calibrate on this robot's own recordings; a model
  from another robot or another task will mostly answer `ood`.
- **Readings must be fresh.** A reading compared with the forecast must be a new sample
  (no more than 1.5 model steps old); a topic slower than the model's rate abstains
  with `stale_input`. Nothing is scored until both topics have published for a full
  model window.
- **Teleoperated data** has a long command-to-response lag (about 130 ms seen on
  SO-101); the model learns it from the recordings, so record with the same setup you
  run with.
- **Alarm state is per run.** The k-of-n rule restarts when the pipeline restarts and
  after any gap in scored steps.
