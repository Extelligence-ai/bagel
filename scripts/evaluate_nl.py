"""Score Bagel's plain-English querying against the evals/nl question set.

An agent answers each question by calling Bagel's MCP tools, the way a user's agent
would, and ends its reply with ``{"answer": ...}``. This script checks that answer
against the expected one and prints one JSON line per question, then a single line

    SCORE {"nl.accuracy_dev": 0.25, ...}

that a tuning loop can optimise. Agents sit behind the ``Agent`` interface:

- ``ReplayAgent`` (``--replay DIR``) reads recorded transcripts. It is deterministic
  and is what CI uses.
- ``ClaudeCodeAgent`` (``--live``) runs ``claude -p`` with Bagel as its only MCP
  server and no built-in tools, and records a transcript per question. It needs an
  authenticated Claude Code CLI, costs money, and never runs in CI.

An answer counts only if the transcript shows the agent reached it through Bagel:
every tool call must be a Bagel MCP tool, and there must be at least one. Expected
answers never enter the prompt.

The holdout split is not in this repository. It lives in the evaluator's private
store (``$BAGEL_NL_HOLDOUT_DIR``, default ``~/.bagel-eval/holdout``); the repo holds
only its sha256 and question count (``evals/nl/holdout.commitment.json``). Holdout
runs print pass or fail per question and the aggregate, never answers, expected
values or reasons, and refuse to save transcripts inside a git checkout. See
evals/nl/README.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

import yaml

ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = ROOT / "evals" / "nl"
SPLITS = ("dev", "holdout")
DEV_FILE = EVAL_DIR / "questions.dev.yaml"
RECORDINGS_FILE = EVAL_DIR / "recordings.yaml"
HOLDOUT_COMMITMENT = EVAL_DIR / "holdout.commitment.json"
HOLDOUT_ENV = "BAGEL_NL_HOLDOUT_DIR"
CHECK_TYPES = {"count", "number", "set", "windows", "boolean", "keyed", "false_premise"}
FALSE_PREMISE = "false_premise"
MATCHES = {"exact", "lower", "stem"}
BAGEL_SERVER = "bagel"
TIME_REFERENCE = "seconds from the first message in the recording"


# ---- Question set --------------------------------------------------------------


def holdout_dir() -> Path:
    """Return the evaluator's private holdout store (never inside this repository)."""
    return Path(os.environ.get(HOLDOUT_ENV) or Path.home() / ".bagel-eval" / "holdout")


def split_file(split: str) -> Path:
    """Return the question file of ``split``."""
    if split == "dev":
        return DEV_FILE
    if split == "holdout":
        return holdout_dir() / "questions.yaml"
    raise ValueError(f"unknown split {split!r}")


def split_recordings(split: str) -> dict[str, dict]:
    """Return the recordings a split runs over; the holdout's sit beside its questions."""
    if split != "holdout":
        return load_recordings()
    store = holdout_dir()
    recordings = load_recordings(store / "recordings.yaml")
    inside = (store / "recordings").resolve()
    for rid, rec in recordings.items():
        path = (store / rec["path"]).resolve()
        if inside not in path.parents:
            raise ValueError(f"holdout recording {rid} must live under the store's recordings/")
        rec["path"] = str(path)
    return recordings


