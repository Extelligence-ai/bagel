# Tactile detector notes (beta)

Tactile support is **beta** (camera and taxel sensors, the tasks, the dry run, and
tuning on your own data): the detector, its defaults and the time-local baseline
may change between releases, and the benchmark below shows where it still falls short.

Vision-based tactile sensors (GelSight Mini, DIGIT), and taxel sensors (XELA uSkin,
Contactile PapillArray; see [Taxel sensors](#taxel-sensors-xela-uskin-contactile-papillarray)). Every default lives in
[`defaults.yaml`](./defaults.yaml), one block per sensor model; per-unit overrides go
in the pipeline's `overrides` argument, keyed by `sensor_id`. Nothing here is a
learned model: the detector is a reference difference, a noise threshold, a
hysteresis state machine, a frame-to-frame motion cue and dense optical flow.

Three model blocks: `digit`, `gelsight_mini`, and `gelsight_markers` (GelSight-type
gels with printed markers used handheld or under ambient light, such as Touch and
Go's sensor: `gelsight_mini` plus a high-pass and the time-local baseline). Only
`gelsight_markers` uses the time-local baseline (below) by default; `digit` and
`gelsight_mini` keep one static reference per run, as before. Switching
`gelsight_mini` would change behaviour for existing users with no GelSight Mini
data behind it, and the time-local baseline is known to hurt slow, smooth contact
(YCB-Slide on DIGIT, below). Either is one override away:
`baseline: {mode: time_local}`.

## Defaults and how they were chosen

| Key | Default | How chosen |
| --- | --- | --- |
| `calibration.method` | `lowest_variance_window` | A recording is not guaranteed to start untouched. `median_first_n` is the spec's simpler method; use it when the start is known idle. Which still window is taken: see "Calibration window" below. |
| `calibration.n_reference_frames` | 30 | Spec default (0.5 s at 60 fps, 1 s at 30 fps). The median of 30 frames suppresses sensor noise; more frames only help if the gel is idle for longer. |
| `calibration.search_seconds` | 5.0 | Spec default (T = 5 s). 30 consecutive still frames inside the first 5 s become the reference (the stillest, unless that is a press; see "Calibration window"). |
| `calibration.max_search_frames` | 1000 | Not in the spec. A memory bound on the search window (5 s at 200 fps), for streams whose clocks stall. |
| `calibration.sigma_floor` | 2.0 gray levels | Not in the spec. Per-pixel std is clamped up to this. Without it a pixel that never moved in the reference window (std 0, common after JPEG and blur) turns a one-level flicker into contact. 2.0 is a conservative guess, not a measurement; provisional until checked on real units. |
| `preprocess.highpass_sigma` | 0 (`gelsight_markers`: 5.0 px) | Frame minus a Gaussian of this sigma, after the blur: removes the slow brightness gradients that ambient light through the gel adds, keeps marker displacement and local deformation. Tuned on the Touch and Go dev split, where it raises detector idle from 26 % to 53 % at the final code (labels: 75 %). It erases the smooth imprint of markerless gels (on YCB-Slide's DIGIT it left 99.9 % of frames idle; it also blanks the synthetic fixture), so it is off for `digit` and `gelsight_mini`. Changing it invalidates a stored calibration; calibrations stored before it existed count as 0. |
| `preprocess.blur_ksize` | 5 | 5x5 Gaussian before scoring (and before calibration, so sigma matches). Suppresses pixel noise; small enough not to merge separate contacts at QVGA. Scoring is grayscale. Flow is also computed on grayscale, because Farneback is single-channel; RGB would need a per-channel flow and a fusion rule. |
| `contact.k_sigma` | 4.0 | Spec default (k = 4). At 4 sigma a Gaussian-noise pixel is active about 0.006 % of the time, before the morphological open removes isolated pixels. |
| `contact.open_ksize` | 5 | Elliptical 5x5 open: removes isolated noise pixels and thin edges, keeps any contact larger than about 5 px across. |
| `contact.on_thresh` / `off_thresh` | 0.01 / 0.005 | Spec defaults: enter at 1 % of the image active, leave below 0.5 %. The gap stops a contact near threshold from chattering. |
| `contact.m_on` / `m_off` | 2 / 3 | Spec defaults: 2 frames to enter, 3 to leave. At 30 to 60 fps this adds 33 to 100 ms of latency, covered by the 200 ms padding. |
| `slip.slip_thresh` | 0.5 px/frame | **Provisional, not tuned on any real data.** Tuning it needs slip ground truth: users can label slip on their own recordings and tune it per unit (beta; see "Tuning on your own data"). Today's value separates the synthetic fixture cleanly (static contact flow 0.01 to 0.06, sliding 0.67 to 0.75 px/frame) and nothing more. Units are pixels per frame, so the right value scales with frame rate and resolution: a 30 fps stream of the same motion shows twice the flow of a 60 fps one. |
| `slip.m_slip` | 2 | Spec default. |
| `slip.farneback.*` | 0.5 / 3 / 15 / 3 / 5 / 1.2 | OpenCV's documented example values for `calcOpticalFlowFarneback`. |
| `drift.enabled` / `alpha` | false / 0.01 | Spec defaults: off everywhere, including `gelsight_markers` (the time-local baseline relies on re-referencing; on the Touch and Go dev split enabling drift changed idle by under 1 point). Static mode: the reference is EMA-updated on idle frames (score below `off_thresh`, not in contact). Time-local mode: on quiet idle frames only, skipped while the touch guard holds (the gel still pressed inside the last contact's region). Every update is logged at INFO, as is every time-local re-reference. Updates are in memory for that run only; the stored calibration is not rewritten. |
| `motion.k_sigma` | 4.0 | A pixel moved when `|frame_t - frame_(t-lag)|` exceeds k times its calibrated noise sigma. Dev sweep 3 vs 4: 4 gave higher idle at equal recall. |
| `motion.lag_seconds` | 0.1 | Compare with the newest frame at least this old, not the previous frame. A one-frame difference missed slow presses entirely (the synthetic fixture's 0.3 s press never cleared the noise threshold, so contact never started); 0.05 / 0.1 / 0.2 s on dev: 0.1 best. |
| `motion.border_frac` | 0.05 | The gel area is the frame minus this margin per side (housing edges, vignetting). Not tuned. |
| `motion.onset_thresh` / `quiet_thresh` | 0.005 / 0.003 | `motion_score` (moved-pixel fraction after the open) above onset marks a press or release; below quiet the gel is still. Dev sweep over 0.002-0.01 / 0.001-0.005; idle moved 57-63 %, recall 0.88-0.92. |
| `baseline.mode` | `static` (`digit`, `gelsight_mini`), `time_local` (`gelsight_markers`) | See "Time-local baseline". `digit` stays static because time-local raised YCB-Slide's detector idle from 3.8 % to 33 %: its slow slides over smooth objects never cross the motion onset, so contact cannot start. |
| `baseline.quiet_seconds` | 0.5 | Quiet idle this long after a motion episode re-takes the reference (median of those quiet frames, at most `n_reference_frames`). From the diagnostic's proposal; Touch and Go gaps between touches are 1-3 s. |
| `baseline.onset_seconds` | 0.5 | Contact may start only this soon after a motion onset. |
| `baseline.release_quiet_seconds` / `release_ratio` | 0.0 / 0.6 | In contact, a quiet frame whose score is below `release_ratio` of the contact's peak ends it (drift keeps a released gel's score above `off_thresh`). First dev pass: 0.3 left contact stuck after most touches, 0.5 best, 0.4 and 0.6 worse, and a peak over a sliding 0.5-2 s window instead of the whole contact was worse. After the re-reference fix (touch guard), 0.6 edged out 0.5 at every guard tried. |
| `baseline.touch_guard_ratio` / `guard_max_region_frac` | 0.4 / 0.8 | The touch guard: no re-reference, no EMA drift and no buffering of quiet frames while the gel is still pressed where the last contact was. Judged only inside the last contact's region (its active mask at the contact's peak): guarded while the active fraction inside minus the active fraction outside is at least `touch_guard_ratio`. A partly pressed gel is active inside and not outside; drift after a release is spread over the whole gel and raises both, so it no longer blocks re-referencing. The region is cleared when a re-reference is taken. A region wider than `guard_max_region_frac` of the frame cannot separate the two and is ignored (never reached on dev; 0.8 because the synthetic fixture's contacts cover half its small frame). Dev idle: 0.2 → 33 %, 0.25 → 53 %, 0.3-0.5 → 60.2-60.4 % (a plateau; 0.4 is its middle). The first guard compared the whole-frame score with the touch's peak; on the long test trials drift kept that above the guard and no re-reference happened (see "Benchmark findings"). Below the guard, the detector keeps the reference each re-reference replaced until the next contact starts, and restores it when a would-be contact frame scores below `off_thresh` against it (a light residual press taken as idle, then lifted); this uses no new threshold. |
| `motion.max_lag_frames` | 30 | The lag buffer never holds more frames than this, so stalled or backwards header stamps cannot grow it (0.1 s at 300 fps). Not tuned. |
| `reduction.pre_seconds` / `post_seconds` | 0.2 / 0.2 | Spec default (200 ms each side). |
| `runtime.opencv_threads` | 1 | Farneback output changes with OpenCV's thread count. With one thread and the pinned `opencv-python-headless==4.10.0.84`, runs on one machine are bit-for-bit repeatable. Across machines they are not: on the synthetic fixture, Linux arm64 (host and image) gives flow values (`flow_mag_mean`, `shear_x`/`shear_y`, `peak_flow_mag`) that differ in the last bits from macOS arm64, macOS x86_64 and Linux x86_64, which agree. Events and kept frames were the same everywhere; a score within a rounding error of a threshold could still decide differently. Taxel outputs matched on all four. |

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
  calibration method, N, T, `max_search_frames`, `sigma_floor`, `blur_ksize` or
  `highpass_sigma` differ
  from what the stored reference was made with, or when the frame size differs.
- Calibration window (`lowest_variance_window`, since 2.5.18). An idle gel and a
  gel held still under a press are equally still, so the stillest window could be
  a held press; a pressed reference inverts contact (touches read as releases).
  Windows within 50 % of the stillest window's variance count as still
  (`STILL_WINDOW_TOLERANCE`), and the earliest of them is the reference: the idle
  start whenever the recording starts untouched. This is the taxel rule without its
  load check (a camera has no load sign; see "Touched during calibration"). The rule
  is recorded in the stored settings (`window_rule: earliest_within_0.5`), so a
  camera calibration stored by 2.5.17 or earlier (the stillest window) is recomputed
  once on its next run (see "Stored calibrations from older releases").
  - Chosen on the Touch and Go dev split. Side by side (4 trials, 10,253 frames):

    | Rule | Detector idle | Contact events / labelled touches | Outside labels | Frame precision | Frame recall | Windows moved vs 2.5.17 |
    | --- | ---: | ---: | ---: | ---: | ---: | ---: |
    | Stillest (2.5.17) | 60.3 % | 115 / 96 | 19 | 57.2 % | 90.7 % | - |
    | Stillest unless it reads as contact against the earliest still window (reviewed, not shipped) | 60.4 % | 115 / 96 | 19 | 57.4 % | 90.8 % | 1 of 4 |
    | **Earliest within 50 % (2.5.18)** | 60.5 % | 115 / 96 | 19 | 57.5 % | 90.6 % | 3 of 4 |

    Per trial, earliest-still has the same contact events and detected touches as
    both others in every trial; at frame level it has 1 labelled contact frame fewer
    in 20220318_020426 (632 to 631) and 3 fewer in 20220417_024512 (514 to 511,
    slips 72 to 70), with fewer contact frames overall. No rule picks a window with
    a different labelled touch: in 20220410_032149 all three pick frames 0-29,
    which hold 20 frames of a labelled touch, yet their median scores 0.008 %
    against the idle frames 0-9 (the touch ramps in slowly), so the reference is
    effectively idle. That trial is the "touched reference in 1 of 4" of the dev
    diagnostic.
  - The reviewed variant was dropped: with a pressed start it takes the press like
    earliest-still does, and it keeps a stillest press too light for its fixed
    contact test (4 sigma on 1 % of pixels) even after an idle start, which
    earliest-still does not.
  - YCB-Slide and the synthetic fixture were used to check for regressions and to
    count moved windows, not to choose: the rule was decided on the dev criterion
    above. In run 6 (the test-split run that includes YCB-Slide) the camera window
    moved to an earlier start in all 10 YCB-Slide logs against 2.5.17 (8 against
    run 5), and
    detector idle went from 3.8 % (2.5.17) and 3.6 % (run 5) to 2.5 %. Most of the
    drop is one log, 004_sugar_box/dataset_0: the window moved from frame 102 to 0
    and its first contact from frame 694 to 248 (idle 19.0 % to 6.8 % of that log).
    Its gel changes gradually from about frame 60 on (mean absolute difference from
    frames 0-29 grows from 0.5 to 3.3 grey levels by frame 680), which fits a slow
    approach or drift alike; YCB-Slide has no contact labels, so which first contact
    is right is not known. Nothing was changed because of it. A window near the
    global median of the search frames was also tried on dev and was worse (in 20220410_032149 the gel drifts after the first release, so
    the global median sits 5 % of the pixels away from the idle start).
  - A camera has no sign for load. Spatial gradient energy, the obvious candidate,
    rises under a press on the synthetic fixture (about 2x) but falls on the Touch
    and Go marker gel (labelled-touch windows 15-40 % below idle ones).
- Stored calibrations from older releases. Each path keeps an ordered list of the
  window rules it has shipped. A stored calibration is recomputed only when its rule
  is older than this release's (camera: none, i.e. 2.5.17 and earlier; taxel: none
  or `earliest_within_0.5`, i.e. 2.5.12 to 2.5.17), once, with a WARNING naming both
  rules. The old calibration is kept, never read again, at
  `<store>/retired/<unit dir>-<its created_at_ns>`, and the new one records
  `recomputed_from` (old rule, old `created_at_ns`, `kept_at`) in its settings.
  The copy is made under the unit's lock and only if the stored calibration is
  still the one loaded: if another run replaced it meanwhile, nothing is copied and
  `kept_at` is null, and an existing archive is never overwritten. The rules written
  by pre-release builds of 2.5.18 (camera `stillest_unless_it_differs_from_earliest_within_0.5`
  with or without `_k4_on0.01`, which the run-5 benchmark store holds; taxel
  `earliest_within_0.5_unless_it_differs_from_least_load_within_1`) are listed as
  older. Any other unknown rule, including a typo or a hand edit, counts as newer
  and is kept. Restoring a retired copy means setting its `window_rule` to the
  current one (runbook). More than 10 retired copies of one unit log a WARNING. A
  rule this release does not know comes from a newer release and is reused, so a
  newer and an older Bagel sharing a store do not recompute back and forth. Bagel
  2.5.17 has no such ordering; see the runbook's upgrade note.
- Concurrent runs on one `sensor_id`. Saves are atomic and locked per unit, but
  looking a calibration up, deciding to recompute (a missing one, `recalibrate`, or
  an older window rule) and saving the new one are separate steps, not one locked
  section: the search window is buffered from the stream in between. Two runs that
  both find nothing (or both find an older rule) each calibrate from their own log,
  each detects against its own, and the last save wins; with an older rule both
  keep the old calibration aside. Locking across the buffering would block one run
  on the other's streaming, so it is not done.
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
- Stalled or repeated header stamps. On the stamp, every frame of a stall has the
  same time, so one touch inside it would keep, and tag as that contact, the whole
  stalled interval; the taxel shear rate (dt 0) and the `time_local` baseline's
  quiet and onset windows would stop working too. So an analysis (camera or taxel)
  first runs on header stamps; if some mapped sensor's stamps stall, it logs a
  WARNING naming the sensor ("stood still" or "went back", for how long) and runs
  detection again on MCAP log time, reusing the first pass's calibrations. Then
  everything timed uses log time, for every sensor of the run: detection, events,
  the frames' `event_id`, kept windows, the dry run's seconds and clip picking
  (one clock, because kept windows are united across sensors and events must
  compare). A stalled run is read twice; a normal run once, unchanged.
  - A sensor stalls when frames whose stamp is not past every earlier stamp last
    longer than 0.1 s of log time, or a stamp goes back more than 0.1 s
    (`events.STALL_TOLERANCE_NS`). Below that, a frame is selected at most 0.1 s
    off, inside the default 0.2 s padding, so an isolated duplicate stamp keeps the
    run on header time instead of moving every healthy sensor onto log time (which
    shifts their events by the header-to-log latency).
  - Below the threshold the run stays on header time, but the taxel shear rate
    does not trust the stamps across a stall: when a stamp in its window did not
    advance (repeated or went back), dt is the log-time difference. Otherwise an
    80 ms repeat shrinks or stretches dt and splits one slip into two.
    Re-detection on log time logs "Re-detecting <sensor> on log time with the
    calibration of this run's first pass", not "Reusing stored calibration".
  - `tactile_events.clock` and `tactile_calibration.clock` say which clock a run
    used (`header` or `log_time`), and so does the dry run's `clock`. The frame
    tables always record the header stamp in `timestamp_ns`; with `log_time`, join
    events to frames by `event_id`, not by time.
- `motion_score` in `tactile_frames` is the frame's moved-pixel fraction (time-local
  mode only; null in static mode). Look at it next to `contact_score` when tuning
  `motion.*`.
- The `tactile` and `cv` extras conflict (two OpenCV builds that both provide `cv2`);
  uv refuses to install both.

## Time-local baseline (beta)

A static reference only holds for seconds on handheld or outdoor gels: light through
the gel, marker offset and gel relaxation change the idle image, and after about
10 s idle frames score like touches (dev-split diagnostic below). With
`baseline.mode: time_local` the stored reference only starts the run:

1. **Motion cue.** Per frame, `motion_score` = fraction of the gel area where the
   preprocessed frame differs from the one `lag_seconds` earlier by more than
   `motion.k_sigma` sigma, after the same morphological open as contact.
2. **Onset gate.** Out of contact the hysteresis sees the contact score only within
   `onset_seconds` of a motion onset, else 0: a gel that drifts while still cannot
   start a contact. The release's own motion is not an onset.
3. **Release.** In contact, a quiet frame (after `release_quiet_seconds`) whose score
   is below `release_ratio` of the contact's peak counts as below `off_thresh`, so
   the unchanged hysteresis exits after `m_off` such frames. The plain `off_thresh`
   exit still works.
4. **Re-reference.** After any motion episode, once the gel has been quiet and out
   of contact for `quiet_seconds`, the reference becomes the median of those quiet
   frames. Frames in contact, or where the gel is still pressed inside the last
   contact's region (the touch guard, below), reset that quiet clock and are never
   buffered. With
   `drift` enabled, quiet idle frames EMA-update the reference in between, under the
   same guard. Each re-reference and update is logged at INFO.
5. **Calibration.** The stored per-unit calibration is the initial reference plus
   the per-pixel noise model (which also scales the motion threshold). Re-references
   live in memory for one run; storage and reuse are unchanged.

The hysteresis machine and event extraction are the same code as before (they take
scalar streams), so the taxel path is untouched. Time-local mode needs each frame's
timestamp (`VisionDetector.update(gray, timestamp_ns)`).

## Known failure modes

- **Touched during calibration.** If the gel is pressed and held still for the
  whole search window, the reference is a contact; touches then read as releases.
  **A camera run that starts pressed may calibrate on the press**: the earliest
  still window is the press, unless the later idle stretch is stiller than the
  press by more than the 50 % tolerance. A camera has no sign for "more load" (a
  press can brighten or darken the gel, and the high-pass removes the mean), so
  unlike the taxel rule nothing tells a pressed start from an idle one. 2.5.17 took
  whichever was stiller, a coin toss when both are equally still. The remedy: start
  recordings with the gel untouched, or recalibrate (`recalibrate: true` on a clean
  recording, or `median_first_n` on a known-idle start).
- **Lighting drift.** Gel LEDs warm up and room light leaks through thin gels, so
  the reference drifts over minutes and idle frames creep toward `on_thresh`.
  `gelsight_markers` handles this with the time-local baseline; for the static
  blocks enable `drift`, switch to `baseline: {mode: time_local}`, or recalibrate
  per session. In static mode EMA drift also absorbs a
  very slow, steady press, so leave it off there when contacts can last minutes.
- **Time-local: slow contact with no motion onset.** A press or slide too slow or
  too smooth to move `onset_thresh` of the gel within `lag_seconds` never starts a
  contact. This is why `digit` stays static (YCB-Slide). Lower `motion.onset_thresh`
  or raise `lag_seconds`, or use `baseline.mode: static`.
- **Time-local: release misread during contact.** If the score of an ongoing contact
  falls below `release_ratio` (0.6) of its peak while the gel is quiet (a sliding contact moving onto a
  smoother patch, a grasp loosening), the contact ends early. The touch guard keeps
  the still-touching gel from becoming the reference while it stays pressed inside
  the last contact's region. A press too light to clear `touch_guard_ratio` there
  can still be taken as the reference while pressed; when it is lifted, the frame
  then matches the reference that re-reference replaced, so that one is restored
  (logged) instead of starting a contact that would never end. **Only one prior
  reference is kept**: the one the latest re-reference replaced, dropped when a
  contact starts. Two re-references with no contact between them (e.g. a long light
  press re-referenced twice) leave only the second one's predecessor restorable, so
  a restore goes back one step, never to the reference before that. A contact that
  slid out of its region before stopping is not covered by either. Lower
  `release_ratio` for such units, at the cost of contacts that stay on after
  drifting releases.
- **Time-local: drift larger than the touch.** After some Touch and Go releases the
  idle score keeps rising to above the touch's own peak (the handheld gel moving into
  different light), and no release is seen until the next quiet idle spell after a
  later contact. Contacts then run long.
- **High-pass on smooth gels.** `highpass_sigma` keeps marker displacement and fine
  texture but removes a smooth imprint; on markerless gels it hides contact. Use
  `gelsight_markers` only for marker gels.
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

Beta, like the rest of the modality; every taxel threshold is provisional.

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
- Calibration window (`lowest_variance_window`): the earliest still stretch, i.e.
  the earliest window whose variance is within 50 % of the least
  (`STILL_WINDOW_TOLERANCE`), not the single stillest one, unless that window is
  under load. A taxel at rest and one under a steady press are equally still (only
  noise moves either), so the stillest window was a coin toss between the idle start
  and the first hold; a hold baseline inverts contact, misses the slide and reads
  the release as slip.
  - Load (since 2.5.18): the earliest still window is a hold when the run starts in
    contact or idles for less than N frames first. So the least-loaded window (the
    lowest mean `|z|`) among the windows within 100 % of the least variance
    (`LOAD_WINDOW_TOLERANCE`, so an idle stretch up to twice as noisy as a hold
    still competes) is found, and the earliest still window is kept unless its
    normal axis reads as contact against it (at least 5 % of the taxels differ by
    more than 5 times its noise, clamped up to `sigma_floor`, on window means; fixed
    values, named in `window_rule`, so tuning `contact` keeps the calibration); then
    the least-loaded window is taken. A normal run, whose earliest still window is idle,
    calibrates exactly as in 2.5.13 to 2.5.17. `|z|` is zero at rest for tared
    signals (PapillArray force and displacement, XELA forces); for raw XELA counts
    the rule assumes z rises under a press, as in the synthetic model.
  - The rule is part of the stored settings (`window_rule`), so a taxel calibration
    stored by 2.5.12 or earlier (no rule: the stillest window) or by 2.5.13 to
    2.5.17 (`earliest_within_0.5`) is a settings mismatch and is recomputed once on
    its next run, with a WARNING naming the old and new rule.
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
- **Touched during calibration.** A held press during the whole search window (no
  idle window in the first `search_seconds`) becomes the baseline. Runs that start
  in contact, or idle for less than `n_reference_frames` (0.5 s on XELA), are covered
  by the load preference since 2.5.18 as long as an idle stretch follows inside the
  search window; on raw XELA counts this relies on z rising under a press.

## Tuning on your own data (beta)

`python -m bagel_mcp.tactile pick-clips` / `tune` (`clips.py`, `tune.py`, the page in
`label_page/`; walkthrough in `doc/runbooks/tactile_sensors.md`, step 6). Design
decisions:

- **Per unit, from the user's labels, never shipped labels.** Thresholds depend on the
  gel, the lighting and the unit. The output is an `overrides` entry keyed by
  `sensor_id` in the user's pipeline file; `defaults.yaml` is never written. Labels
  made on Bagel's own dev clips (including agent-proposed ones) are not a basis for
  changing the defaults.
- **Only the thresholds that act after the per-frame numbers**: `on_thresh`,
  `off_thresh`, `slip_thresh`. The picker stores each clip frame's `contact_score` and
  the flow inside the contact mask (measured on every frame, not only in contact), so
  tuning replays `Hysteresis` and the slip `RunFilter` on scalars for a grid of
  candidates, with no OpenCV and no second read of the log. A fingerprint of every
  other setting is stored with the clips; changing one (e.g. `k_sigma`) makes `tune`
  refuse the clips.
- **Replay is per clip, with its lead-in.** The picker stores the scores of up to two
  clip lengths before each clip. The hysteresis is replayed over lead-in plus clip
  from every state the detector could be in when the lead-in starts (idle or in
  contact, with any partial run), and only frames where all of them agree are
  scored. A clip that opens mid-touch with scores between `off_thresh` and
  `on_thresh` is not misread as idle; its frames count once the scores settle the
  state. The slip debounce has history too: the flow of the last 16 lead-in
  frames is stored, and the run filter is replayed over it twice (frames whose
  condition can't be told taken as true, then as false). Slip is scored only where
  both agree, so a slip already running when the clip starts is flagged from its
  first frame, as in the detector.
- **Only exact for the static reference with drift off.** With drift the reference
  is updated on frames below `off_thresh`. A time-local baseline re-references,
  restores the prior reference and gates the score by the contact state. In both,
  the stored scores would depend on the thresholds being tuned, so `tune` refuses
  such units (`replay_blocker`), pointing at the runbook. `pick-clips` accepts them:
  for these units its second pass runs the detector over every frame, exactly as the
  first pass did, and reads back the mask each frame was scored with (`last_mask`),
  so the flow trace follows the moving reference. The manifest marks them
  `"tunable": false`. Tuning a time-local unit needs a replay through the detector
  itself (every candidate re-runs the clip's full history), not yet built.
- **Search.** `on_thresh` candidates are midpoints between observed scores (at most
  64), `off_thresh` is 25/50/75/100 % of it; `slip_thresh` is searched after contact,
  with the accepted contact. Objective: contact F1 per frame, slip F1 per labelled slip
  (a detected run within `--tolerance` frames counts). Ties go to the value nearest
  the current one, so the result is deterministic and moves only as far as the labels
  ask.
- **Held out by time, gated on the held-out score.** Clips are picked at least one
  clip length apart, and clips closer than that stay on one side of the split, so one
  touch can't be in both. Every third group is held out. A part is tuned only with 3+
  labelled segments in training and 2+ held out (6+ labelled clips per sensor), and
  written only if its held-out F1 beats today's by `--min-gain` (0.02): with a
  64-candidate search and a dozen clips, a training-only gain is likely overfitting.
- **Writes are atomic and keep every backup.** Temporary file plus `os.replace`;
  the first backup is `<file>.bak`, later ones are timestamped.
- **Camera only.** Taxel sensors have no frames to label by eye; their tuning needs a
  different labelling aid.

## Planned

- Taxel benchmark on public data (see the taxel PR for the datasets found) and
  tuning of the provisional taxel defaults.
- `slip_thresh` tuned per unit against slip labels users make on their own
  recordings: see "Tuning on your own data". The shipped default is unchanged.

## Benchmark findings

Numbers: [benchmarks/results/tactile_reduction.md](../../benchmarks/results/tactile_reduction.md)
(script output; 10 YCB-Slide real logs, 12 Touch and Go test trials).

- **Numbers** (script output: `tactile_reduction.dev.md`, `tactile_reduction.md`
  for test, `tactile_reduction.holdout.md`, all generated from the clean commit
  `aa75792` (2.5.18); earlier test runs in `benchmarks/results/history/`).
  **This is the sixth run on the Touch and Go test split, and runs 3 onward are
  test-informed.** A first attempt at run 6, from the same commit, aborted when the
  disk filled after printing per-trial lines for the 10 YCB-Slide logs and 6 of the
  12 test trials; nothing was chosen from it, and run 6 was rerun unchanged. Run 1 (`64d54a8`) had a bug: a partly pressed gel could become
  the reference, turning its lift into a contact that never ended. Run 2 (`f391c39`)
  fixed that with a guard on the whole-frame score, which also refused re-references
  when drift followed a release and regressed on the long walking trials. The region
  guard of run 3 (`a1d87f1`) was designed **after seeing run 2 on the test split**,
  so runs 3 to 6 are not unbiased held-out estimates. Run 4 adds a review fix
  (undoing a re-reference whose lift matches the replaced reference); it did not
  change the dev numbers. Run 5 (`638e050`) changes only the calibration window
  rule ("Calibration window" above), chosen on the dev split and the synthetic
  fixture; on the test split every trial kept its window and its results, so run 5
  equals run 4 there. Run 6 (`aa75792`) replaces that rule, after review, with the
  earliest window within 50 % of the least variance, decided on the dev split
  alone; nothing was chosen from run 6's numbers. Thresholds were tuned on the dev split only, and each run is
  reported as it came out.
  - YCB-Slide (DIGIT, static baseline): 2.5 % idle by the detector (2.5.17: 3.8 %;
    run 5: 3.6 %). The window moved earlier in all 10 logs, and one log,
    004_sugar_box/dataset_0, accounts for most of the drop; YCB-Slide has no labels
    to say whether its earlier first contact is right (see "Calibration window").
  - Touch and Go **dev** (4 trials, 10,253 frames, `gelsight_markers`): detector
    idle 60.5 % (labels 74.9 %; static reference 2.4 %), 115 contact events for 96
    labelled touches (static 10), 0 spanning several touches, 19 overlapping none;
    frame precision 57.5 %, frame recall 90.6 % (2.5.17: 60.3 %, 57.2 %, 90.7 %;
    3 of 4 trials' windows moved).
  - Touch and Go **test** (12 trials, 38,225 frames, run 6): detector idle 39.2 %
    (labels 80.8 %), 302 contact events for 266 labelled touches, 11 spanning several
    and 73 overlapping none; frame precision 31.2 %, frame recall 98.9 % (run 5:
    39.0 %, 303, 74, 31.1 %, 98.9 %). The window moved earlier in 10 of 12 trials;
    every trial's first contact frame is unchanged. The script still flags
    recall/precision as degenerate (39.2 % idle is just under half the label idle).
  - **Clean check** (`tactile_reduction.holdout.md`): trial 20220318_022611, the
    only downloaded labelled trial outside the dev and test sample, which no
    decision looked at (run three times, at `0450826`, `638e050` and `aa75792`,
    with the same results). 436 frames: idle 43.6 % (labels 60.3 %), all 6 labelled
    touches found in 5 contact events (one spans two touches), none outside the
    labels; frame precision 58.5 %, frame recall 83.2 %. One short trial; it says
    nothing about the long walking trials.

    | Test trials | Frames | Static (#344) | Run 1 (bug) | Run 2 (whole-frame guard) | Run 3 (region guard, test-informed) | Run 4 (test-informed) | Run 5 (test-informed) | Run 6 (this code, test-informed) | Labels |
    | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
    | 6 short | 2,225 | 11.6 % idle | 53.3 % | 53.3 % | 53.3 % | 53.3 % | 53.3 % | 53.5 % | 59.6 % |
    | 6 long (walking, capped at 6,000) | 36,000 | 1.0 % | 46.3 % | 13.4 % | 38.1 % | 38.2 % | 38.2 % | 38.3 % | 82.1 % |
    | all 12 | 38,225 | 1.6 % | 46.7 % | 15.8 % | 39.0 % | 39.0 % | 39.0 % | 39.2 % | 80.8 % |

    The short trials get one contact event per labelled touch in every time-local
    run (29 / 29). On the long trials the region guard recovers most of run 2's loss,
    but 20220512_201754 stays stuck (9 % idle, 13 events for 32 touches) in runs 3
    to 6 alike, so the light-residual case that run 4 fixes is not what holds it;
    the long trials also carry most of the 73 events outside the labels.
- **How the defaults were tuned (dev split only).** Time-local baseline without the
  high-pass (`gelsight_mini` settings with `baseline.mode: time_local`): about 26 %
  idle. With `highpass_sigma: 5` (`gelsight_markers`): 60.3 %. The high-pass alone,
  with the static reference: 7 %. The time-local baseline is what ends contacts;
  the high-pass removes the light gradients that kept the local score up.
- **Remaining gap on Touch and Go.** The long walking trials: the handheld gel moves
  and changes its light between touches, which the motion cue reads as onsets (some
  are real unlabelled touches, many are not: 73 test events overlap no label), and
  one trial still never re-references. The short trials match the labels.
- **Why contact never ended with the static reference (dev-split diagnostic, the
  basis of the time-local baseline).** In every test trial contact started at the
  first touch and ended 0-1 times. Three candidate causes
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
  The fix is the time-local baseline above.
- **Reading recall/precision on Touch and Go.** Recall counts a labelled touch run
  as found if any of its frames is in contact; precision counts a detected contact
  event as correct if it overlaps a labelled run. With the static reference contact
  was on for about 98 % of frames and both were high by construction. With event
  counts now close to the labelled ones they mean more, but the labels are material
  labels on touch runs, not exhaustive per-frame contact annotations, so
  unlabelled real touches count against precision.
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
  a known academic source), or hand-label a few clips, clearly marked as such. The
  planned route is the second, done by users on their own data in a separate
  feature; until then the threshold stays provisional.
- **Contact labels for YCB-Slide.** The real logs have none. The simulated logs ship
  per-frame contact masks, but in `004_sugar_box` sim every frame is in contact
  (0 % empty masks), so they cannot measure idle detection.
- **Touch guard vs drift.** The first whole-frame guard refused re-references on
  drifting long trials (Touch and Go test idle 46.7 % → 15.8 %). The guard now
  judges only the last contact's region against the rest of the gel; see
  "Benchmark findings" for how the third and fourth test runs came out.
- **Time-local baseline for smooth gels.** It regressed YCB-Slide (slow slides on
  DIGIT start no motion onset), so `digit` keeps the static reference. A second
  entry path for slow, motion-free contacts would let smooth gels use it too.
