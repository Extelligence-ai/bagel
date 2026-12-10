# Bring your own tactile sensor (GelSight Mini, DIGIT) *(beta)*

Tactile support is beta (camera and taxel sensors): detection defaults (including
the time-local baseline of `gelsight_markers`) may change between releases.

From a recording of your own sensor to a reduced log that keeps only touches and
slips. Every command below runs from a checkout; the outputs shown are what they
print on the committed **synthetic** fixture
(`test/tactile/fixtures/synthetic_tactile.mcap`: rendered gel frames, not sensor
data). Swap in your own log path.

Setup: `uv sync --extra tactile` (add `--extra ros` for `.bag` / `.db3` input), or
the `ros2-jazzy-tactile` Docker image. Thresholds and how each default was chosen:
[bagel_mcp/tactile/NOTES.md](../../bagel_mcp/tactile/NOTES.md).

## 1. Find your tactile topics

Bagel reads `sensor_msgs/Image` and `sensor_msgs/CompressedImage` from MCAP, ROS 1
`.bag` and ROS 2 `.db3` recordings. List the image topics and what the data says
about them:

```bash
uv run python -m bagel_mcp.tactile topics test/tactile/fixtures/synthetic_tactile.mcap
```

```json
[
  {
    "topic": "/digit/image_raw",
    "type": "sensor_msgs/msg/Image",
    "frames": 210,
    "width": 48,
    "height": 36,
    "encoding": "rgb8",
    "rate_hz": 30.0
  },
  {
    "topic": "/gelsight/image/compressed",
    "type": "sensor_msgs/msg/CompressedImage",
    "frames": 175,
    "width": 64,
    "height": 48,
    "encoding": "jpeg",
    "rate_hz": 25.0
  }
]
```

Resolution, encoding and rate come from the data; nothing about them is configured.
Other cameras show up here too. Bagel never guesses which topics are tactile: only
the topics you map in step 2 are treated as tactile.

## 2. Map each topic to a sensor model and unit

Copy `pipelines/tactile_reduce.yaml` and edit `path` and `sensors`:

```yaml
tasks:
  - module: bagel_mcp.pipeline.tasks.reduce.tactile
    args:
      sensors:
        - topic: /digit/image_raw
          sensor_model: digit          # digit | gelsight_mini | gelsight_markers
          sensor_id: DIGIT-D20001      # the unit's serial: keys its stored calibration
        - topic: /gelsight/image/compressed
          sensor_model: gelsight_mini
          sensor_id: GS-MINI-2412
          finger_id: right             # optional
```

- One entry per unit. Two topics must never share a `sensor_id`, because they would
  share one calibration; Bagel refuses that.
- Several fingers with one naming scheme: use
  `topic_regex: "/digit_(?P<side>left|right)/image_raw"` with
  `sensor_id: "digit_{side}"`.
- A mapping that matches no image topic in the log is an error, not a silent no-op.
  So is an `overrides` entry for a `sensor_id` you didn't map.

## 3. Dry run, then run

The dry run reports what would be kept, and writes nothing:

```bash
uv run python -m bagel_mcp.tactile preview my_tactile.yaml
```

```json
{
  "sensors": [
    {
      "sensor_id": "DIGIT-D20001",
      "sensor_model": "digit",
      "topic": "/digit/image_raw",
      "frames_total": 210,
      "frames_kept": 151,
      "frames_dropped": 59,
      "kept_fraction": 0.719,
      "idle_fraction": 0.6667,
      "events": {"contact": 1, "slip": 1, "release": 1},
      "calibration": "would_create"
    },
    ...
  ],
  "frames_total": 385,
  "frames_kept": 277,
  "kept_fraction": 0.7195,
  "output_format": "mcap",
  "drop_other_topics": false,
  "written": []
}
```

From an MCP client, the same report comes from
`preview_pipeline(path, tactile={"sensors": [...]})`. In the fixture, DIGIT keeps
more frames than its own events cover: by default the kept windows of all sensors
are united, so a grasp seen by one finger keeps the other finger's frames for the
same span (`per_sensor_windows: true` turns that off).

Then run it:

```bash
uv run bagel-run my_tactile.yaml --verbose
```

```text
INFO:root:Saved tactile calibration for DIGIT-D20001 (lowest_variance_window, 30 frames, sigma 0.285) to ~/.bagel/artifacts/tactile_calibration/DIGIT-D20001-adc72b5bde93ee41
INFO:root:Saved tactile calibration for GS-MINI-2412 (lowest_variance_window, 30 frames, sigma 0.316) to ~/.bagel/artifacts/tactile_calibration/GS-MINI-2412-950c1a059ace0863
INFO:root:Reduce tactile: 6 event(s) on 2 sensor(s); kept 277 of 385 tactile frames; wrote ~/.bagel/artifacts/pipeline=tactile_reduce/.../1700000006.907.mcap
```