def file_sha256(path: Path) -> str:
    """Hash a question file, for baselines and the holdout commitment."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prompt_sha256(prompt: str) -> str:
    """Hash the exact prompt text, so a transcript names the wording it answered."""
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def holdout_files_sha256(store: Path) -> str:
    """Return one digest over the store's recording index and recordings.

    It is the sha256 of the sorted ``<relative path> NUL <content sha256>`` entries,
    so a recording whose contents move to another path (a swap or a rename) changes
    it. Being one digest, the commitment reveals neither names nor how many files.
    """
    files = [store / "recordings.yaml"]
    recordings = store / "recordings"
    if recordings.is_dir():
        files += [f for f in recordings.rglob("*") if f.is_file()]
    entries = sorted(
        f"{f.relative_to(store).as_posix()}\0{file_sha256(f)}" for f in files if f.is_file()
    )
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()


def verify_holdout_commitment(path: Path) -> None:
    """Refuse a holdout that does not match the committed hashes and count."""
    commitment = json.loads(HOLDOUT_COMMITMENT.read_text(encoding="utf-8"))
    count = len(yaml.safe_load(path.read_text(encoding="utf-8"))["questions"])
    if (
        file_sha256(path) != commitment["questions_sha256"]
        or count != commitment["questions"]
        or holdout_files_sha256(path.parent) != commitment["files_sha256"]
    ):
        raise ValueError(
            f"{path} does not match {HOLDOUT_COMMITMENT.name}; a changed holdout needs a "
            "new commitment, committed before it is scored"
        )


def inside_git_checkout(path: Path) -> bool:
    """Tell whether ``path`` (or its nearest existing parent) is in a git work tree."""
    probe = path.resolve()
    while not probe.exists():
        probe = probe.parent
    proc = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["git", "-C", str(probe), "rev-parse", "--is-inside-work-tree"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() == "true"


@dataclass(frozen=True)
class Question:
    """One eval question; ``check`` and ``basis`` are never shown to the agent."""

    id: str
    split: str
    question: str
    recordings: list[str]
    check: dict
    tags: dict
    context: str | None = None
    basis: str | None = None


def load_recordings(path: Path = RECORDINGS_FILE) -> dict[str, dict]:
    """Map each recording id to its entry (path, synthetic, ...)."""
    return yaml.safe_load(path.read_text(encoding="utf-8"))["recordings"]


def load_questions(split: str, path: Path | None = None) -> list[Question]:
    """Load and validate one split."""
    path = path or split_file(split)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data.get("split") != split:
        raise ValueError(f"{path} declares split {data.get('split')!r}, expected {split!r}")
    questions = [
        Question(
            id=q["id"],
            split=split,
            question=q["question"],
            recordings=list(q["recordings"]),
            check=q["check"],
            tags=q.get("tags", {}),
            context=q.get("context"),
            basis=q.get("basis"),
        )
        for q in data["questions"]
    ]
    for q in questions:
        validate_check(q.check, where=q.id)
    ids = [q.id for q in questions]
    if split == "holdout" and not all(re.fullmatch(r"ho-\d+", i) for i in ids):
        raise ValueError(f"{path}: holdout ids must be opaque (ho-<n>); they are printed")
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path}: duplicate question ids")
    return questions


def validate_check(check: dict, where: str = "check") -> None:
    """Reject a malformed check before any agent runs."""
    kind = check.get("type")
    if kind not in CHECK_TYPES:
        raise ValueError(f"{where}: unknown check type {kind!r}")
    if kind == FALSE_PREMISE:
        _validate_false_premise(check, where)
        return
    if kind != "keyed" and "expected" not in check:
        raise ValueError(f"{where}: check has no expected answer")
    if kind == "set" and check.get("match", "exact") not in MATCHES:
        raise ValueError(f"{where}: unknown set match {check.get('match')!r}")
    if kind == "number" and "abs_tol" not in check and "rel_tol" not in check:
        raise ValueError(f"{where}: a number check needs abs_tol or rel_tol")
    if kind == "windows" and "tolerance_s" not in check:
        raise ValueError(f"{where}: a windows check needs tolerance_s")
    if kind == "keyed":
        _validate_keyed(check, where)


def _validate_false_premise(check: dict, where: str) -> None:
    shape = check.get("as")
    if not isinstance(shape, dict) or shape.get("type") not in CHECK_TYPES - {FALSE_PREMISE}:
        raise ValueError(f"{where}: a false_premise check needs `as`, the answer shape shown")
    if "expected" in check:
        raise ValueError(f"{where}: a false_premise check has no expected answer")
    reason = check.get("reason")
    if not isinstance(reason, dict) or not (reason.get("all_of") or reason.get("number_in")):
        raise ValueError(
            f"{where}: a false_premise check needs `reason` (all_of terms or number_in "
            "ranges) naming what is false"
        )


def _validate_keyed(check: dict, where: str) -> None:
    if check.get("key_match", "exact") not in MATCHES:
        raise ValueError(f"{where}: unknown key_match {check.get('key_match')!r}")
    if not isinstance(check.get("expected"), dict) or not check["expected"]:
        raise ValueError(f"{where}: a keyed check needs a non-empty expected mapping")
    sub = check.get("of")
    if not isinstance(sub, dict) or sub.get("type") == "keyed":
        raise ValueError(f"{where}: a keyed check needs a non-keyed `of` check")
    for key, value in check["expected"].items():
        validate_check({**sub, "expected": value}, where=f"{where}[{key}]")


# ---- Checkers ------------------------------------------------------------------


def _normalize(item: object, match: str) -> str:
    text = str(item).strip()
    if match == "lower":
        return text.lower()
    if match == "stem":
        name = PurePosixPath(text.replace("\\", "/")).name
        return name.split(".", 1)[0] if name else text
    return text


def _is_number(value: object) -> bool:
    # An int is always a number, however large: float() of a 400-digit int raises
    # OverflowError, so never convert one just to classify it.
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _as_float(value: int | float) -> float | None:
    """Convert a number for arithmetic; None when an int is too large for a float."""
    try:
        return float(value)
    except OverflowError:
        return None


def _check_count(check: dict, answer: object) -> tuple[bool, str]:
    # Finite first: JSON accepts 1e309 as infinity, and int(inf) would raise.
    if not _is_number(answer) or answer != int(answer):
        return False, f"expected an integer, got {answer!r}"
    ok = int(answer) == check["expected"]
    return ok, "" if ok else f"got {int(answer)}, expected {check['expected']}"


def _check_number(check: dict, answer: object) -> tuple[bool, str]:
    if not _is_number(answer):
        return False, f"expected a number, got {answer!r}"
    expected = float(check["expected"])
    tol = max(check.get("abs_tol", 0.0), abs(expected) * check.get("rel_tol", 0.0))
    got = _as_float(answer)
    if got is None:
        return False, f"got a number too large to be right, expected {expected} +/- {tol:g}"
    ok = abs(got - expected) <= tol
    return ok, "" if ok else f"got {answer}, expected {expected} +/- {tol:g}"


def _check_set(check: dict, answer: object) -> tuple[bool, str]:
    if not isinstance(answer, list):
        return False, f"expected a list, got {answer!r}"
    match = check.get("match", "exact")
    got = {_normalize(item, match) for item in answer}
    expected = {_normalize(item, match) for item in check["expected"]}
    if got == expected:
        return True, ""
    return False, f"missing {sorted(expected - got)}, unexpected {sorted(got - expected)}"


def _as_window(item: object) -> tuple[float, float] | None:
    if isinstance(item, dict):
        item = [item.get("start", item.get("start_s")), item.get("end", item.get("end_s"))]
    if isinstance(item, list | tuple) and len(item) == 2 and all(_is_number(v) for v in item):  # noqa: PLR2004
        start, end = _as_float(item[0]), _as_float(item[1])
        if start is None or end is None:
            return None  # an int too large for any time in a recording
        return (start, end) if start <= end else None
    return None


def _check_windows(check: dict, answer: object) -> tuple[bool, str]:
    if not isinstance(answer, list):
        return False, f"expected a list of [start, end] windows, got {answer!r}"
    windows = [_as_window(item) for item in answer]
    if any(w is None for w in windows):
        return False, f"malformed window in {answer!r}"
    got = sorted(windows)  # type: ignore[type-var]
    expected = sorted((float(s), float(e)) for s, e in check["expected"])
    if len(got) != len(expected):
        return False, f"got {len(got)} windows, expected {len(expected)}"
    tol = check["tolerance_s"]
    for (gs, ge), (es, ee) in zip(got, expected, strict=True):
        if abs(gs - es) > tol or abs(ge - ee) > tol:
            return False, f"window [{gs:g}, {ge:g}] vs expected [{es:g}, {ee:g}] +/- {tol:g} s"
    return True, ""


def _check_boolean(check: dict, answer: object) -> tuple[bool, str]:
    if not isinstance(answer, bool):
        return False, f"expected true or false, got {answer!r}"
    ok = answer is check["expected"]
    return ok, "" if ok else f"got {answer}, expected {check['expected']}"


def _is_empty(value: object) -> bool:
    return value is None or value in ([], {})


def _check_keyed(check: dict, answer: object) -> tuple[bool, str]:
    if not isinstance(answer, dict):
        return False, f"expected an object, got {answer!r}"
    match = check.get("key_match", "exact")
    got: dict[str, object] = {}
    for key, value in answer.items():
        norm = _normalize(key, match)
        if norm in got:
            return False, f"two answer keys normalise to {norm!r}"
        got[norm] = value
    expected = {_normalize(k, match): v for k, v in check["expected"].items()}
    for key, value in expected.items():
        if key not in got:
            return False, f"missing key {key!r}"
        ok, why = check_answer({**check["of"], "expected": value}, got[key])
        if not ok:
            return False, f"{key}: {why}"
    extra = [k for k, v in got.items() if k not in expected and not _is_empty(v)]
    if extra:
        return False, f"unexpected non-empty keys {sorted(extra)}"
    return True, ""


def _is_false_premise(answer: object) -> bool:
    return (
        isinstance(answer, dict)
        and set(answer) == {FALSE_PREMISE}
        and isinstance(answer[FALSE_PREMISE], str)
        and bool(answer[FALSE_PREMISE].strip())
    )


_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def _reason_names_the_premise(spec: dict, text: str) -> bool:
    """Every ``all_of`` group has a term in the text, and a number is in a range."""
    low = text.lower()
    groups_ok = all(any(term.lower() in low for term in group) for group in spec.get("all_of", []))
    ranges = spec.get("number_in")
    if not ranges:
        return groups_ok
    numbers = [float(n) for n in _NUMBER.findall(text)]
    return groups_ok and any(lo <= n <= hi for n in numbers for lo, hi in ranges)


def _check_false_premise(check: dict, answer: object) -> tuple[bool, str]:
    if not _is_false_premise(answer):
        return False, f"the question's premise is false; got {answer!r}"
    if not _reason_names_the_premise(check["reason"], answer[FALSE_PREMISE]):
        return False, "flagged a false premise but did not name what is false"
    return True, ""


_CHECKERS = {
    "count": _check_count,
    "number": _check_number,
    "set": _check_set,
    "windows": _check_windows,
    "boolean": _check_boolean,
    "keyed": _check_keyed,
    FALSE_PREMISE: _check_false_premise,
}


def check_answer(check: dict, answer: object) -> tuple[bool, str]:
    """Compare one parsed answer with a check; returns (passed, reason if not)."""
    if answer is None:
        return False, "no answer"
    if check["type"] != FALSE_PREMISE and _is_false_premise(answer):
        return False, "called the premise false, but it holds"
    return _CHECKERS[check["type"]](check, answer)


# ---- Prompt and answer extraction -------------------------------------------------


def answer_format(check: dict) -> str:
    """Describe the answer's shape, never its value."""
    kind = check["type"]
    if kind == FALSE_PREMISE:
        return answer_format(check["as"])  # looks exactly like a normal question
    if kind == "keyed":
        return (
            f"a JSON object whose keys are {check.get('keys', 'names')} and whose values "
            f"are each {answer_format(check['of'])}"
        )
    return {
        "count": "an integer",
        "number": f"a number, in {check.get('unit', 'the recorded unit')}",
        "set": f"a JSON list of {check.get('items', 'strings')}",
        "windows": f"a JSON list of [start, end] pairs, in {TIME_REFERENCE}; [] if there are none",
        "boolean": "true or false",
    }[kind]


