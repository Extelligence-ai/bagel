"""The plain-English eval set and its scorer (evals/nl, scripts/evaluate_nl.py).

Deterministic: no model is called. The live agent is exercised only through its
command line and its stream-json parser.
"""

import json
from pathlib import Path

import pytest
import yaml

from scripts.evaluate_nl import (
    SPLIT_FILES,
    ClaudeCodeAgent,
    Question,
    ReplayAgent,
    Transcript,
    check_answer,
    evaluate,
    extract_answer,
    load_questions,
    load_recordings,
    main,
    make_prompt,
    parse_stream_json,
    score_question,
    summarize,
    validate_check,
)

LINKEDIN = {
    "Show every slip during a grasp.",
    "Which runs never made contact?",
    "Compare slip on the left and right finger.",
}
BASELINES = Path("evals/nl/baselines")


def _question(check: dict, **kw: object) -> Question:
    return Question(
        id=kw.get("id", "q"),
        split=kw.get("split", "dev"),
        question="How many?",
        recordings=["xela"],
        check=check,
        tags=kw.get("tags", {}),
    )


def _transcript(text: str, calls: list | None = None, error: str | None = None) -> Transcript:
    calls = [{"server": "bagel", "tool": "query_messages", "input": {}}] if calls is None else calls
    return Transcript("q", calls, text, error=error)


# ---- The question set ------------------------------------------------------------


def test_both_splits_load_and_validate() -> None:
    dev, holdout = load_questions("dev"), load_questions("holdout")
    assert len(dev) >= 20
    assert len(holdout) >= 10
    assert not {q.id for q in dev} & {q.id for q in holdout}


def test_holdout_lives_in_its_own_file_and_says_never_show_it() -> None:
    assert SPLIT_FILES["holdout"].parent != SPLIT_FILES["dev"].parent
    assert "NEVER show this file" in SPLIT_FILES["holdout"].read_text(encoding="utf-8")


def test_linkedin_questions_are_in_dev_verbatim() -> None:
    dev = load_questions("dev")
    assert {q.question for q in dev if q.tags.get("linkedin")} == LINKEDIN


def test_every_question_names_known_recordings_and_required_tags() -> None:
    recordings = load_recordings()
    for split in SPLIT_FILES:
        for q in load_questions(split):
            assert q.recordings and set(q.recordings) <= set(recordings), q.id
            assert {"modality", "difficulty", "multi_run", "finger_id", "provenance"} <= set(
                q.tags
            ), q.id
            synthetic = all(recordings[r]["synthetic"] for r in q.recordings)
            assert (q.tags["provenance"] == "synthetic") == synthetic, q.id
            assert q.basis, f"{q.id}: say where the expected answer comes from"


def test_every_recording_is_committed() -> None:
    # The test/tactile fixtures reach the fleet branch with the main reconcile (#350).
    for rid, rec in load_recordings().items():
        assert Path(rec["path"]).exists(), f"{rid}: {rec['path']}"


def test_recording_paths_do_not_give_answers_away() -> None:
    for rec in load_recordings().values():
        assert not any(word in rec["path"] for word in ("idle", "no_contact", "slip"))


def test_prompt_never_carries_the_expected_answer_or_basis() -> None:
    recordings = load_recordings()
    for split in SPLIT_FILES:
        for q in load_questions(split):
            prompt = make_prompt(q, recordings)
            assert q.question in prompt
            assert q.basis not in prompt
            expected = q.check["expected"]
            values = expected.values() if isinstance(expected, dict) else [expected]
            for value in values:
                if isinstance(value, list) and value and isinstance(value[0], list):
                    assert json.dumps(value) not in prompt
            for rec in q.recordings:
                assert recordings[rec]["note"] not in prompt


def test_prompt_includes_user_context_when_given() -> None:
    (q,) = [q for q in load_questions("dev") if q.id == "li-compare-fingers"]
    assert "sensor_pos 1 is on the left finger" in make_prompt(q, load_recordings())