Next to the reduced log you get `tactile_frames`, `tactile_events` and
`tactile_calibration` as Parquet, plus each unit's `reference.png`,
`reference.npy` and `noise_sigma.npy`. The reduced log has the input's format
(MCAP, `.bag` or ROS 2 bag) and the same topics and message types.

## 4. Check that calibration came out clean

Each unit's no-contact reference is built the first time Bagel sees its
`sensor_id`: from the earliest 30 consecutive still frames in the first 5 s of the
stream. Later runs reuse it. **The gel must be untouched for about a second at the
start of the recording you calibrate from.** A camera run that starts with the gel
already pressed may calibrate on the press (a camera cannot tell a steady press from
an idle gel); start recordings untouched, or recalibrate as below. Taxel sensors
prefer the least-loaded still stretch, so a taxel run that starts in contact is
covered when it goes idle within the first 5 s.

**Upgrading from 2.5.17 or earlier.** 2.5.18 records the rule that picked each
calibration's window (`window_rule`) and recomputes a calibration made by an older
rule once, with a WARNING that says where the old one was kept
(`<store>/retired/...`). Upgrade every Bagel that shares a calibration store (the
same artifact directory) at once:
- Bagel 2.5.17 refuses a camera calibration written by 2.5.18 with a hard error,
  `The stored calibration of '<id>' was made with different  ({} now {}); rerun with
  recalibrate: true` (the empty braces are the extra `window_rule` key it does not
  know).