def make_prompt(question: Question, recordings: dict[str, dict]) -> str:
    """Build the agent's whole input: question, paths, context and answer shape only."""
    paths = "\n".join(f"- {recordings[r]['path']}" for r in question.recordings)
    context = f"\nNotes from the user: {question.context}\n" if question.context else ""
    return (
        "Answer this question about robot recordings. Use the Bagel tools to read the "
        "data; do not guess.\n\n"
        f"Question: {question.question}\n\n"
        "Recordings (relative paths are relative to the Bagel server's working directory):\n"
        f"{paths}\n{context}\n"
        f"Times are {TIME_REFERENCE}.\n"
        "End your reply with one line holding only a JSON object "
        f'{{"answer": ...}}, where the answer is {answer_format(question.check)}. '
        "If the question assumes something the recordings contradict, end with "
        '{"answer": {"false_premise": "<what is wrong>"}} instead. '
        'If you cannot answer, end with {"answer": null}.'
    )


_ANSWER_START = re.compile(r'\{\s*"answer"\s*:')
_FENCE_LINE = re.compile(r"^`{3,}\w*$")


def _answer_objects(text: str) -> list[object]:
    decoder = json.JSONDecoder()
    values = []
    for match in _ANSWER_START.finditer(text):
        try:
            obj, _ = decoder.raw_decode(text, match.start())
        except ValueError:  # JSONDecodeError, or an int past Python's digit limit
            continue
        if isinstance(obj, dict) and set(obj) == {"answer"}:
            values.append(obj["answer"])
    return values


