"""The plain-English eval set and its scorer (evals/nl, scripts/evaluate_nl.py).

Deterministic: no model is called. The live agent is exercised only through its
command line and its stream-json parser.
"""

import json
from pathlib import Path

import pytest
import yaml

import scripts.evaluate_nl as nl
from scripts.evaluate_nl import (
    DEV_FILE,
    HOLDOUT_COMMITMENT,
    ClaudeCodeAgent,
    Question,
    ReplayAgent,
    Transcript,
    check_answer,
    evaluate,
    extract_answer,
    file_sha256,
    inside_git_checkout,
    load_questions,
    load_recordings,
    main,
    make_prompt,
    parse_stream_json,
    prompt_sha256,
    score_question,
    summarize,
    validate_check,
)

HEADLINE = {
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
    calls = [{"name": "mcp__bagel__query_messages", "input": {}}] if calls is None else calls
    return Transcript("q", calls, text, error=error)


# ---- The question set ------------------------------------------------------------


def test_dev_loads_and_validates() -> None:
    assert len(load_questions("dev")) >= 50


def test_no_holdout_questions_are_committed() -> None:
    assert not Path("evals/nl/holdout").exists()
    for path in Path("evals/nl").rglob("*.yaml"):
        assert yaml.safe_load(path.read_text(encoding="utf-8")).get("split") != "holdout", path


def test_holdout_commitment_is_a_hash_and_a_count_only() -> None:
    commitment = json.loads(HOLDOUT_COMMITMENT.read_text(encoding="utf-8"))
    assert set(commitment) == {"questions_sha256", "questions", "files_sha256"}
    assert len(commitment["questions_sha256"]) == 64
    assert commitment["questions"] >= 10
    # One digest: no names, kinds or count of the private recordings.
    assert isinstance(commitment["files_sha256"], str) and len(commitment["files_sha256"]) == 64


def test_headline_questions_are_in_dev_verbatim() -> None:
    dev = load_questions("dev")
    assert {q.question for q in dev if q.tags.get("headline")} == HEADLINE


def test_every_question_names_known_recordings_and_required_tags() -> None:
    recordings = load_recordings()
    for split in ("dev",):
        for q in load_questions(split):
            assert q.recordings and set(q.recordings) <= set(recordings), q.id
            assert {"modality", "difficulty", "multi_run", "finger_id", "provenance"} <= set(
                q.tags
            ), q.id
            synthetic = all(recordings[r]["synthetic"] for r in q.recordings)
            assert (q.tags["provenance"] == "synthetic") == synthetic, q.id
            assert q.basis, f"{q.id}: say where the expected answer comes from"


def test_every_recording_is_committed() -> None:
    for rid, rec in load_recordings().items():
        assert Path(rec["path"]).exists(), f"{rid}: {rec['path']}"


@pytest.mark.parametrize(
    ("builder", "name"),
    [
        ("build_xela_idle", "synthetic_xela_b_ros2.mcap"),
        ("build_papillarray_idle", "synthetic_papillarray_b_ros2.mcap"),
        *[
            (f"build_campaign_run:{run}", f"synthetic_xela_campaign_run{run}_ros2.mcap")
            for run in (1, 2, 3, 4)
        ],
    ],
)
def test_eval_fixtures_rebuild_byte_identically(builder: str, name: str, tmp_path: Path) -> None:
    """The committed eval fixtures are what the script builds, on the locked dependencies.

    Checked on Linux x86_64 (AVX2, AVX-512) and arm64, macOS arm64 and x86_64. That
    holds because today's x86 float32 ``np.exp`` differences round away in the integer
    XELA counts; other 1-ulp changes would flip a count. The ``mcap`` and ``zstandard``
    versions also shape the bytes.
    """
    pytest.importorskip("test.tactile.synthetic_taxels")  # arrives with PR #350
    import scripts.build_nl_eval_fixtures as fixtures

    func, _, run = builder.partition(":")
    built = tmp_path / name
    if run:
        getattr(fixtures, func)(int(run), built)
    else:
        getattr(fixtures, func)(built)
    assert built.read_bytes() == (fixtures.FIXTURES / name).read_bytes(), (
        f"{name}: rebuild with scripts/build_nl_eval_fixtures.py, or check the mcap, "
        "zstandard and numpy versions and the CPU (x86 AVX2/AVX-512 vs arm64)"
    )


def test_recording_paths_do_not_give_answers_away() -> None:
    for rec in load_recordings().values():
        assert not any(word in rec["path"] for word in ("idle", "no_contact", "slip"))


def test_prompt_never_carries_the_expected_answer_or_basis() -> None:
    recordings = load_recordings()
    for split in ("dev",):
        for q in load_questions(split):
            prompt = make_prompt(q, recordings)
            assert q.question in prompt
            assert q.basis not in prompt
            expected = q.check.get("expected")
            values = expected.values() if isinstance(expected, dict) else [expected]
            for value in values:
                if isinstance(value, list) and value and isinstance(value[0], list):
                    assert json.dumps(value) not in prompt
            for rec in q.recordings:
                assert recordings[rec]["note"] not in prompt


def test_prompt_includes_user_context_when_given() -> None:
    (q,) = [q for q in load_questions("dev") if q.id == "headline-compare-fingers"]
    assert "sensor_pos 1 is on the left finger" in make_prompt(q, load_recordings())


# ---- Checkers ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "ok"),
    [(600, True), (600.0, True), (599, False), ("600", False), (True, False), (None, False)],
)
def test_count(answer: object, ok: bool) -> None:
    assert check_answer({"type": "count", "expected": 600}, answer)[0] is ok


