# Tactile detector notes

Vision-based tactile sensors (GelSight Mini, DIGIT), and taxel sensors (XELA uSkin,
Contactile PapillArray; see [Taxel sensors](#taxel-sensors-xela-uskin-contactile-papillarray)). Every default lives in
[`defaults.yaml`](./defaults.yaml), one block per sensor model; per-unit overrides go
in the pipeline's `overrides` argument, keyed by `sensor_id`. Nothing here is a
learned model: the detector is a reference difference, a noise threshold, a
hysteresis state machine and dense optical flow.

## Defaults and how they were chosen

| Key | Default | How chosen |
| --- | --- | --- |
| `calibration.method` | `lowest_variance_window` | A recording is not guaranteed to start untouched. `median_first_n` is the spec's simpler method; use it when the start is known idle. |
| `calibration.n_reference_frames` | 30 | Spec default (0.5 s at 60 fps, 1 s at 30 fps). The median of 30 frames suppresses sensor noise; more frames only help if the gel is idle for longer. |
| `calibration.search_seconds` | 5.0 | Spec default (T = 5 s). The stillest 30 consecutive frames inside the first 5 s become the reference. |
| `calibration.max_search_frames` | 1000 | Not in the spec. A memory bound on the search window (5 s at 200 fps), for streams whose clocks stall. |
| `calibration.sigma_floor` | 2.0 gray levels | Not in the spec. Per-pixel std is clamped up to this. Without it a pixel that never moved in the reference window (std 0, common after JPEG and blur) turns a one-level flicker into contact. 2.0 is a conservative guess, not a measurement; provisional until checked on real units. |
| `preprocess.blur_ksize` | 5 | 5x5 Gaussian before scoring (and before calibration, so sigma matches). Suppresses pixel noise; small enough not to merge separate contacts at QVGA. Scoring is grayscale. Flow is also computed on grayscale, because Farneback is single-channel; RGB would need a per-channel flow and a fusion rule. |
| `contact.k_sigma` | 4.0 | Spec default (k = 4). At 4 sigma a Gaussian-noise pixel is active about 0.006 % of the time, before the morphological open removes isolated pixels. |
| `contact.open_ksize` | 5 | Elliptical 5x5 open: removes isolated noise pixels and thin edges, keeps any contact larger than about 5 px across. |
| `contact.on_thresh` / `off_thresh` | 0.01 / 0.005 | Spec defaults: enter at 1 % of the image active, leave below 0.5 %. The gap stops a contact near threshold from chattering. |
| `contact.m_on` / `m_off` | 2 / 3 | Spec defaults: 2 frames to enter, 3 to leave. At 30 to 60 fps this adds 33 to 100 ms of latency, covered by the 200 ms padding. |
| `slip.slip_thresh` | 0.5 px/frame | **Provisional.** The spec asks for this to be tuned on YCB-Slide; that tuning belongs to the benchmark PR, which needs the dataset. Today's value separates the synthetic fixture cleanly (static contact flow 0.01 to 0.06, sliding 0.67 to 0.75 px/frame) and nothing more. Units are pixels per frame, so the right value scales with frame rate and resolution: a 30 fps stream of the same motion shows twice the flow of a 60 fps one. |
| `slip.m_slip` | 2 | Spec default. |
| `slip.farneback.*` | 0.5 / 3 / 15 / 3 / 5 / 1.2 | OpenCV's documented example values for `calcOpticalFlowFarneback`. |
| `drift.enabled` / `alpha` | false / 0.01 | Spec defaults. When enabled, the reference is EMA-updated on idle frames (score below `off_thresh`, not in contact) and every update is logged. Updates are in memory for that run only; the stored calibration is not rewritten. |
| `reduction.pre_seconds` / `post_seconds` | 0.2 / 0.2 | Spec default (200 ms each side). |
| `runtime.opencv_threads` | 1 | Farneback output changes with OpenCV's thread count. With one thread and the pinned `opencv-python-headless==4.10.0.84`, runs are bit-for-bit repeatable. |

## Behavior worth knowing

- Sensors are identified by an explicit topic mapping (`topic` or `topic_regex` to
  `sensor_model` + `sensor_id`), never by looking at the pixels. A regex mapping can
  template the id from named groups. Two topics resolving to one `sensor_id` are
  refused, since they would share one stored calibration. A mapping that matches no
  image topic in the log, or an `overrides` key that is no mapped `sensor_id`, is an
  error: a typo would otherwise let that sensor's frames through unreduced.
- Calibration is stored per `sensor_id` under `<artifact dir>/tactile_calibration/`
  (a readable prefix plus a hash of the id): `reference.npy` and `noise_sigma.npy`
  (lossless) plus `reference.png` for people, and `calibration.json`. Saves are
  atomic and locked per unit. Later runs reuse it; `recalibrate: true` replaces it.
  Reuse is refused, with a hint to recalibrate, when the sensor model, sensor kind,
  calibration method, N, T, `max_search_frames`, `sigma_floor` or `blur_ksize` differ
  from what the stored reference was made with, or when the frame size differs.
- Each run also copies the units' reference files next to its output; the paths in
  `tactile_calibration` are those file names, relative to the output.
- The calibration search ends at `search_seconds` by header stamp or by log time,
  whichever advances first, and never buffers more than `max_search_frames` (1000)
  frames, so a stream with stalled stamps cannot hold the whole log in memory.
- `contact_state` is causal: it flips on the frame that completes the `m_on` / `m_off`
  run, so the first `m_on - 1` frames of a touch are outside the contact event and
  inside its padding.
- Frames kept in the reduced log: by default the union of every sensor's padded
  event windows, so a grasp seen by one finger also keeps the other finger's frames
  for that span. `per_sensor_windows: true` keeps each sensor's own windows only.
- Non-tactile topics pass through whole unless `drop_other_topics: true`. The reduced
  log is a raw copy in the input's format (MCAP in, MCAP out; `.bag` in, `.bag` out;
  ROS 2 bag in, ROS 2 bag out) with the same topics, message types and message bytes,
  so it opens in the same viewers as the input.
- Input: MCAP files or directories (ROS 1 or ROS 2 encoded), ROS 1 `.bag` and ROS 2
  `.db3` bags, read through Bagel's existing readers (`bagel_mcp.message.mcap` and
  `bagel_mcp.bags`); bags need the `ros` extra or a ROS image. Messages:
  `sensor_msgs/Image` (mono8/16, rgb8, bgr8, rgba8, bgra8) or
  `sensor_msgs/CompressedImage` (JPEG, PNG).