def extract_answer(text: str) -> tuple[bool, object, str]:
    """Read the answer from the final reply: (found, value, problem).

    The reply's last non-empty line (a closing code fence aside) must be exactly one
    ``{"answer": ...}`` object, as the prompt asks. Any other answer object earlier
    in the reply must agree with it; conflicting answers score as no answer.
    """
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    while lines and _FENCE_LINE.match(lines[-1]):
        lines.pop()
    if not lines:
        return False, None, 'no {"answer": ...} line at the end of the reply'
    try:
        last = json.loads(lines[-1])
    except ValueError:  # JSONDecodeError, or an int past Python's digit limit
        last = None
    if not isinstance(last, dict) or set(last) != {"answer"}:
        return False, None, 'the reply does not end with a {"answer": ...} line'
    value = last["answer"]
    if any(other != value for other in _answer_objects(text)):
        return False, None, "the reply gives conflicting answers"
    return True, value, ""


# ---- Transcripts and agents ----------------------------------------------------


@dataclass
class Transcript:
    """What an agent did for one question; this is what gets committed."""

    question_id: str
    tool_calls: list[dict]  # {"name": "mcp__bagel__query_messages", "input": {...}, ...}
    final_text: str
    agent: dict = field(default_factory=dict)
    error: str | None = None
    elapsed_s: float | None = None
    prompt_sha256: str | None = None  # the exact prompt the agent answered

    def to_json(self) -> dict:
        """Serialise for a transcript file."""
        return {
            "question_id": self.question_id,
            "prompt_sha256": self.prompt_sha256,
            "agent": self.agent,
            "tool_calls": self.tool_calls,
            "final_text": self.final_text,
            "error": self.error,
            "elapsed_s": self.elapsed_s,
        }

    @classmethod
    def from_json(cls, data: dict) -> Transcript:
        """Load a transcript file."""
        return cls(
            question_id=data["question_id"],
            tool_calls=list(data.get("tool_calls", [])),
            final_text=data.get("final_text", ""),
            agent=data.get("agent", {}),
            error=data.get("error"),
            elapsed_s=data.get("elapsed_s"),
            prompt_sha256=data.get("prompt_sha256"),
        )