# ---- Checkers ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "ok"),
    [(600, True), (600.0, True), (599, False), ("600", False), (True, False), (None, False)],
)
def test_count(answer: object, ok: bool) -> None:
    assert check_answer({"type": "count", "expected": 600}, answer)[0] is ok


@pytest.mark.parametrize(
    ("answer", "ok"),
    [(250, True), (251.9, True), (247.9, False), (float("nan"), False), ("250", False)],
)
def test_number_absolute_tolerance(answer: object, ok: bool) -> None:
    check = {"type": "number", "expected": 250, "abs_tol": 2}
    assert check_answer(check, answer)[0] is ok


def test_number_relative_tolerance() -> None:
    check = {"type": "number", "expected": 100, "rel_tol": 0.05}
    assert check_answer(check, 104.9)[0]
    assert not check_answer(check, 105.1)[0]


def test_set_is_exact_and_order_free() -> None:
    check = {"type": "set", "match": "exact", "expected": ["/a", "/b"]}
    assert check_answer(check, ["/b", "/a"])[0]
    assert not check_answer(check, ["/a"])[0]
    assert not check_answer(check, ["/a", "/b", "/c"])[0]
    assert not check_answer(check, "/a")[0]


def test_set_stem_match_accepts_paths_and_extensions() -> None:
    check = {"type": "set", "match": "stem", "expected": ["synthetic_xela_b_ros2"]}
    assert check_answer(check, ["evals/nl/fixtures/synthetic_xela_b_ros2.mcap"])[0]
    assert not check_answer(check, ["synthetic_xela_ros2"])[0]


def test_set_lower_and_numbers_as_strings() -> None:
    assert check_answer({"type": "set", "match": "lower", "expected": ["left"]}, ["Left"])[0]
    assert check_answer({"type": "set", "match": "exact", "expected": ["1"]}, [1])[0]


def test_windows_tolerance_count_and_order() -> None:
    check = {"type": "windows", "tolerance_s": 0.3, "expected": [[2.4, 3.0], [4.6, 5.0]]}
    assert check_answer(check, [[4.7, 4.8], [2.5, 3.2]])[0]
    assert check_answer(check, [{"start": 2.4, "end": 3.0}, {"start_s": 4.6, "end_s": 5.0}])[0]
    assert not check_answer(check, [[2.4, 3.0]])[0]  # one missed
    assert not check_answer(check, [[2.4, 3.0], [4.6, 5.0], [5.5, 5.6]])[0]  # one extra
    assert not check_answer(check, [[2.0, 3.0], [4.6, 5.0]])[0]  # start off by 0.4
    assert not check_answer(check, [[3.0, 2.4], [4.6, 5.0]])[0]  # reversed
    assert not check_answer(check, [[2.4], [4.6, 5.0]])[0]


def test_windows_empty_expected() -> None:
    check = {"type": "windows", "tolerance_s": 0.3, "expected": []}
    assert check_answer(check, [])[0]
    assert not check_answer(check, [[1, 2]])[0]


def test_boolean_is_strict() -> None:
    check = {"type": "boolean", "expected": True}
    assert check_answer(check, True)[0]
    assert not check_answer(check, False)[0]
    assert not check_answer(check, 1)[0]
    assert not check_answer(check, "true")[0]


def test_keyed_matches_every_key_and_allows_only_empty_extras() -> None:
    check = {
        "type": "keyed",
        "key_match": "stem",
        "of": {"type": "windows", "tolerance_s": 0.3},
        "expected": {"run_a": [[2.8, 3.4]], "run_b": [[1.0, 2.0]]},
    }
    assert check_answer(check, {"x/run_a.mcap": [[2.8, 3.4]], "run_b": [[1.1, 2.0]]})[0]
    assert check_answer(check, {"run_a": [[2.8, 3.4]], "run_b": [[1, 2]], "run_c": []})[0]
    assert not check_answer(check, {"run_a": [[2.8, 3.4]], "run_b": [[1, 2]], "c": [[0, 1]]})[0]
    assert not check_answer(check, {"run_a": [[2.8, 3.4]]})[0]
    assert not check_answer(check, {"run_a": [[2.8, 3.4]], "run_b": [[3, 4]]})[0]
    assert not check_answer(check, [[2.8, 3.4]])[0]