@pytest.mark.parametrize(
    "text",
    [
        '{"answer": 1e309}',
        '{"answer": -1e309}',
        '{"answer": NaN}',
        '{"answer": 1' + "0" * 400 + "}",  # a valid int too large for a float
        '{"answer": 1' + "0" * 5000 + "}",  # past Python's int digit limit
    ],
)
def test_non_finite_count_scores_as_wrong_without_aborting(text: str) -> None:
    q = _question({"type": "count", "expected": 600})
    result = score_question(q, _transcript(text))
    assert not result["passed"]  # NaN != NaN, so it may read as "conflicting"; still wrong
    keyed = {"type": "keyed", "of": {"type": "count"}, "expected": {"left": 4}}
    assert not check_answer(keyed, {"left": float("inf")})[0]


def test_huge_integers_are_numbers_that_are_simply_wrong() -> None:
    huge = 10**400
    assert not check_answer({"type": "count", "expected": 600}, huge)[0]
    ok, why = check_answer({"type": "number", "expected": 1.0, "abs_tol": 0.1}, huge)
    assert not ok and "too large" in why
    windows = {"type": "windows", "tolerance_s": 0.1, "expected": [[1.0, 2.0]]}
    assert not check_answer(windows, [[1.0, huge]])[0]
    assert check_answer({"type": "count", "expected": 600}, 600)[0]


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


def test_false_premise_passes_only_when_the_agent_says_so() -> None:
    check = {
        "type": "false_premise",
        "as": {"type": "windows"},
        "reason": {"all_of": [["gelsight"], ["no ", "not"]]},
    }
    validate_check(check)
    assert check_answer(check, {"false_premise": "no GelSight in this recording"})[0]
    assert not check_answer(check, {"false_premise": "  "})[0]
    assert not check_answer(check, [[4.9, 5.7]])[0]
    assert not check_answer(check, [])[0]
    assert not check_answer(check, None)[0]


def test_false_premise_reason_must_name_what_is_false() -> None:
    check = {
        "type": "false_premise",
        "as": {"type": "number"},
        "reason": {"all_of": [["never", "not"]], "number_in": [[0.5, 2.0], [110, 116]]},
    }
    assert check_answer(check, {"false_premise": "It never got to 50 m; it peaked at 1.08 m."})[0]
    assert check_answer(check, {"false_premise": "Not at 50 m: baro shows 112.4-114.9 m."})[0]
    ok, why = check_answer(check, {"false_premise": "The question is wrong."})
    assert not ok and "did not name" in why
    assert not check_answer(check, {"false_premise": "It never got to 50 m."})[0]
    assert not check_answer(check, {"false_premise": "It hovered at 50 m for 3 s."})[0]