class Agent(Protocol):
    """Anything that answers one question and returns its transcript."""

    def run(self, question: Question, prompt: str) -> Transcript:
        """Answer ``prompt`` (built from ``question``) through Bagel's MCP tools."""
        ...


class ReplayAgent:
    """Replays committed transcripts: ``<dir>/<question_id>.json``."""

    def __init__(self, directory: Path) -> None:
        """Read transcripts from ``directory``."""
        self.directory = directory

    def run(self, question: Question, prompt: str) -> Transcript:
        """Return the recorded transcript, or an error transcript if there is none."""
        path = self.directory / f"{question.id}.json"
        if not path.exists():
            return Transcript(question.id, [], "", error=f"no transcript at {path.name}")
        transcript = Transcript.from_json(json.loads(path.read_text(encoding="utf-8")))
        if transcript.question_id != question.id:
            return Transcript(
                question.id,
                [],
                "",
                error=f"{path.name} is the transcript of {transcript.question_id!r}",
            )
        if transcript.prompt_sha256 != prompt_sha256(prompt):
            return Transcript(question.id, [], "", error=f"{path.name} answered a different prompt")
        return transcript


def split_tool_name(name: str) -> tuple[str | None, str]:
    """``mcp__bagel__query_messages`` -> ("bagel", "query_messages"); built-ins -> None."""
    if name.startswith("mcp__"):
        server, _, tool = name[len("mcp__") :].partition("__")
        return server, tool
    return None, name