def test_keyed_rejects_keys_that_collide_after_normalising() -> None:
    check = {
        "type": "keyed",
        "key_match": "lower",
        "of": {"type": "count"},
        "expected": {"left": 1},
    }
    assert not check_answer(check, {"Left": 1, "left": 2})[0]


@pytest.mark.parametrize(
    "check",
    [
        {"type": "median", "expected": 1},
        {"type": "count"},
        {"type": "number", "expected": 1},
        {"type": "windows", "expected": []},
        {"type": "set", "match": "fuzzy", "expected": []},
        {"type": "keyed", "of": {"type": "count"}, "expected": {}},
        {"type": "keyed", "of": {"type": "keyed"}, "expected": {"a": {}}},
        {"type": "keyed", "of": {"type": "number"}, "expected": {"a": 1}},
    ],
)
def test_malformed_checks_are_rejected(check: dict) -> None:
    with pytest.raises(ValueError, match="check|key|match|tol"):
        validate_check(check)


# ---- Answer extraction -------------------------------------------------------------


def test_extract_answer_takes_the_last_answer_object() -> None:
    text = 'First guess {"answer": 1}\n\n```json\n{"answer": [[2.4, 3.0]]}\n```'
    assert extract_answer(text) == (True, [[2.4, 3.0]])
    assert extract_answer('{"answer": 2}\nthen\n{"answer": null}') == (True, None)


def test_extract_answer_ignores_non_answer_json_and_prose() -> None:
    assert extract_answer('{"count": 600}') == (False, None)
    assert extract_answer('The answer is 600. {"answer": 600, "unit": "msgs"}') == (False, None)
    assert extract_answer("no json here") == (False, None)
    assert extract_answer('{"answer": [1, 2') == (False, None)


# ---- Scoring -----------------------------------------------------------------------


def test_correct_answer_through_bagel_passes() -> None:
    q = _question({"type": "count", "expected": 600})
    result = score_question(q, _transcript('{"answer": 600}'))
    assert result["passed"] and result["reason"] == "" and result["expected"] == 600


def test_answer_without_calling_bagel_fails() -> None:
    q = _question({"type": "count", "expected": 600})
    result = score_question(q, _transcript('{"answer": 600}', calls=[]))
    assert not result["passed"] and "without calling Bagel" in result["reason"]


def test_answer_using_other_tools_fails() -> None:
    q = _question({"type": "count", "expected": 600})
    calls = [
        {"server": "bagel", "tool": "describe_data_source"},
        {"server": None, "tool": "Bash"},
    ]
    result = score_question(q, _transcript('{"answer": 600}', calls=calls))
    assert not result["passed"] and "outside Bagel" in result["reason"]


def test_agent_error_and_null_answer_fail() -> None:
    q = _question({"type": "count", "expected": 600})
    assert not score_question(q, _transcript("", error="timed out"))["passed"]
    result = score_question(q, _transcript('{"answer": null}'))
    assert not result["passed"] and result["reason"] == "no answer"


def test_holdout_results_do_not_print_expected_answers() -> None:
    q = _question({"type": "count", "expected": 600}, split="holdout")
    assert "expected" not in score_question(q, _transcript('{"answer": 600}'))