- Bagel 2.5.17 and 2.5.18 recompute each other's taxel calibrations on alternate
  runs (each sees the other's rule as different). 2.5.18 keeps every one it
  replaces under `retired/`.
- 2.5.18 itself never recomputes a calibration written by a newer release. It
  tells a newer rule only by not knowing it, so a mistyped or hand-edited
  `window_rule` in `calibration.json` is also treated as newer and kept as it is.
- To restore a calibration that a recompute replaced (for example one you had
  checked by hand), copy its directory from `<store>/retired/<unit dir>-<created_at_ns>`
  back over `<store>/<unit dir>`, and set `settings.window_rule` in its
  `calibration.json` to the current rule (the one in the recomputed calibration it
  replaces). Copied back unchanged, it still names the old rule and is recomputed
  again on the next run. Retired copies are never read and can be deleted; a WARNING
  says when one unit has more than 10.

How to spot a bad reference:

- Open the `reference.png` written next to the output. It should look like the bare
  gel. An imprint, an edge or a finger shadow in it means the gel was touched while
  the reference was taken.
- In the dry run, `idle_fraction` near 0 on a recording you know has idle periods,
  or a single `contact` event that starts at the first frames and never releases.
  The detector then reads every idle frame as "different from the reference".
- Touches reading as releases (contact during the stretch where nothing touched the
  gel) are the same problem the other way round.

On handheld or outdoor gels the idle image also drifts away from any single
reference within seconds (light, marker offset), which gives the same symptom and
which recalibrating doesn't fix. For a GelSight-type gel with printed markers used
handheld or in ambient light, map it as `sensor_model: gelsight_markers`: it uses a
time-local baseline, where the stored reference only starts the run and is re-taken
from quiet idle frames after each touch (see NOTES.md, "Time-local baseline").
`digit` and `gelsight_mini` keep the static reference by default; add
`baseline: {mode: time_local}` to try it on them. A Mini with markers used indoors
under steady LED light may do fine on `gelsight_mini`; compare the dry runs.

How to recalibrate:

- Rerun with `recalibrate: true` on a recording that starts with the gel untouched.
- If the stream is guaranteed to start idle, `model_overrides: {digit: {calibration:
  {method: median_first_n}}}` takes the first 30 frames, without searching.
- Changing anything the reference depends on (sensor model, calibration method,
  N, T, `sigma_floor`, `blur_ksize`, `highpass_sigma`) makes Bagel refuse the stored calibration
  until you pass `recalibrate: true`. So does a changed frame size.

## 5. Tune when detection is noisy or misses touches

Two ways: by hand with the table below, or (beta) from a few labels on your own
recording with `pick-clips` and `tune` (step 6). The tuner refuses units with
`baseline.mode: time_local` (the `gelsight_markers` default) or enabled `drift`,
because their scores depend on the detector's own contact decisions. Tune those by
hand, or switch the unit to a static reference with drift off first (step 6
explains how).

Start from the dry run's per-sensor numbers and change one thing at a time, per
unit (`overrides`, keyed by `sensor_id`) or per model (`model_overrides`):

```yaml
      overrides:
        DIGIT-D20001:
          contact: {k_sigma: 5.0, on_thresh: 0.02}
```

| Symptom | Try |
| --- | --- |
| Contact events with nothing touching (noise, lighting flicker) | Raise `contact.k_sigma` (4 → 5-6), or `contact.open_ksize` (5 → 7-9) to remove specks, or `contact.on_thresh`. |
| Contact chatters on and off during one touch | Widen the gap between `on_thresh` and `off_thresh`, or raise `m_off`. |
| Light touches missed | Lower `contact.on_thresh` (0.01 → 0.005) and `off_thresh` with it, or lower `k_sigma`. |
| Touch onsets clipped | Lower `m_on`, or raise `reduction.pre_seconds` (`pre_seconds:` on the task). |
| Slip never or always flagged | `slip.slip_thresh` is in pixels per frame and provisional. Look at `flow_mag_mean` in `tactile_frames` during known slides and holds, and put the threshold between them. Retune after any frame-rate or resolution change. |
| Slow lighting drift over a long session | `gelsight_markers`: already handled (time-local baseline). Static blocks: `drift: {enabled: true}` (EMA update on idle frames, each update logged), `baseline: {mode: time_local}`, or recalibrate per session. |
| Time-local: slow presses never start a contact | `motion_score` in `tactile_frames` stays under `motion.onset_thresh` during the press. Lower `motion.onset_thresh`, raise `motion.lag_seconds`, or `baseline: {mode: static}`. |
| Time-local: a held contact ends early | Lower `baseline.release_ratio` (0.6 → 0.4) and `touch_guard_ratio` below it. |
| Time-local: contact stays on after releases | Raise `baseline.touch_guard_ratio` toward `release_ratio`, or `release_ratio` itself; for marker gels in ambient light use `gelsight_markers`. |

Then rerun the dry run and compare `frames_kept`, the event counts and
`idle_fraction` with what you know about the recording. To set the thresholds from
labels on your own recording instead, see step 6.

## 6. Tune on your own data (beta, optional)

> **Beta.** The commands, the labelling page and this section are in beta, like the
> whole tactile modality. Camera sensors only for now (taxel sensors have no frames
> to look at; their thresholds stay provisional).

The right thresholds depend on your gel, your lighting and the unit, so instead of
guessing from step 5's table you can tune them from a few labels on your own
recording. Budget about 10-15 minutes of labelling. Bagel ships no labels for this
and never changes its bundled defaults (`defaults.yaml`): the result is a
per-`sensor_id` override in your pipeline file.

What gets tuned: `contact.on_thresh`, `contact.off_thresh` and `slip.slip_thresh`.
Everything else (`k_sigma`, the calibration, optical flow, `m_on` / `m_off` /
`m_slip`) stays as it is in your pipeline; fix the calibration (step 4) first.

**1. Pick clips.** From the pipeline file of step 2 (same log, same mapping):

```bash
uv run python -m bagel_mcp.tactile pick-clips my_tactile.yaml --out tactile_labels/
```

This runs the dry run's detection (nothing is stored, calibrations included) and
writes a self-contained folder: about 12 clips of 4 s (`--count`, `--seconds`,
`--sensor-id` to pick one unit), chosen to mix presses, releases, candidate slips,
the steepest rises in contact score (touches today's thresholds miss) and idle.
Each clip is the grayscale frames the detector sees, plus per frame its contact
score and the optical flow inside the contact region.

**2. Label.** Open `tactile_labels/index.html` in a browser (no server; nothing
leaves your machine). Step through each clip frame by frame and mark:

| Key | Marks |
| --- | --- |
| `C` / `R` | contact starts / ends (release). A clip that opens mid-touch: just `R`. |
| `S` / `E` | slip starts / ends: the object moves across the gel while touching it. |
| `N` | no slip in this clip |
| `I` | no contact at all in this clip (idle) |
| `←` `→` (`Shift`: 10), `Space`, `U`, `[` `]` | step, play, undo, previous/next clip |

The trace under the frame shows the contact score and the flow, with today's
thresholds dashed and today's detections as strips along the top, so you can see
where the current values go wrong. A clip is done when contact (or `I`) and slip
(or `N`) are marked; a ✓ shows in the list. Labels survive a reload; **Save
labels.csv** downloads the CSV: move it into `tactile_labels/`.

**3. Tune, dry run first.**

```bash
uv run python -m bagel_mcp.tactile tune my_tactile.yaml tactile_labels/ --dry-run
```

The labelled clips are split by time: clips closer than one clip length to each
other stay together (the picker already keeps clips a clip length apart), and
every third such group is held out (`--holdout-every`). The values are chosen on
the rest and compared with today's on the held-out clips: contact precision and
recall per frame, slip per labelled slip (a detected slip counts within
`--tolerance` frames, default 3).

Guards against tuning on too little:

- At least 6 labelled clips per sensor, or `tune` stops and says how many more.
- A part (contact, or slip) is tuned only with at least 3 labelled touches (or
  slips) in the training clips and 2 held out. Otherwise it is reported as not
  tuned, with the counts.
- A tuned part is written only when its held-out F1 beats today's by at least
  `--min-gain` (default 0.02). A proposal that only helps the training clips, or
  that has nothing held out to be judged on, is shown and kept out of the file.
- Today's and the proposed values are scored on the same frames. A clip that opens
  mid-touch is replayed from the scores just before it. Frames whose contact state
  still depends on what came before are left out of both, and the summary says how
  many.
- The clips remember the calibration they were measured against. If the stored
  calibration has changed since (`recalibrate: true` on another recording), `tune`
  refuses them: pick the clips again.
- Tuning needs a stored calibration that later runs keep: `pick-clips` and `tune`
  refuse a task with `recalibrate: true`, which builds a new reference on every run
  (tuned thresholds would not carry over). To renew the calibration, run the
  pipeline once with `recalibrate: true`, then set it back to `false` and pick the
  clips again. If the stored calibration was made with other settings, `pick-clips`
  says so and gives the same steps.

It is deterministic: the same clips and labels give the same values. On synthetic
per-frame numbers (the 12 clips of `test/tactile/test_tune.py`, whose pipeline sets
`slip_thresh: 2.0`, too high for its slips; they carry no lead-in, so the first frames
of a few clips are excluded):

```text
Tactile tune (BETA): per-sensor overrides from your labels
GEL-1 (digit): train c01, c02, c04, c05, c07, c08, c10, c11; held out c03, c06, c09, c12
  calibration: no calibration stored yet: the next run calibrates from its own log; the clips were measured against the one built from the picked log
  8 of 160 held-out labelled frames excluded: their contact state depends on frames before the clip
  contact: held-out today P 0.93 R 0.96 F1 0.95, proposed P 0.93 R 0.96 F1 0.95
    kept: the current values score best on the training clips
  slip: held-out today P 1.00 R 0.00 F1 0.00, proposed P 1.00 R 1.00 F1 1.00
    accepted: held-out F1 0.00 -> 1.00 (8 of 160 labelled frames unsettled, excluded)
  slip.slip_thresh: 2.0 -> 0.675
Dry run: my_tactile.yaml not written.
```

Read the held-out lines before writing: a dozen clips is a small sample. Label
more clips (pick again with a larger `--count`) when parts come back as not tuned.
`--json` prints the full report.

**4. Write it.** The same command without `--dry-run` writes only the accepted
values that changed, under `overrides:` keyed by `sensor_id`. The file is replaced
atomically (written to a temporary file, then swapped in), and the previous version
is kept: `my_tactile.yaml.bak` the first time, a timestamped
`my_tactile.yaml.<time>.bak` after that, so no backup is ever overwritten. The
YAML is rewritten, so comments are dropped and anchors expanded; copy them back
from the backup if you need them.

```yaml
      overrides:
        GEL-1:
          slip:
            slip_thresh: 0.675
```

Then rerun the dry run of step 3 and compare. If you change `k_sigma`, the
calibration settings or the flow settings afterwards, `tune` refuses the old clips:
pick them again.

**Time-local baseline and drift.** `tune` refuses a unit with `baseline: {mode:
time_local}` (the default for `gelsight_markers`) or `drift: {enabled: true}`. In
both, the reference changes during the run depending on the contact state and
`off_thresh`, so stored scores would not match what the tuned values produce.
`pick-clips` still picks and measures their clips: it follows the detector through
the whole log, so the trace and the labelling page are right. In the manifest such a
unit is marked `"tunable": false`, with the reason. To tune one, set `baseline:
{mode: static}` and drift off for that unit (per-unit `overrides`), then pick the
clips again and tune. Otherwise adjust its thresholds by hand (step 5).

`pick-clips --force` only replaces a folder that `pick-clips` made (its `clips.json`
says so) and that holds nothing else but label CSVs. Those are moved aside as
`replaced-<time>-labels.csv`, never deleted. It refuses the current directory, your
home directory, a git checkout, and anything above them.