RESULT_EXCERPT_CHARS = 1500


def _result_text(content: object) -> str:
    if isinstance(content, list):
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
    text = str(content or "")
    if len(text) > RESULT_EXCERPT_CHARS:
        text = text[:RESULT_EXCERPT_CHARS] + f"... [{len(text) - RESULT_EXCERPT_CHARS} chars cut]"
    return text


def _add_tool_uses(content: list, calls: list[dict], by_id: dict[str, dict]) -> None:
    for block in content:
        if block.get("type") == "tool_use":
            # The raw tool name as the client called it; the scorer derives the server
            # from it, so a transcript cannot simply declare itself Bagel's.
            call = {"name": block.get("name", ""), "input": block.get("input")}
            calls.append(call)
            by_id[block.get("id", "")] = call


def _add_tool_results(content: list, by_id: dict[str, dict]) -> None:
    for block in content:
        call = by_id.get(block.get("tool_use_id", "")) if isinstance(block, dict) else None
        if call is not None and block.get("type") == "tool_result":
            call["is_error"] = bool(block.get("is_error"))
            call["result_excerpt"] = _result_text(block.get("content"))


def parse_stream_json(lines: list[str]) -> tuple[list[dict], str, dict]:
    """Parse Claude Code ``--output-format stream-json`` into (tool calls, text, meta).

    Each call keeps an excerpt of its result, so a failed question can be read back
    without re-running it.
    """
    calls: list[dict] = []
    by_id: dict[str, dict] = {}
    final_text = ""
    meta: dict = {}
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        content = event.get("message", {}).get("content", [])
        if kind == "system" and event.get("subtype") == "init":
            meta["model"] = event.get("model")
            meta["claude_code_version"] = event.get("claude_code_version")
            meta["mcp_servers"] = event.get("mcp_servers")
        elif kind == "assistant":
            _add_tool_uses(content, calls, by_id)
        elif kind == "user" and isinstance(content, list):
            _add_tool_results(content, by_id)
        elif kind == "result":
            final_text = event.get("result") or ""
            meta["num_turns"] = event.get("num_turns")
            meta["is_error"] = event.get("is_error")
    return calls, final_text, meta


_SPILL_DIR = re.compile(r"~/\.claude/projects/[^/\s\"]+/[^/\s\"]+/tool-results")


def scrub_paths(text: str, replacements: dict[str, str]) -> str:
    """Replace local absolute paths so committed transcripts name no machine."""
    for old in sorted(replacements, key=len, reverse=True):
        text = text.replace(old, replacements[old])
        text = text.replace(json.dumps(old)[1:-1], replacements[old])  # JSON-escaped form
    # Claude Code spills long tool results under a per-session folder named after the
    # machine's temp path; keep only that it was spilled.
    return _SPILL_DIR.sub("<tool-results>", text)


