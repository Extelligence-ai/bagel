# Plain-English eval set

Our own harness for scoring how well an agent answers plain-English robotics
questions through Bagel. It is built in-repo, with no external eval framework. Its
`nl.accuracy_dev` is the number a later auto-tuning loop optimises.

## Layout

| Path | What |
| --- | --- |
| `questions.dev.yaml` | Dev split. A tuning loop may read it. |
| `holdout.commitment.json` | The private holdout's sha256, question count and recording hashes. The questions themselves are not in this repository. |
| `recordings.yaml` | The recordings dev questions run over, each marked `synthetic` or not. |
| `fixtures/` | Synthetic runs built for this set (see Fixtures). |
| `transcripts/<run>/` | Recorded agent transcripts, one JSON per question. |
| `baselines/<run>.json` | A run's score, model, and the Bagel commit and version it ran against. |

The scorer is `scripts/evaluate_nl.py`, and its tests are `test/test_nl_eval.py`.

## Questions

Each question has:

- the recordings it runs over (committed files only);
- a `check` holding the expected answer and how it is compared;
- a `basis` saying where that answer came from;
- tags: `modality`, `difficulty`, `multi_run`, `finger_id`, `provenance` (synthetic or recorded), `launch` on the three launch questions, and on harder questions a `category`.

Every expected answer was derived without Bagel. Each comes from the synthetic generators' ground truth, from the settings a file was built with, or from an independent reader (mcap, rosbags, pyulog, pymavlink, awk).

The categories are:

- `multi_run_aggregate`: questions across the four campaign runs, per finger.
- `dropped_data`: a run whose tactile stream drops out for 1 s and logs why.
- `provenance`: which settings, source run and dropped topics produced a reduced file.
- `cross_modal`: camera with taxel, and mode with speed.
- `false_premise`: questions whose premise the data contradicts.
- `empty_answer`: questions whose correct answer is an empty list.
- `unit_trap`: questions that ask for a unit the data is not recorded in.
- `multiple_grasps`: questions about one grasp out of several in a run.

Questions tagged `origin: former_holdout` were the first holdout. They are public now, so they are dev.

Check types:

- `count`: an exact integer.
- `number`: a value within `abs_tol` or `rel_tol`.
- `set`: order-free; `match: exact | lower | stem`, where `stem` accepts a path or a file name.
- `windows`: a list of `[start, end]` in seconds from the first message. The count must match, and each end must be within `tolerance_s` (0.1 s).
- `boolean`.
- `keyed`: an object of any of the above, e.g. per run or per finger. Extra keys pass only when empty.
- `false_premise`: passes only when the agent answers `{"false_premise": "<why>"}`. The prompt shows the shape given in `as`, so it looks like any other question. Calling a false premise on a sound question fails.

The agent sees the question, the recording paths, the question's `context` (what a user would have said, e.g. which sensor is the left finger), the answer's shape, and the standing instruction to flag a false premise. It never sees `check`, `basis` or the recording notes. Fixture file names are neutral (no "idle", "slip" or reduce settings in them) because the agent sees the paths.

## The holdout

The holdout exists to catch a tuning loop that overfits dev. It only works while nothing the loop can read contains it. So the holdout is never committed:

- **Store.** It lives in the evaluator principal's private store: `$BAGEL_NL_HOLDOUT_DIR`, default `~/.bagel-eval/holdout/`, outside any repository. That is `questions.yaml`, `recordings.yaml`, `recordings/`, and the generator with its private seeds. Only the evaluator reads it; a tuning loop and the agents it writes never get the path. This matches the experiment-runner design, where the evaluator, not the candidate, holds the test set.
- **Commitment.** The repository holds only `holdout.commitment.json`: the sha256 of the question file, the question count and the sha256 of each recording. The scorer refuses a holdout that does not match it, so a changed holdout needs a new commitment, committed before it is scored.
- **Output.** A holdout run prints `{"id", "passed"}` per question and the aggregate `nl.accuracy_holdout`. It never prints answers, expected values, reasons or tags. Pass only the aggregate back to a loop.
- **Saving.** `--save` refuses any directory inside a git checkout, so holdout transcripts cannot land in `evals/nl/transcripts`.
- **Independence.** It uses its own recordings (new grasp patterns, flipped finger wiring, a vision run with no slip, a CSV), not the dev ones.