- The task processes the whole recorded log in one go: use `cadence.when:
  once_at_end` and no `lookback` (a lookback is refused).
- The pipeline's `cadence` topic is decoded once to find the end of the log. Point it
  at a light topic when the log has one; using the tactile image topic works but
  decodes every image an extra time.
- `timestamp_ns` is the message header stamp, falling back to the recorded (log)
  time when the stamp is zero.
- The `tactile` and `cv` extras conflict (two OpenCV builds that both provide `cv2`);
  uv refuses to install both.

## Known failure modes

- **Touched during calibration.** If the gel is pressed and held still for the
  whole search window, the stillest window is a contact and becomes the reference;
  touches then read as releases. Calibrate on an idle stretch (`median_first_n` on a
  known-idle start, or `recalibrate: true` on a clean recording).
- **Lighting drift.** Gel LEDs warm up and room light leaks through thin gels, so
  the reference drifts over minutes and idle frames creep toward `on_thresh`. Enable
  `drift` or recalibrate per session. EMA drift also absorbs a very slow, steady
  press, so leave it off when contacts can last minutes.
- **Gel wear and permanent dents.** A worn or dented gel differs from the reference
  everywhere it changed; the morphological open hides small marks but not large ones.
  Recalibrate after replacing or damaging a gel.
- **Marker gels.** GelSight units with printed markers: markers move during shear and
  light up the difference image even at light contact, which helps detection but
  raises contact area. Marker tracking for shear is not implemented; slip uses dense
  flow, which markers can dominate.
- **Unit-to-unit variance.** Two units of the same model differ in LED brightness,
  gel thickness and camera noise. Thresholds are relative to each unit's measured
  noise (k sigma), which absorbs most of it; per-unit `overrides` cover the rest.