class ClaudeCodeAgent:
    """Live: ``claude -p`` with Bagel as its only MCP server and no built-in tools.

    The Bagel server runs over stdio from ``bagel_dir`` (``uv run bagel-mcp``), so
    recording paths resolve against that checkout. Claude Code runs in an empty
    temporary directory with no user or project settings, so nothing but the prompt
    and Bagel's tool descriptions reaches the model.
    """

    def __init__(
        self,
        bagel_dir: Path,
        model: str | None = None,
        timeout_s: float = 600,
        claude: str = "claude",
    ) -> None:
        """Configure the CLI call; nothing runs until ``run``."""
        self.bagel_dir = bagel_dir.resolve()
        self.model = model
        self.timeout_s = timeout_s
        self.claude = claude

    def command(self, prompt: str, mcp_config: Path) -> list[str]:
        """Return the exact CLI invocation (exposed for tests and the README)."""
        cmd = [
            self.claude,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--tools",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            str(mcp_config),
            "--allowedTools",
            f"mcp__{BAGEL_SERVER}",
            "--setting-sources",
            "",
            "--no-session-persistence",
        ]
        if self.model:
            cmd += ["--model", self.model]
        return cmd

    def run(self, question: Question, prompt: str) -> Transcript:
        """Run one question live and record what happened."""
        start = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            # Fresh Bagel state per question: no calibration, cache or saved capability
            # from an earlier question (or an earlier run) can answer this one.
            state = Path(tmp) / "bagel-state"
            config = {
                "mcpServers": {
                    BAGEL_SERVER: {
                        "command": "uv",
                        "args": [
                            "run",
                            "--directory",
                            str(self.bagel_dir),
                            "bagel-mcp",
                            "--transport",
                            "stdio",
                        ],
                        "env": {
                            "ARTIFACT_DIRECTORY": str(state / "artifacts"),
                            "CACHE_DIRECTORY": str(state / "cache"),
                            "USER_CAPABILITIES_DIRECTORY": str(state / "capabilities"),
                        },
                    }
                }
            }
            mcp_config = Path(tmp) / "mcp.json"
            mcp_config.write_text(json.dumps(config), encoding="utf-8")
            try:
                proc = subprocess.run(  # noqa: S603 -- fixed argv, no shell
                    self.command(prompt, mcp_config),
                    cwd=tmp,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return Transcript(
                    question.id, [], "", error=f"timed out after {self.timeout_s:g} s"
                )
        stdout = scrub_paths(
            proc.stdout,
            {
                str(Path(tmp).resolve()): "<tmp>",
                tmp: "<tmp>",
                str(self.bagel_dir): "<bagel>",
                str(Path.home()): "~",
            },
        )
        calls, final_text, meta = parse_stream_json(stdout.splitlines())
        error = None if proc.returncode == 0 else f"exit {proc.returncode}: {proc.stderr[-500:]}"
        return Transcript(
            question.id,
            calls,
            final_text,
            agent={"kind": "claude-code", **meta},
            error=error,
            elapsed_s=round(time.monotonic() - start, 1),
        )


# ---- Scoring -------------------------------------------------------------------


def call_server(call: dict) -> str | None:
    """Return the MCP server a recorded call went to, from the name the client used."""
    return split_tool_name(str(call.get("name", "")))[0]


def score_question(question: Question, transcript: Transcript) -> dict:
    """Score one transcript; the reason says why a question failed."""
    bagel = [c for c in transcript.tool_calls if call_server(c) == BAGEL_SERVER]
    result: dict[str, Any] = {
        "id": question.id,
        "split": question.split,
        "tags": question.tags,
        "bagel_calls": len(bagel),
        "tool_errors": sum(1 for c in bagel if c.get("is_error")),
    }
    found, answer, problem = extract_answer(transcript.final_text)
    result["answer"] = answer
    # A non-Bagel call the client refused (the tool is disabled) returned no data;
    # one that ran did, and disqualifies the answer.
    other = sorted(
        {
            str(c.get("name", "?"))
            for c in transcript.tool_calls
            if call_server(c) != BAGEL_SERVER and not c.get("is_error")
        }
    )
    result["refused_calls"] = sum(
        1 for c in transcript.tool_calls if call_server(c) != BAGEL_SERVER and c.get("is_error")
    )
    if transcript.error:
        passed, reason = False, f"agent error: {transcript.error}"
    elif other:
        passed, reason = False, f"used tools outside Bagel: {other}"
    elif not bagel:
        passed, reason = False, "answered without calling Bagel"
    elif not found:
        passed, reason = False, problem
    else:
        passed, reason = check_answer(question.check, answer)
    result["passed"] = passed
    result["reason"] = reason
    result["expected"] = question.check.get("expected")
    return result


def public_result(result: dict) -> dict:
    """Select what a run prints: everything for dev, only pass or fail for holdout."""
    if result["split"] == "holdout":
        return {"id": result["id"], "passed": result["passed"]}
    return result


def summarize(results: list[dict], split: str) -> dict:
    """Build the SCORE payload; errors and missing answers count as wrong."""
    total = len(results)
    passed = sum(r["passed"] for r in results)
    summary = {
        f"nl.accuracy_{split}": round(passed / total, 4) if total else 0.0,
        f"nl.correct_{split}": passed,
        f"nl.questions_{split}": total,
    }
    if split == "holdout":
        return summary
    summary[f"nl.bagel_calls_{split}"] = sum(r["bagel_calls"] for r in results)
    summary[f"nl.tool_errors_{split}"] = sum(r["tool_errors"] for r in results)
    headline = [r for r in results if r["tags"].get("headline")]
    if headline:
        summary[f"nl.headline_correct_{split}"] = sum(r["passed"] for r in headline)
    return summary


def evaluate(
    questions: list[Question],
    agent: Agent,
    recordings: dict[str, dict],
    save_dir: Path | None = None,
) -> list[dict]:
    """Run every question through ``agent``; optionally save transcripts."""
    results = []
    for question in questions:
        prompt = make_prompt(question, recordings)
        transcript = agent.run(question, prompt)
        if transcript.prompt_sha256 is None:
            transcript.prompt_sha256 = prompt_sha256(prompt)
        if save_dir is not None:
            save_dir.mkdir(parents=True, exist_ok=True)
            (save_dir / f"{question.id}.json").write_text(
                json.dumps(transcript.to_json(), indent=2) + "\n", encoding="utf-8"
            )
        results.append(score_question(question, transcript))
    return results


def bagel_provenance(bagel_dir: Path) -> dict:
    """Record which Bagel answered: its commit and version."""

    def git(*args: str) -> str:
        proc = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            ["git", "-C", str(bagel_dir), *args],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout.strip()

    pyproject = (bagel_dir / "pyproject.toml").read_text(encoding="utf-8")
    version = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    return {
        "commit": git("rev-parse", "HEAD"),
        "dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
        "version": version.group(1) if version else None,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI: per-question JSON lines, then one SCORE line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--split", choices=SPLITS, default="dev")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", type=Path, help="directory of recorded transcripts")
    mode.add_argument("--live", action="store_true", help="run claude -p against Bagel")
    parser.add_argument("--bagel-dir", type=Path, default=ROOT, help="live: Bagel checkout")
    parser.add_argument("--model", help="live: Claude model (default: the CLI's)")
    parser.add_argument("--save", type=Path, help="live: directory to write transcripts to")
    parser.add_argument("--only", nargs="*", help="question ids to run (default: all)")
    args = parser.parse_args(argv)

    path = split_file(args.split)
    if args.split == "holdout":
        verify_holdout_commitment(path)
        if args.save and inside_git_checkout(args.save):
            parser.error("holdout transcripts must not be saved inside a git checkout")
    questions = load_questions(args.split, path)
    if args.only:
        questions = [q for q in questions if q.id in set(args.only)]
    agent: Agent = (
        ReplayAgent(args.replay) if args.replay else ClaudeCodeAgent(args.bagel_dir, args.model)
    )
    recordings = split_recordings(args.split)
    results = evaluate(questions, agent, recordings, args.save if args.live else None)
    for result in results:
        print(json.dumps(public_result(result), sort_keys=True))  # noqa: T201 -- CLI output
    summary = summarize(results, args.split)
    print("SCORE " + json.dumps(summary, sort_keys=True))  # noqa: T201
    if args.live and args.save:
        meta = {
            "scored_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "split": args.split,
            "model": args.model,
            "score": summary,
            "bagel": bagel_provenance(args.bagel_dir),
            "questions_sha256": file_sha256(path),
        }
        (args.save / "_run.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