def test_summary_counts_every_question_in_the_denominator() -> None:
    results = [
        {"passed": True, "tags": {"linkedin": True}},
        {"passed": False, "tags": {"linkedin": True}},
        {"passed": False, "tags": {}},
        {"passed": True, "tags": {}},
    ]
    assert summarize(results, "dev") == {
        "nl.accuracy_dev": 0.5,
        "nl.correct_dev": 2,
        "nl.questions_dev": 4,
        "nl.linkedin_correct_dev": 1,
    }


def test_replay_missing_transcript_scores_as_failure(tmp_path: Path) -> None:
    q = _question({"type": "count", "expected": 600}, id="absent")
    (result,) = evaluate([q], ReplayAgent(tmp_path), {"xela": {"path": "x.mcap"}})
    assert not result["passed"] and "no transcript" in result["reason"]


def test_replay_round_trip(tmp_path: Path) -> None:
    q = _question({"type": "count", "expected": 600})
    (tmp_path / "q.json").write_text(json.dumps(_transcript('{"answer": 600}').to_json()))
    (result,) = evaluate([q], ReplayAgent(tmp_path), {"xela": {"path": "x.mcap"}})
    assert result["passed"]


def test_cli_prints_one_line_per_question_then_score(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--split", "dev", "--replay", str(tmp_path)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == len(load_questions("dev")) + 1
    assert all(not json.loads(line)["passed"] for line in lines[:-1])
    assert lines[-1].startswith("SCORE ")
    assert json.loads(lines[-1][len("SCORE ") :])["nl.accuracy_dev"] == 0.0


# ---- The live agent, without running it ----------------------------------------------


def test_live_command_allows_only_bagel_tools(tmp_path: Path) -> None:
    cmd = ClaudeCodeAgent(tmp_path, model="m").command("prompt", tmp_path / "mcp.json")
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in cmd
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__bagel"
    assert cmd[cmd.index("--model") + 1] == "m"


def test_parse_stream_json_records_calls_results_and_answer() -> None:
    events = [
        {"type": "system", "subtype": "init", "model": "m", "mcp_servers": []},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "Looking."},
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "mcp__bagel__query_messages",
                        "input": {"sql_statement": "SELECT 1"},
                    },
                    {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}},
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "text", "text": "x" * 5000}],
                    },
                ]
            },
        },
        {"type": "result", "result": '{"answer": 1}', "num_turns": 2, "is_error": False},
    ]
    lines = ["not json", *(json.dumps(e) for e in events)]
    calls, text, meta = parse_stream_json(lines)
    assert [(c["server"], c["tool"]) for c in calls] == [
        ("bagel", "query_messages"),
        (None, "Bash"),
    ]
    assert calls[0]["result_excerpt"].endswith("chars cut]") and not calls[0]["is_error"]
    assert "result_excerpt" not in calls[1]
    assert text == '{"answer": 1}' and meta["model"] == "m"


# ---- The committed baseline ---------------------------------------------------------


def _baselines() -> list[Path]:
    return sorted(BASELINES.glob("*.json"))


def test_a_baseline_is_committed() -> None:
    assert _baselines()


@pytest.mark.parametrize("baseline", _baselines(), ids=lambda p: p.stem)
def test_committed_baseline_replays_to_its_recorded_score(
    baseline: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    meta = json.loads(baseline.read_text(encoding="utf-8"))
    assert meta["bagel"]["commit"] and meta["bagel"]["version"]
    transcripts = BASELINES.parent / "transcripts" / baseline.stem
    main(["--split", meta["split"], "--replay", str(transcripts)])
    score_line = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(score_line[len("SCORE ") :]) == meta["score"]


def test_baseline_transcripts_hold_no_local_paths() -> None:
    for path in Path("evals/nl/transcripts").rglob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert "/Users/" not in text and "/private/" not in text, path


def test_yaml_files_parse_with_safe_load() -> None:
    for path in Path("evals/nl").rglob("*.yaml"):
        assert isinstance(yaml.safe_load(path.read_text(encoding="utf-8")), dict)