- **Fast motion and motion blur.** Farneback assumes small displacements. Very fast
  slides at low frame rate can alias and under-read the flow; raise `farneback.levels`
  or lower `slip_thresh` for those units.
- **Slip in px/frame.** See `slip_thresh` above: retune when the frame rate or
  resolution changes.

## Taxel sensors (XELA uSkin, Contactile PapillArray)

Task: `bagel_mcp.pipeline.tasks.reduce.tactile_taxels` (no OpenCV, no extra). Dry
run: `preview_pipeline(path, tactile={sensors: [...]})` with taxel models, the same
call and report as the camera dry run (`bagel_mcp/tactile/dryrun.py`); it writes
nothing, calibrations included. The task shares calibration storage by `sensor_id`, the hysteresis and event extraction, the
padded windows, `tactile_events` and `tactile_calibration` with the camera path; its
per-frame table is `tactile_taxel_frames`. Recipe: `compose/tactile_taxels_reduce`.

### Ingest

- Through the same readers as the camera path (`bagel_mcp/tactile/logs.py`): MCAP,
  ROS 1 `.bag` and ROS 2 `.db3`, via `topic_types` / `iter_messages`. The reduced log
  has the input's format. Both vendors' types are custom: MCAP schema records and
  ROS 1 connection headers carry their definitions, and the bag reader registers them
  (`bagel_mcp/bags/rosbags_backend.py`), so no vendor package is needed. A ROS 2 bag
  must embed its definitions (rosbag2 does from Iron on) for them to decode.
- ROS 1-encoded **MCAP** decodes here but cannot run through `bagel-run` yet: the
  engine's cadence step (`bagel_mcp/topic/mcap.py`) has no `ros1msg` schema support.
  ROS 1 `.bag` and ROS 2 MCAP / `.db3` work end to end.
- XELA `SensStream` (`xela_server` / `xela_server_ros2`): one message carries every
  sensor on the bus as `SensorFull`, told apart by `sensor_pos`. A mapping's
  `sensor_id` must template `{sensor_pos}` when a topic carries more than one sensor;
  one id for two sensors is refused. `signal: taxels` reads raw uint16 x, y, z;
  `signal: forces` reads the server's calculated forces (empty unless the server
  computes them). XELA messages have no header, so `timestamp_ns` is the MCAP log
  time and `SensorFull.time` is kept as `vendor_time_ns`.
- PapillArray `SensorState` (`papillarray_ros_v2`): one topic per sensor, per pillar
  `fX fY fZ` (N) and `dX dY dZ` (mm), `in_contact`, `slip_state`. `signal: force` or
  `displacement`. Lower-case field names of the community ROS 2 port are read too.
- A per-unit `overrides: {<sensor_id>: {source: {signal: ...}}}` changes what is read
  for that unit (for XELA, per `sensor_pos` on the same topic); `source.format` is the
  topic's message layout and cannot be overridden per unit.
- Taxel counts are read from each message, never configured; the layout is not used.
  A count that changes within one sensor is an error.
- Raw per-taxel values are not copied into Parquet: a row points back at its message
  by `source_topic` + `frame_index` (the message's position on its topic).

### Detection

- Baseline: per-taxel, per-axis median and std over the calibration window (same
  `lowest_variance_window` / `median_first_n` choice), std clamped up to
  `sigma_floor`. Stored as `n_taxels x 3` `.npy`; no PNG.
- Active taxel: `|z - baseline_z| > k_sigma * sigma_z` (z is the normal axis).
  `contact_score` = active taxels / taxels, through the same hysteresis.
- `normal_force_sum` / `normal_force_max`: sum and max of `|z - baseline_z|` over all
  taxels, in the signal's units (raw counts for XELA taxels, N for PapillArray force).
  Absolute, so the sign convention of a unit does not matter; idle noise adds a small
  positive sum.
- Slip: the mean baseline-subtracted shear (x, y) over the currently active taxels,
  compared with the same taxels `window_frames` earlier; `shear_rate` is the change's
  magnitude per second (per second, not per frame, so it does not scale with the
  sample rate). Flagged inside contact when above `rate_thresh` for `m_slip` frames.
- Release window: lifting off unloads the shear along with the normal force, which
  the shear-rate rule would read as slip. So slip is not flagged in each contact's
  release window: the `m_off` frames that end the contact, extended back over the
  stretch where `normal_force_sum` is below its value `window_frames` earlier (the
  load is falling). This is applied once the contact has ended, so the per-frame
  `slip_flag` there is not causal. The `m_off` frames alone are too short: on the
  synthetic fixtures the false slip spans the whole 0.2 to 0.3 s lift-off.
- Vendor flags sit in `vendor_*` columns beside ours and are never used for detection:
  PapillArray `is_contact`, pillars `in_contact`, any pillar `slip_state == 3`
  (SLIPPED, checked against Contactile's PTSDK header as vendored with
  `papillarray_ros_v2`; counted only while `is_sd_active`, the vendor's slip
  detection, is on) and the max `slip_state`. XELA reports none, so those are null.
- Topics are checked against the format's message type (`.../SensStream`,
  `.../SensorState`) before any frame is read, and so are override ids (an XELA id is
  accepted when it fits a mapping's `{sensor_pos}` template; the exact check repeats
  after detection, when the positions are known).