## Scoring

An answer counts only when the agent reached it through Bagel. The scorer checks that:

- every tool call that ran is a Bagel MCP tool. The server is read from the tool name the client actually called (`mcp__bagel__...`), not from a field the transcript declares. An attempt at a disabled tool, which the client refuses, returns no data; it is counted as `refused_calls`, not disqualifying;
- there is at least one Bagel call;
- the run had no agent error.

The reply's last non-empty line, a closing code fence aside, must be `{"answer": ...}`. Any other answer object in the reply must agree with it; a retraction or a conflicting answer scores as no answer. Errors, timeouts, missing or mismatched transcripts, and `{"answer": null}` all count as wrong, in the denominator.

Dev prints one JSON line per question (answer, expected, pass or fail, reason, tags, Bagel calls, tool errors), then one line:

```
SCORE {"nl.accuracy_dev": 0.5, "nl.bagel_calls_dev": 312, "nl.correct_dev": 30, "nl.launch_correct_dev": 3, "nl.questions_dev": 60, "nl.tool_errors_dev": 41}
```

`nl.bagel_calls_dev` and `nl.tool_errors_dev` let a loop improve efficiency once accuracy is pinned.

### Replay (deterministic, what CI runs)

```sh
uv run python scripts/evaluate_nl.py --split dev --replay evals/nl/transcripts/<run>
```

`test/test_nl_eval.py` checks that every committed baseline was scored on the current dev file (`questions_sha256`) and that each transcript's `question_id` matches its file. It then checks that the baseline replays to its recorded score. Replay is a regression test of the scorer, not evidence of Bagel's quality.

### Live (not run in CI)

```sh
uv run python scripts/evaluate_nl.py --split dev --live \
  --bagel-dir <bagel checkout> --model claude-opus-5-5 --save evals/nl/transcripts/<run>
```

This runs `claude -p` once per question. Each run:

- starts in an empty temporary directory, with no settings and no built-in tools (`--tools ""`);
- has Bagel as its only MCP server (`--strict-mcp-config`), launched as `uv run --directory <bagel-dir> bagel-mcp --transport stdio`;
- gets fresh Bagel artifact, cache and capability directories, so no calibration or capability saved by an earlier question can answer a later one.

It needs an authenticated Claude Code CLI, and it costs money. Sync the extras the questions need in `<bagel-dir>` first: `uv sync --extra ros --extra px4 --extra ardupilot --extra betaflight --extra tactile`.

Transcripts keep each tool call's raw name, input, error flag and a result excerpt. Local paths are replaced by `<bagel>`, `<tmp>` and `~`. `_run.json` records the score, model, Bagel commit and version, and the question file's hash. To commit a baseline, save to `transcripts/<run>/` and copy its `_run.json` to `baselines/<run>.json`.

Another agent plugs in by implementing `Agent.run(question, prompt) -> Transcript`.

## Fixtures

`scripts/build_nl_eval_fixtures.py` builds these synthetic files byte-identically:

- **Two idle runs (`_b`):** XELA and PapillArray, never pressed.
- **The grasp campaign (`synthetic_xela_campaign_run{1..4}_ros2.mcap`):** four XELA runs of a two-finger gripper, with sensor_pos 1 on the left finger and sensor_pos 2 on the right. Their grasps and slips are in `CAMPAIGN_GRASPS`. Run 3 drops 100 frames (3.5-4.5 s) and logs a USB disconnect on `/robot/status`.

`synthetic_xela_campaign_reduced_ros2.mcap` is Bagel's taxel reduce of campaign run 4. It was made with `bagel-run` on Bagel 2.5.12 with:

```yaml
module: bagel_mcp.pipeline.tasks.reduce.tactile_taxels
args:
  sensors: [{topic: /xServTopic, sensor_model: xela_uskin, sensor_id: "nl_eval_xela_{sensor_pos}"}]
  pre_seconds: 0.5
  post_seconds: 0.5
  drop_other_topics: true
  recalibrate: true
```

Those settings are the expected answers of the provenance questions. Its messages are byte-identical to run 4's.

The tactile fixtures under `test/tactile/fixtures` come with Bagel's tactile modality (PR #350 on this base). Until then, `test_every_recording_is_committed` fails.

## Baselines

See `baselines/` and the PR description for the current numbers.