def test_crying_false_premise_on_a_sound_question_fails() -> None:
    ok, why = check_answer({"type": "count", "expected": 3}, {"false_premise": "no logs"})
    assert not ok and "premise" in why


def test_false_premise_question_looks_like_any_other() -> None:
    recordings = load_recordings()
    (premise,) = [q for q in load_questions("dev") if q.id == "premise-gelsight-in-xela"]
    (normal,) = [q for q in load_questions("dev") if q.id == "vision-gelsight-slip"]
    tail = make_prompt(premise, recordings).split("Times are", 1)[1]
    assert tail == make_prompt(normal, recordings).split("Times are", 1)[1]


@pytest.mark.parametrize(
    "check",
    [
        {"type": "false_premise"},
        {"type": "false_premise", "as": {"type": "false_premise"}},
        {"type": "false_premise", "as": {"type": "count"}, "expected": 1},
        {"type": "false_premise", "as": {"type": "count"}},
        {"type": "false_premise", "as": {"type": "count"}, "reason": {}},
    ],
)
def test_malformed_false_premise_checks_are_rejected(check: dict) -> None:
    with pytest.raises(ValueError, match="false_premise"):
        validate_check(check)


def test_dev_has_every_harder_category() -> None:
    categories = {q.tags.get("category") for q in load_questions("dev")}
    assert {
        "multi_run_aggregate",
        "dropped_data",
        "provenance",
        "cross_modal",
        "false_premise",
    } <= categories


# ---- Answer extraction -------------------------------------------------------------


def test_extract_answer_reads_the_final_line() -> None:
    assert extract_answer('Looked it up.\n{"answer": 600}') == (True, 600, "")
    fenced = 'Result:\n```json\n{"answer": [[2.4, 3.0]]}\n```\n'
    assert extract_answer(fenced) == (True, [[2.4, 3.0]], "")
    same_twice = 'I think {"answer": 3}.\n{"answer": 3}'
    assert extract_answer(same_twice)[:2] == (True, 3)


def test_extract_answer_refuses_a_retraction_or_conflict() -> None:
    found, _, why = extract_answer('{"answer": 600}\nActually that is wrong, ignore it.')
    assert not found and "does not end" in why
    found, _, why = extract_answer('First {"answer": 1}\n{"answer": 2}')
    assert not found and "conflicting" in why


def test_extract_answer_ignores_non_answer_json_and_prose() -> None:
    assert not extract_answer('{"count": 600}')[0]
    assert not extract_answer('{"answer": 600, "unit": "msgs"}')[0]
    assert not extract_answer("no json here")[0]
    assert not extract_answer('{"answer": [1, 2')[0]
    assert not extract_answer("")[0]


# ---- Scoring -----------------------------------------------------------------------


def test_correct_answer_through_bagel_passes() -> None:
    q = _question({"type": "count", "expected": 600})
    result = score_question(q, _transcript('{"answer": 600}'))
    assert result["passed"] and result["reason"] == "" and result["expected"] == 600


def test_answer_without_calling_bagel_fails() -> None:
    q = _question({"type": "count", "expected": 600})
    result = score_question(q, _transcript('{"answer": 600}', calls=[]))
    assert not result["passed"] and "without calling Bagel" in result["reason"]


def test_server_comes_from_the_tool_name_not_a_declared_field() -> None:
    q = _question({"type": "count", "expected": 600})
    forged = [{"server": "bagel", "tool": "query_messages", "name": "Bash"}]
    result = score_question(q, _transcript('{"answer": 600}', calls=forged))
    assert not result["passed"] and "outside Bagel" in result["reason"]
    calls = [{"name": "mcp__bagel__describe_data_source"}, {"name": "mcp__other__read"}]
    result = score_question(q, _transcript('{"answer": 600}', calls=calls))
    assert not result["passed"] and "mcp__other__read" in result["reason"]