- Events: `sensor_kind = taxel`. Peaks go in `peak_contact_taxels` and
  `peak_shear_rate`; the camera columns `peak_contact_area_px` and `peak_flow_mag`
  are null. Event ids come from `events.EventIds` via `events.number_events`,
  the same allocator the camera path uses, so both kinds can share one table.
- Calibration reuse checks the same settings as the camera path (model, method,
  window, floor) plus the source format, signal and taxel count, and the store's
  atomic save is shared.

### Taxel defaults

All **provisional**: chosen from vendor specs and checked on the synthetic fixtures
only. No public XELA or Contactile recording has been run through them yet.

| Key | `xela_uskin` | `papillarray` | How chosen |
| --- | --- | --- | --- |
| `calibration.n_reference_frames` | 50 | 100 | About 0.5 s at XELA's ~100 Hz; 0.1 to 0.4 s at PapillArray's 250 to 1000 Hz. |
| `calibration.sigma_floor` | 4 counts | 0.02 N | Above the quantization step; a still taxel would otherwise make any flicker contact. |
| `contact.k_sigma` | 6 | 5 | Higher than the camera's 4: a taxel sensor has a few dozen elements, so each false-active one moves the score far more than a pixel does. |
| `contact.on_thresh` / `off_thresh` | 0.05 / 0.02 | 0.05 / 0.02 | Fractions, so they hold for any taxel count: one active taxel of 16 (0.0625) or of 9 (0.11) enters contact, none leaves it. |
| `contact.m_on` / `m_off` | 2 / 3 | 3 / 5 | 20 to 30 ms at XELA's rate; 12 to 20 ms at 250 Hz. |
| `slip.window_frames` | 5 | 10 | About 50 ms at XELA's rate; 10 to 40 ms for PapillArray. |
| `slip.rate_thresh` | 400 counts/s | 1.0 N/s | Well above the noise floor of the shear mean over a window; not tuned on real slips. |
| `slip.m_slip` | 2 | 3 | Debounce, as on the camera path. |

### Taxel failure modes

- **Slip while letting go.** The release window suppresses slip while the load
  falls at the end of a contact, so an object that slips out *as* the grip opens
  reads as a release, not a slip. A slip that starts before the load falls is kept
  up to the window. A rate of the shear-to-normal ratio could tell the two apart;
  not implemented.
- **Thresholds in sensor units.** XELA raw counts vary between units and models, and
  the server's force calibration is optional; the per-unit `overrides` exist for this.
- **Magnetic interference (XELA).** uSkin is magnetic (Hall effect): nearby magnets or
  motors shift the baseline; recalibrate in the working pose.
- **Touched during calibration.** Same as the camera path: a held press during the
  whole search window becomes the baseline.

## Planned

- Taxel benchmark on public data (see the taxel PR for the datasets found) and
  tuning of the provisional taxel defaults.
- A contact cue that survives marker gels and ambient light (see below).
- `slip_thresh` tuned against slip ground truth (see below).

## Benchmark findings

