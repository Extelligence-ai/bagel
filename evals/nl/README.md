# Plain-English eval set

Our own harness for scoring how well an agent answers plain-English robotics
questions through Bagel. Built in-repo, with no external eval framework. Its
`nl.accuracy_dev` is the number a later auto-tuning loop optimises.

## Layout

| Path | What |
| --- | --- |
| `questions.dev.yaml` | Dev split. A tuning loop may read it. |
| `holdout/questions.yaml` | Holdout split. **Never show it to a tuning loop.** |
| `recordings.yaml` | The recordings questions run over, each marked `synthetic` or not. |
| `fixtures/` | Two synthetic idle runs (no contact) built by `scripts/build_nl_eval_fixtures.py`. |
| `transcripts/<run>/` | Recorded agent transcripts, one JSON per question. |
| `baselines/<run>.json` | A run's score, with the Bagel commit and version it ran against. |

The scorer is `scripts/evaluate_nl.py`; its tests are `test/test_nl_eval.py`.

## Questions

Each question has the recordings it runs over (committed files only), a `check`
holding the expected answer and how it is compared, a `basis` saying where that
answer came from, and tags: `modality`, `difficulty`, `multi_run`, `finger_id`,
`provenance` (synthetic or recorded), and `linkedin` on the three launch questions.
Every expected answer was derived without Bagel: from the synthetic generators'
ground truth, or with an independent reader (mcap, rosbags, pyulog, pymavlink, awk).

Check types: `count` (exact integer), `number` (`abs_tol` / `rel_tol`), `set`
(order-free; `match: exact | lower | stem`, where `stem` accepts a path or file
name), `windows` (list of `[start, end]` in seconds from the first message, same
count, each end within `tolerance_s`), `boolean`, and `keyed` (an object of any of
the above, e.g. per run or per finger; extra keys pass only when empty).

The agent sees the question, the recording paths, the question's `context` (what
a user would have said, e.g. which sensor is the left finger) and the answer's
shape. It never sees `check`, `basis` or the recording notes. The idle fixtures
have neutral `_b` names because an agent sees the paths.

The three LinkedIn questions are in dev and are expected to fail today, so the
score can show progress:

- "Show every slip during a grasp."
- "Which runs never made contact?"
- "Compare slip on the left and right finger."

## The holdout rule

`holdout/questions.yaml` exists to catch a tuning loop that overfits the dev
questions. It only works while the loop cannot see it. So: the loop gets
`questions.dev.yaml`, dev transcripts and `nl.accuracy_dev`, nothing else. Run the
holdout by hand when judging a tuned candidate, and pass back only the aggregate
`nl.accuracy_holdout`. The scorer never prints holdout expected answers.

## Scoring

An answer counts only when the agent reached it through Bagel: every tool call in
the transcript must be a Bagel MCP tool, there must be at least one, and the reply
must end with `{"answer": ...}`. Agent errors, timeouts, missing transcripts and
`{"answer": null}` all count as wrong, in the denominator.

The scorer prints one JSON line per question (answer, pass/fail, reason, tags; dev
also prints the expected answer), then one line:

```
SCORE {"nl.accuracy_dev": 0.0, "nl.correct_dev": 0, "nl.linkedin_correct_dev": 0, "nl.questions_dev": 22}
```

### Replay (deterministic, what CI runs)

```sh
uv run python scripts/evaluate_nl.py --split dev --replay evals/nl/transcripts/<run>
```

`test/test_nl_eval.py` replays every committed baseline and checks it reproduces its
recorded score.

### Live (not run in CI)

```sh
uv run python scripts/evaluate_nl.py --split dev --live \
  --bagel-dir . --model claude-opus-5-5 --save evals/nl/transcripts/<run>
```

This runs `claude -p` once per question, in an empty temporary directory, with no
settings, no built-in tools (`--tools ""`), and Bagel as its only MCP server
(`--strict-mcp-config`, launched as `uv run --directory <bagel-dir> bagel-mcp
--transport stdio`). It needs an authenticated Claude Code CLI and costs money.
Sync the extras the questions need in `<bagel-dir>` first (`uv sync --extra ros
--extra px4 --extra ardupilot --extra tactile`). Transcripts keep each tool call's
input and a result excerpt, with local paths replaced by `<bagel>` and `~`;
`_run.json` records the score, the Bagel commit and version, and the question
file's hash. To commit a baseline, save to `transcripts/<run>/` and copy its
`_run.json` to `baselines/<run>.json`.

Another agent plugs in by implementing `Agent.run(question, prompt) -> Transcript`.

## Fixtures

The tactile fixtures under `test/tactile/fixtures` come from main's tactile
modality. On the fleet integration branch they arrive with the main reconcile
(PR #350); until then `test_every_recording_is_committed` fails there.
Regenerate the idle runs with `uv run python scripts/build_nl_eval_fixtures.py`
(byte-identical output).

## Baselines

| Run | Agent | Bagel | Dev score |
| --- | --- | --- | --- |
| `2026-12-08-opus-5-5` | Claude Code, `claude-opus-5-5`, Bagel tools only | 2.5.13 @ `51e8910` (main reconcile head, PR #350) | 22 / 22 (1.0), LinkedIn 3 / 3 |

The LinkedIn questions were expected to fail; with the tactile modality from main
they pass. Answers came from `preview_pipeline` with the tactile detector (slip,
contact, finger mapping) and from `query_messages` SQL. The dev split is saturated
for this agent, so it cannot yet show a tuning loop any headroom: the next step is
harder questions (real-sensor recordings, multi-grasp runs, ambiguous phrasing,
weaker agents), added as a new `version`.