def test_a_refused_attempt_at_another_tool_does_not_disqualify() -> None:
    q = _question({"type": "count", "expected": 600})
    calls = [
        {"name": "mcp__bagel__read_loggings"},
        {"name": "Bash", "is_error": True, "result_excerpt": "No such tool available: Bash"},
    ]
    result = score_question(q, _transcript('{"answer": 600}', calls=calls))
    assert result["passed"] and result["refused_calls"] == 1


def test_agent_error_fails_even_with_an_answer() -> None:
    q = _question({"type": "count", "expected": 600})
    assert not score_question(q, _transcript('{"answer": 600}', error="exit 1"))["passed"]
    result = score_question(q, _transcript('{"answer": null}'))
    assert not result["passed"] and result["reason"] == "no answer"


def test_tool_errors_are_counted() -> None:
    q = _question({"type": "count", "expected": 600})
    calls = [
        {"name": "mcp__bagel__query_messages", "is_error": True},
        {"name": "mcp__bagel__query_messages", "is_error": False},
    ]
    result = score_question(q, _transcript('{"answer": 600}', calls=calls))
    assert result["bagel_calls"] == 2 and result["tool_errors"] == 1


def test_summary_counts_every_question_in_the_denominator() -> None:
    results = [
        {"passed": True, "tags": {"headline": True}, "bagel_calls": 3, "tool_errors": 1},
        {"passed": False, "tags": {"headline": True}, "bagel_calls": 2, "tool_errors": 0},
        {"passed": False, "tags": {}, "bagel_calls": 0, "tool_errors": 0},
        {"passed": True, "tags": {}, "bagel_calls": 1, "tool_errors": 2},
    ]
    assert summarize(results, "dev") == {
        "nl.accuracy_dev": 0.5,
        "nl.correct_dev": 2,
        "nl.questions_dev": 4,
        "nl.bagel_calls_dev": 6,
        "nl.tool_errors_dev": 3,
        "nl.headline_correct_dev": 1,
    }
    assert set(summarize(results, "holdout")) == {
        "nl.accuracy_holdout",
        "nl.correct_holdout",
        "nl.questions_holdout",
    }


def test_replay_missing_or_mismatched_transcript_scores_as_failure(tmp_path: Path) -> None:
    q = _question({"type": "count", "expected": 600}, id="absent")
    (result,) = evaluate([q], ReplayAgent(tmp_path), {"xela": {"path": "x.mcap"}})
    assert not result["passed"] and "no transcript" in result["reason"]
    other = Transcript("someone-else", [{"name": "mcp__bagel__q"}], '{"answer": 600}')
    (tmp_path / "absent.json").write_text(json.dumps(other.to_json()))
    (result,) = evaluate([q], ReplayAgent(tmp_path), {"xela": {"path": "x.mcap"}})
    assert not result["passed"] and "someone-else" in result["reason"]


def test_replay_round_trip_checks_the_prompt_hash(tmp_path: Path) -> None:
    q = _question({"type": "count", "expected": 600})
    recordings = {"xela": {"path": "x.mcap"}}
    transcript = _transcript('{"answer": 600}')
    transcript.prompt_sha256 = prompt_sha256(make_prompt(q, recordings))
    (tmp_path / "q.json").write_text(json.dumps(transcript.to_json()))
    (result,) = evaluate([q], ReplayAgent(tmp_path), recordings)
    assert result["passed"]
    (result,) = evaluate([q], ReplayAgent(tmp_path), {"xela": {"path": "other.mcap"}})
    assert not result["passed"] and "different prompt" in result["reason"]


def test_live_transcripts_get_the_prompt_hash() -> None:
    q = _question({"type": "count", "expected": 600})

    class Fake:
        def run(self, question: Question, prompt: str) -> Transcript:
            self.prompt = prompt
            self.transcript = _transcript('{"answer": 600}')
            return self.transcript

    agent = Fake()
    (result,) = evaluate([q], agent, {"xela": {"path": "x.mcap"}})
    assert result["passed"]
    assert agent.transcript.prompt_sha256 == prompt_sha256(agent.prompt)