Numbers: [benchmarks/results/tactile_reduction.md](../../benchmarks/results/tactile_reduction.md)
(script output; 10 YCB-Slide real logs, 12 Touch and Go test trials).

- **Idle fraction per dataset.** YCB-Slide (DIGIT, real): 3.8 % of frames are idle
  according to the detector. Each log is a short approach followed by about a minute
  of continuous sliding contact. Touch and Go (GelSight with printed markers, handheld
  outdoors): 80.8 % of frames fall outside the dataset's labelled touch runs, an
  upper bound on idle since the labels are not exhaustive. The detector calls only
  1.6 % idle. Touch and Go is the dataset with approach / contact / release cycles,
  and the current detector can't exploit them.
- **Why contact never ends on Touch and Go (dev-split diagnostic).** In every test
  trial contact starts at the first touch and ends 0-1 times. Three candidate causes
  were tested on the dev split only (4 trials, read-only):
  (a) **touched reference:** the default window held labelled touch frames in 1 of
  4 dev trials, and rebuilding the reference from a known-idle window raised
  detector idle only from 0.9-14 % to 4-18 % (labels: 47-78 %). Minor.
  (b) **self-locking exit:** 10-40 frames after a labelled release, the score with a
  clean reference has a median of 0.06-0.24, 11-48× `off_thresh`, and 89-100 % of
  those frames sit above it. Without any hysteresis (contact = score > `on_thresh`)
  idle is still only 5.5-20 %. The exit rule is not what locks contact on.
  (c) **drift:** the median score of label-idle frames grows with time from the
  reference window: 0.003-0.025 within 10 s, 0.04-0.10 at 10-30 s, and 0.08-0.22
  beyond, which is the touch level (0.14-0.27). A static reference holds for about
  10 s. This is the main cause. What drifts (ambient light through the gel, marker
  offset, gel relaxation) isn't separated by these tests.
  The results JSON records each trial's calibration window, its labelled touch
  frames and the first contact frame. On the test split the window is touch-free in
  10 of 12 trials and contact starts at the first labelled touch, consistent with
  (c). Earlier exploration: a temporal-difference cue (frame-to-frame change), which
  needs no long-lived reference, scored AUC 0.90 / 0.94 on two dev trials.
  Planned fix (separate change): a time-local baseline. A motion cue marks press and
  release; the reference is re-taken after a release once the gel is quiet; drift
  updates are allowed during quiet idle. The defaults were not changed here.
- **Recall/precision on Touch and Go are not evidence of good detection.** Recall
  counts a labelled touch run as found if any of its frames is in contact; precision
  counts a detected contact event as correct if it overlaps a labelled run. With
  contact on for about 98 % of frames, both are high by construction. The labels are
  material labels on touch runs, not exhaustive per-frame contact annotations.
- **Long trials are capped.** Some Touch and Go trials run for tens of minutes, one
  of them 44 GB as raw MCAP. Each trial is measured on at most 6,000 frames
  (`--max-trial-frames`); the JSON marks the capped ones.

## Open problems (blockers, written up rather than pushed through)

- **Slip threshold.** `slip.slip_thresh` stays at its provisional 0.5 px/frame.
  Tuning it on YCB-Slide needs slip ground truth. The sensor poses that would give
  sliding speed live in pickled `.npy` files, which the converter deliberately does
  not load because unpickling runs code. They also need time-sync and object-mesh
  geometry to turn into contact or slip labels, which is beyond the weekend timebox.
  In the one real log inspected during development (`004_sugar_box/dataset_0`),
  sampled contact-frame flow was 0.01 to 0.17 px/frame. So the default flags little
  slip on slow handheld sliding. Options: accept loading the dataset's pickles (it is
  a known academic source), or hand-label a few clips, clearly marked as such.
- **Contact labels for YCB-Slide.** The real logs have none. The simulated logs ship
  per-frame contact masks, but in `004_sugar_box` sim every frame is in contact
  (0 % empty masks), so they cannot measure idle detection.
- **Contact that never ends on in-the-wild GelSight data.** See above: the dev
  diagnostic points to drift of the idle gel away from a static reference. The
  time-local baseline fix is needed before the edge-reduce numbers mean anything
  on such data.