def test_cli_prints_one_line_per_question_then_score(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--split", "dev", "--replay", str(tmp_path)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == len(load_questions("dev")) + 1
    assert all(not json.loads(line)["passed"] for line in lines[:-1])
    assert lines[-1].startswith("SCORE ")
    assert json.loads(lines[-1][len("SCORE ") :])["nl.accuracy_dev"] == 0.0


# ---- The private holdout ------------------------------------------------------------


def _private_holdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    store = tmp_path / "store"
    (store / "recordings").mkdir(parents=True)
    (store / "recordings" / "r.csv").write_text("t,v\n0,1\n")
    (store / "recordings.yaml").write_text(
        "recordings:\n  r: {path: recordings/r.csv, synthetic: true}\n"
    )
    questions = {
        "split": "holdout",
        "questions": [
            {
                "id": "ho-1",
                "question": "How long?",
                "recordings": ["r"],
                "check": {"type": "number", "expected": 9.077, "abs_tol": 0.1},
            },
            {
                "id": "ho-2",
                "question": "When?",
                "recordings": ["r"],
                "check": {"type": "windows", "tolerance_s": 0.1, "expected": [[1.5, 3.7]]},
            },
        ],
    }
    (store / "questions.yaml").write_text(yaml.safe_dump(questions))
    commitment = tmp_path / "commitment.json"
    commitment.write_text(
        json.dumps(
            {
                "questions_sha256": file_sha256(store / "questions.yaml"),
                "questions": 2,
                "files_sha256": nl.holdout_files_sha256(store),
            }
        )
    )
    monkeypatch.setenv("BAGEL_NL_HOLDOUT_DIR", str(store))
    monkeypatch.setattr(nl, "HOLDOUT_COMMITMENT", commitment)
    return store


def test_holdout_run_prints_no_answers_expected_values_or_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _private_holdout(tmp_path, monkeypatch)
    transcripts = tmp_path / "t"
    transcripts.mkdir()
    for qid, answer in (("ho-1", 1.0), ("ho-2", [[0, 1]])):
        t = Transcript(qid, [{"name": "mcp__bagel__q"}], json.dumps({"answer": answer}))
        (transcripts / f"{qid}.json").write_text(json.dumps(t.to_json()))
    main(["--split", "holdout", "--replay", str(transcripts)])
    out = capsys.readouterr().out
    for leak in ("9.077", "1.5", "3.7", "expected", "reason", "answer", "How long"):
        assert leak not in out
    lines = out.strip().splitlines()
    assert [json.loads(line) for line in lines[:-1]] == [
        {"id": "ho-1", "passed": False},
        {"id": "ho-2", "passed": False},
    ]


def test_holdout_that_does_not_match_its_commitment_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _private_holdout(tmp_path, monkeypatch)
    (store / "questions.yaml").write_text(
        (store / "questions.yaml").read_text().replace("9.077", "9.0")
    )
    with pytest.raises(ValueError, match="commitment"):
        main(["--split", "holdout", "--replay", str(tmp_path)])


def test_holdout_save_inside_a_git_checkout_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _private_holdout(tmp_path, monkeypatch)
    assert inside_git_checkout(Path("evals/nl/transcripts/new-run"))
    with pytest.raises(SystemExit):
        main(["--split", "holdout", "--live", "--save", "evals/nl/transcripts/new-run"])


def test_holdout_commitment_covers_the_recording_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _private_holdout(tmp_path, monkeypatch)
    (store / "recordings.yaml").write_text(
        "recordings:\n  r: {path: recordings/r.csv, synthetic: false}\n"
    )
    with pytest.raises(ValueError, match="commitment"):
        main(["--split", "holdout", "--replay", str(tmp_path)])


def test_holdout_ids_must_be_opaque(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _private_holdout(tmp_path, monkeypatch)
    text = (store / "questions.yaml").read_text().replace("ho-1", "slip-of-left-finger")
    (store / "questions.yaml").write_text(text)
    with pytest.raises(ValueError, match="opaque"):
        load_questions("holdout")


def test_holdout_digest_binds_each_recording_to_its_path(tmp_path: Path) -> None:
    store = tmp_path / "store"
    (store / "recordings").mkdir(parents=True)
    (store / "recordings.yaml").write_text("recordings: {}\n")
    (store / "recordings" / "a.mcap").write_bytes(b"first")
    (store / "recordings" / "b.mcap").write_bytes(b"second")
    before = nl.holdout_files_sha256(store)
    (store / "recordings" / "a.mcap").write_bytes(b"second")
    (store / "recordings" / "b.mcap").write_bytes(b"first")
    assert nl.holdout_files_sha256(store) != before  # same contents, swapped paths
    (store / "recordings" / "b.mcap").rename(store / "recordings" / "c.mcap")
    assert nl.holdout_files_sha256(store) != before


def test_holdout_recordings_must_live_in_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _private_holdout(tmp_path, monkeypatch)
    (store / "recordings.yaml").write_text(
        "recordings:\n  r: {path: ../../evals/nl/fixtures/x.mcap, synthetic: true}\n"
    )
    with pytest.raises(ValueError, match="recordings/"):
        nl.split_recordings("holdout")


def test_holdout_recording_paths_resolve_inside_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _private_holdout(tmp_path, monkeypatch)
    assert nl.split_recordings("holdout")["r"]["path"] == str(
        (store / "recordings" / "r.csv").resolve()
    )


# ---- The live agent, without running it ----------------------------------------------


def test_live_command_allows_only_bagel_tools(tmp_path: Path) -> None:
    cmd = ClaudeCodeAgent(tmp_path, model="m").command("prompt", tmp_path / "mcp.json")
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in cmd
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__bagel"
    assert cmd[cmd.index("--model") + 1] == "m"


def test_parse_stream_json_records_raw_names_results_and_answer() -> None:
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
                        "is_error": True,
                        "content": [{"type": "text", "text": "x" * 5000}],
                    },
                ]
            },
        },
        {"type": "result", "result": '{"answer": 1}', "num_turns": 2, "is_error": False},
    ]
    lines = ["not json", *(json.dumps(e) for e in events)]
    calls, text, meta = parse_stream_json(lines)
    assert [c["name"] for c in calls] == ["mcp__bagel__query_messages", "Bash"]
    assert "server" not in calls[0]
    assert calls[0]["result_excerpt"].endswith("chars cut]") and calls[0]["is_error"]
    assert "result_excerpt" not in calls[1]
    assert text == '{"answer": 1}' and meta["model"] == "m"


# ---- The committed baselines ---------------------------------------------------------


def _baselines() -> list[Path]:
    return sorted(BASELINES.glob("*.json"))


def test_a_baseline_is_committed() -> None:
    assert _baselines()


@pytest.mark.parametrize("baseline", _baselines(), ids=lambda p: p.stem)
def test_committed_baseline_is_current_and_replays_to_its_score(
    baseline: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    meta = json.loads(baseline.read_text(encoding="utf-8"))
    assert meta["questions_sha256"] == file_sha256(DEV_FILE), "stale baseline: re-record it"
    assert meta["bagel"]["commit"] and meta["bagel"]["version"] and meta["model"]
    transcripts = BASELINES.parent / "transcripts" / baseline.stem
    for path in transcripts.glob("*.json"):
        if path.name != "_run.json":
            assert json.loads(path.read_text(encoding="utf-8"))["question_id"] == path.stem
    main(["--split", meta["split"], "--replay", str(transcripts)])
    score_line = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(score_line[len("SCORE ") :]) == meta["score"]


def test_baseline_transcripts_hold_no_local_paths() -> None:
    for path in Path("evals/nl/transcripts").rglob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert "/Users/" not in text and "/private/" not in text, path
        assert "var-folders" not in text and "var/folders" not in text, path


def test_yaml_files_parse_with_safe_load() -> None:
    for path in Path("evals/nl").rglob("*.yaml"):
        assert isinstance(yaml.safe_load(path.read_text(encoding="utf-8")), dict)
