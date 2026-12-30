"""The tuning loop: baseline, explore, finalists, holdout, decide, write.

Every trial is one line in ``attempts.jsonl`` (``bagel.nav.attempt.v1``), appended and
fsynced before the next trial starts, so a study can be stopped at any point and
resumed: it replays the ledger and runs only what is missing.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import yaml

from bagel_mcp.nav import objective as nav_objective
from bagel_mcp.nav import search, yamlpath
from bagel_mcp.nav.holdout import Holdout
from bagel_mcp.nav.objective import Evaluation, Objective, Violation
from bagel_mcp.nav.scenarios import Scenario, ScenarioSet
from bagel_mcp.nav.space import Candidate, Space
from bagel_mcp.nav.trial import InfrastructureError, TrialResult, TrialRunner, scenario_params
from bagel_mcp.provenance import code_identity
from bagel_mcp.provenance.atomic import atomic_write
from bagel_mcp.provenance.canonical import digest

STUDY_SCHEMA = "bagel.nav.study.v1"
ATTEMPT_SCHEMA = "bagel.nav.attempt.v1"
BASELINE = Candidate("c0000", {})
PHASES = ("baseline", "explore", "finalist")
ATTEMPT_KEYS = (
    "schema", "seq", "phase", "candidate_id", "knobs", "scenario", "repeat", "seed",
    "execution_id", "run_id", "status", "reason", "exit_class", "scores", "score_status",
    "objective", "recording_sha256", "started_at", "finished_at",
)  # fmt: skip
RECORDING = "recording.mcap"
UNCHANGED_BY_RESUME = ("space", "objective", "scenarios", "params_file")


class StudyError(RuntimeError):
    """The study cannot run as asked."""


class BaselineUnscoredError(StudyError):
    """The baseline cannot produce a score the objective needs (so nothing could be compared)."""


class StudyStopped(StudyError):  # noqa: N818 -- a state, not a fault
    """The study stopped on something that is not the candidate's fault; resume to continue."""

    def __init__(self, reason: str, detail: str) -> None:
        """Remember why, and the detail."""
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail = reason, detail


@dataclass(frozen=True)
class Options:
    """How a study searches."""

    max_candidates: int = 24
    max_wall_minutes: float = 480
    finalists: int = 3
    repeats: int = 3
    min_gain: float = 0.05
    patience: int | None = None
    strategy: str = "auto"
    seed: int = 0
    keep_recordings: Literal["finalists", "all"] = "finalists"

    def __post_init__(self) -> None:
        """Refuse settings that cannot work."""
        positive = (self.max_candidates, self.max_wall_minutes, self.finalists, self.repeats)
        if min(positive) < 1 or self.min_gain < 0 or (self.patience or 1) < 1:
            raise ValueError(
                "Budgets, finalists and repeats are at least 1; min_gain is not negative."
            )
        if self.keep_recordings not in ("finalists", "all"):
            raise ValueError("keep_recordings is finalists or all.")


@dataclass
class Outcome:
    """What a study decided."""

    accepted: bool
    decision: str
    best_candidate: str | None = None
    best_knobs: dict | None = None
    notes: list[str] = field(default_factory=list)
    holdout: dict | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _violations(evaluation: Evaluation) -> list[dict]:
    return [
        {"score": v.score, "kind": v.kind, "limit": v.limit, "got": v.got}
        for v in evaluation.violations
    ]


def _evaluation(attempt: dict) -> Evaluation:
    result = attempt["objective"]
    return Evaluation(
        result["value"], result["feasible"], tuple(Violation(**v) for v in result["violations"])
    )


class Ledger:
    """An append-only file of attempts."""

    def __init__(self, path: Path) -> None:
        """Repair a torn last line, if a kill left one."""
        self.path = path
        if path.exists():
            data = path.read_bytes()
            if data and not data.endswith(b"\n"):
                path.write_bytes(data[: data.rfind(b"\n") + 1])

    def read(self) -> list[dict]:
        """Return every attempt, in order."""
        if not self.path.exists():
            return []
        lines = [json.loads(line) for line in self.path.read_text().splitlines() if line]
        for line in lines:
            validate_attempt(line)
        return lines

    def append(self, attempt: dict) -> None:
        """Write one attempt and flush it to disk before returning."""
        validate_attempt(attempt)
        new = not self.path.exists()
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(attempt, sort_keys=True, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        if new:
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)


def validate_attempt(attempt: dict) -> None:
    """Refuse anything but the closed ``bagel.nav.attempt.v1`` record."""
    if not isinstance(attempt, dict) or set(attempt) != set(ATTEMPT_KEYS):
        raise ValueError("An attempt has exactly the documented fields.")
    if attempt["schema"] != ATTEMPT_SCHEMA or attempt["phase"] not in PHASES:
        raise ValueError("Unsupported attempt schema or phase.")
    if attempt["status"] not in ("scored", "unscored"):
        raise ValueError("An attempt is scored or unscored.")
    if any(
        not isinstance(v, int | float) or not math.isfinite(v) for v in attempt["scores"].values()
    ):
        raise ValueError("Scores are finite numbers.")


def _write_text(path: Path, text: str) -> None:
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


class Study:
    """One tuning study in one directory."""

    def __init__(  # noqa: PLR0913 -- the study's inputs are all distinct
        self,
        directory: Path | str,
        space: Space,
        objective: Objective,
        scenarios: ScenarioSet,
        runner_factory: Callable[[Path], TrialRunner],
        *,
        params_file: Path | str,
        options: Options | None = None,
        holdout: Holdout | None = None,
        catalogue: tuple[dict, dict] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Bind the inputs; nothing runs until ``run``."""
        self.directory = Path(directory)
        self.space, self.objective, self.scenarios = space, objective, scenarios
        self.runner_factory = runner_factory
        self.params_file = Path(params_file)
        self.options = options or Options()
        self.holdout = holdout
        self.catalogue = catalogue
        self.clock = clock

    # -- setup ---------------------------------------------------------------------------

    def _digests(self, baseline_bytes: bytes) -> dict:
        def of(model: object) -> str:
            return digest(model.model_dump(mode="json", by_alias=True))

        return {
            "space": of(self.space),
            "objective": of(self.objective),
            "scenarios": of(self.scenarios),
            "params_file": hashlib.sha256(baseline_bytes).hexdigest(),
        }

    def _prepare(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        data = self.params_file.read_bytes()
        self.baseline_doc = yaml.safe_load(data)
        self.space.check_baseline(self.baseline_doc)
        if self.catalogue is not None:
            try:
                self.space.check_catalogue(*self.catalogue)
            except (ValueError, KeyError) as error:
                raise ValueError(
                    f"The driver's catalogue does not offer this space: {error}"
                ) from error
        self.digests = self._digests(data)
        self.runner = self.runner_factory(self.directory / "runner")
        self.state_path = self.directory / "study.json"
        settings = {
            "strategy": self.options.strategy,
            "seed": self.options.seed,
            "max_candidates": self.options.max_candidates,
            "finalists": self.options.finalists,
            "repeats": self.options.repeats,
            "min_gain": self.options.min_gain,
            "knob_order": list(self.space.knobs),  # candidate ids number the knobs in this order
        }
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text())
            for name in UNCHANGED_BY_RESUME:
                if self.state["digests"][name] != self.digests[name]:
                    raise StudyError(
                        f"The {name} changed since this study started; start a new study."
                    )
            if self.state["runner"] != json.loads(json.dumps(self.runner.describe())):
                raise StudyError(
                    "The runner (images, limits or scoring settings) changed since this study "
                    "started; its recorded trials would not be comparable. Start a new study."
                )
            if self.state["settings"] != settings:
                raise StudyError("The search settings changed since this study started.")
            if self.holdout is None and self.state.get("holdout"):
                raise StudyError(
                    "This study committed to a holdout set; resume it with --holdout "
                    f"{self.state['holdout']['commitment']['set']} (a study cannot drop its "
                    "validation), or start a new study."
                )
        else:
            self.state = {
                "schema": STUDY_SCHEMA,
                "study_id": "st_" + os.urandom(8).hex(),
                "created_at": _now(),
                "digests": self.digests,
                "settings": settings,
                "aggregate": self.objective.aggregate_.model_dump(),
                "runner": self.runner.describe(),
                "code": code_identity.safe_current().identity,
                "holdout": None,
                "status": "running",
                "progress": {},
            }
        self._commit_holdout()
        if self.holdout is not None:
            self.holdout.ensure_budget(self.state["study_id"])
        self.state["status"] = "running"
        self.state.pop("reason", None)
        self._save()
        self.ledger = Ledger(self.directory / "attempts.jsonl")
        self.attempts = self.ledger.read()
        self.done = {
            (a["candidate_id"], a["scenario"], a["repeat"]): a
            for a in self.attempts
            if a["reason"] not in ("infrastructure", "baseline_mismatch")
        }
        self.strategy = search.make(
            self.space, self.options.max_candidates, self.options.seed, self.options.strategy
        )
        self._check_ledger_candidates()

    def _check_ledger_candidates(self) -> None:
        """Refuse a ledger whose candidate ids mean other knob values than the search proposes."""
        meaning = {c.candidate_id: c.knobs for c in self.strategy.propose([], limit=10**6)}
        meaning[BASELINE.candidate_id] = BASELINE.knobs
        for attempt in self.attempts:
            if meaning.get(attempt["candidate_id"]) != attempt["knobs"]:
                raise StudyError(
                    f"Candidate {attempt['candidate_id']} in the ledger has other knob values "
                    "than the search now proposes; start a new study."
                )

    def _commit_holdout(self) -> None:
        path = self.directory / "holdout.commitment.json"
        if self.holdout is None:
            return
        if path.exists() and json.loads(path.read_text()) != self.holdout.commitment:
            raise nav_holdout_error()
        _write_text(path, json.dumps(self.holdout.commitment, sort_keys=True) + "\n")
        self.state["holdout"] = {
            **(self.state.get("holdout") or {}),
            "commitment": self.holdout.commitment,
        }

    def _save(self) -> None:
        atomic_write(self.state_path, self.state)

    # -- one trial -----------------------------------------------------------------------

    def _trial(
        self, phase: str, candidate: Candidate, scenario: Scenario, repeat: int
    ) -> Evaluation:
        key = (candidate.candidate_id, scenario.id, repeat)
        if key in self.done:
            return _evaluation(self.done[key])
        params = scenario_params(self.scenarios, scenario, repeat, self.runner.declared_params)
        for _ in range(2):
            started = _now()
            result = self.runner.run(candidate, params)
            attempt, evaluation = self._attempt(phase, candidate, scenario, repeat, params, result)
            attempt["started_at"], attempt["finished_at"] = started, _now()
            self.ledger.append(attempt)
            self.attempts.append(attempt)
            if attempt["reason"] == "baseline_mismatch":
                raise StudyStopped(
                    "baseline_mismatch",
                    "the simulator image's baseline params differ from the study's params file.",
                )
            if result.kind != "infrastructure":
                self.done[key] = attempt
                self._tidy(phase, result)
                return evaluation
        raise StudyStopped("infrastructure", result.detail or "the trial runner failed twice")

    def _attempt(  # noqa: PLR0913 -- one trial's identity and outcome
        self,
        phase: str,
        candidate: Candidate,
        scenario: Scenario,
        repeat: int,
        params: dict,
        result: TrialResult,
    ) -> tuple[dict, Evaluation]:
        objective = self.objective
        reason: str | None = None
        if result.kind == "ok" and result.baseline_sha256 not in (
            None,
            self.digests["params_file"],
        ):
            evaluation, reason = objective.evaluate({}), "baseline_mismatch"
        elif result.kind == "ok":
            evaluation = objective.evaluate(result.scores)
            reason = "missing_score" if evaluation.missing else None
        elif result.kind == "crashed":
            evaluation, reason = objective.evaluate({}), result.exit_class or "crashed"
        else:
            evaluation, reason = Evaluation(None, False), "infrastructure"
        attempt = {
            "schema": ATTEMPT_SCHEMA,
            "seq": len(self.attempts),
            "phase": phase,
            "candidate_id": candidate.candidate_id,
            "knobs": candidate.knobs,
            "scenario": scenario.id,
            "repeat": repeat,
            "seed": params["seed"],
            "execution_id": result.execution_id,
            "run_id": result.run_id,
            "status": "unscored" if reason else "scored",
            "reason": reason,
            "exit_class": result.exit_class,
            "scores": result.scores if reason in (None, "missing_score") else {},
            "score_status": result.score_status if result.kind == "ok" else {},
            "objective": {
                "value": evaluation.value,
                "feasible": evaluation.feasible,
                "violations": _violations(evaluation),
            },
            "recording_sha256": result.recording_sha256,
            "started_at": "",
            "finished_at": "",
        }
        return attempt, evaluation

    def _tidy(self, phase: str, result: TrialResult) -> None:
        """Drop an exploring trial's recording; finalists and the baseline keep theirs."""
        if phase == "explore" and self.options.keep_recordings == "finalists" and result.recording:
            result.recording.unlink(missing_ok=True)

    # -- phases --------------------------------------------------------------------------

    def _aggregate(self, candidate_id: str, phases: tuple[str, ...]) -> Evaluation | None:
        runs: dict[str, list[Evaluation]] = {}
        for scenario in self.scenarios.scenarios:
            rows = sorted(
                (a for a in self.done.values() if a["candidate_id"] == candidate_id
                 and a["scenario"] == scenario.id and a["phase"] in phases),
                key=lambda a: a["repeat"],
            )  # fmt: skip
            if rows:
                runs[scenario.id] = [_evaluation(a) for a in rows]
        return self.objective.aggregate(runs) if runs else None

    def _complete(self, candidate_id: str) -> bool:
        """Whether every scenario was run, or one failed (so the rest were not worth running)."""
        rows = [
            a for a in self.done.values()
            if a["candidate_id"] == candidate_id and a["phase"] == "explore"
        ]  # fmt: skip
        return len(rows) == len(self.scenarios.scenarios) or any(
            a["status"] == "unscored" for a in rows
        )

    def _baseline(self) -> None:
        for scenario in self.scenarios.scenarios:
            self._trial("baseline", BASELINE, scenario, 0)
        missing = sorted(
            {
                v["score"]
                for a in self.done.values()
                if a["phase"] == "baseline"
                for v in a["objective"]["violations"]
                if v["kind"] == "missing"
            }
        )
        crashed = {
            a["reason"]
            for a in self.done.values()
            if a["phase"] == "baseline" and a["status"] == "unscored"
        }
        if missing or crashed:
            detail = (
                f"scores {', '.join(missing)}"
                if missing
                else f"trial ended {', '.join(sorted(crashed))}"
            )
            raise BaselineUnscoredError(
                f"The baseline cannot produce what the objective needs ({detail}); "
                "nothing could be compared. Fix the recording or the objective first."
            )

    def _spent(self, started: float) -> float:
        """Seconds of this study's wall time: earlier runs (kept in study.json) plus this one."""
        return self.state["progress"].get("wall_seconds", 0.0) + self.clock() - started

    def _over_budget(self, started: float) -> bool:
        return self._spent(started) > self.options.max_wall_minutes * 60

    def _failed_exploring(self, candidate: Candidate) -> bool:
        return any(
            a["candidate_id"] == candidate.candidate_id
            and a["phase"] == "explore"
            and a["status"] == "unscored"
            for a in self.done.values()
        )

    def _explore(self, started: float) -> list[str]:
        progress = self.state["progress"]
        if "explore" in progress:
            return progress["explore"]["notes"]
        notes: list[str] = []
        best: float | None = None
        stale = 0
        stopped = False
        for candidate in self.strategy.propose([], limit=self.options.max_candidates):
            for scenario in self.scenarios.scenarios:
                # A resume must not spend trials on a candidate already known to fail.
                if (candidate.candidate_id, scenario.id, 0) in self.done or (
                    self._failed_exploring(candidate)
                ):
                    continue
                if self._over_budget(started):
                    minutes = f"{self.options.max_wall_minutes:g}"
                    notes.append(f"stopped exploring: wall budget of {minutes} min used")
                    stopped = True
                    break
                if self._trial("explore", candidate, scenario, 0).value is None:
                    break  # unscored: the candidate is infeasible, the rest is not worth running
            if stopped:
                break
            result = self._aggregate(candidate.candidate_id, ("explore",))
            improved = bool(result and result.feasible and result.value is not None) and (
                best is None or result.value < best
            )
            if improved:
                best, stale = result.value, 0
            else:
                stale += 1
            if self.options.patience and stale >= self.options.patience:
                notes.append(
                    f"stopped exploring: patience of {self.options.patience} without improvement"
                )
                break
        progress["explore"] = {"notes": notes}
        self._save()
        return notes

    def _finalists(self) -> list[Candidate]:
        ranked = nav_objective.order(
            (c.candidate_id, evaluation)
            for c in self.strategy.propose([], limit=self.options.max_candidates)
            if self._complete(c.candidate_id)
            and (evaluation := self._aggregate(c.candidate_id, ("explore",))) is not None
            and evaluation.feasible
            and evaluation.value is not None
        )
        by_id = {
            c.candidate_id: c for c in self.strategy.propose([], limit=self.options.max_candidates)
        }
        return [by_id[candidate_id] for candidate_id, _ in ranked[: self.options.finalists]]

    def _run_finalists(self, finalists: list[Candidate]) -> list[tuple[str, Evaluation]]:
        for candidate in (BASELINE, *finalists):
            for repeat in range(1, self.options.repeats + 1):
                for scenario in self.scenarios.scenarios:
                    self._trial("finalist", candidate, scenario, repeat)
        return nav_objective.order(
            (c.candidate_id, self._aggregate(c.candidate_id, ("finalist",)))
            for c in (BASELINE, *finalists)
        )

    # -- the whole study -----------------------------------------------------------------

    def run(self) -> Outcome:
        """Run, or resume, the study; return its decision."""
        self._prepare()
        started = self.clock()
        try:
            self._baseline()
            notes = self._explore(started)
            finalists = self._finalists()
            ranked = self._run_finalists(finalists) if finalists else []
            outcome = self._decide(finalists, ranked, list(notes))
        except InfrastructureError as failed:
            self.state.update(status="stopped", reason=f"infrastructure: {failed}")
            self._save()
            raise StudyStopped("infrastructure", str(failed)) from failed
        except StudyStopped as stopped:
            self.state.update(status="stopped", reason=str(stopped))
            self._save()
            raise
        except BaselineUnscoredError as refused:
            self.state.update(status="refused", reason=str(refused))
            self._save()
            raise
        finally:
            self.state["progress"]["wall_seconds"] = self._spent(started)  # a resume adds to it
            self._save()
        self._write(outcome, finalists, ranked)
        return outcome

    def _decide(self, finalists: list[Candidate], ranked: list, notes: list[str]) -> Outcome:
        if not finalists:
            return Outcome(
                False, "kept: no candidate met the requirements on the dev scenarios", notes=notes
            )
        by_id = {c.candidate_id: c for c in finalists}
        top_id, top = ranked[0]
        contenders = [(i, e) for i, e in ranked if i in by_id and e.feasible]
        best = by_id[contenders[0][0]] if contenders else finalists[0]
        base = {"best_candidate": best.candidate_id, "best_knobs": best.knobs, "notes": notes}
        if top_id == BASELINE.candidate_id or not top.feasible:
            return Outcome(False, "kept: the baseline is still best on the dev scenarios", **base)
        if self.holdout is None:
            return Outcome(False, "kept: not validated on held-out scenarios", **base)
        result = self.holdout.evaluate(
            self.state["study_id"], BASELINE, best, self.objective, self.runner_factory_for_holdout,
            repeats=self.options.repeats, min_gain=self.options.min_gain,
        )  # fmt: skip
        self.state["holdout"] = {**self.state["holdout"], "result": result}
        self._save()
        if result["improved"]:
            if result["objective_baseline"] is None:
                decision = (
                    "accepted: on held-out scenarios the baseline missed a requirement "
                    f"(no objective value) and the best candidate scored {result['objective_best']}"
                )
            else:
                decision = (
                    f"accepted: on held-out scenarios the objective went from "
                    f"{result['objective_baseline']} to {result['objective_best']}"
                )
            return Outcome(True, decision, holdout=result, **base)
        return Outcome(False, "kept: no reliable improvement", holdout=result, **base)

    @property
    def runner_factory_for_holdout(self) -> Callable[[Path], TrialRunner]:
        """The factory the holdout builds its own runner with."""
        return self.runner_factory

    # -- output --------------------------------------------------------------------------

    def _write(self, outcome: Outcome, finalists: list[Candidate], ranked: list) -> None:
        for name in ("best_params.yaml", "best.diff"):
            if not outcome.accepted:
                (self.directory / name).unlink(missing_ok=True)  # never leave a stale export
        if outcome.accepted:
            overrides = self.space.overrides(outcome.best_knobs)
            patched = yamlpath.patch(self.baseline_doc, overrides)
            _write_text(
                self.directory / "best_params.yaml", yaml.safe_dump(patched, sort_keys=False)
            )
            changes = []
            for path, new in overrides.items():
                old = yamlpath.get(self.baseline_doc, path)
                if old != new or type(old) is not type(new):
                    changes.append(f"{path}: {json.dumps(old)} -> {json.dumps(new)}")
            _write_text(self.directory / "best.diff", "\n".join(changes) + "\n")
        _write_text(self.directory / "report.md", self._report(outcome, ranked))
        self.state.update(
            status="done",
            decision={
                "accepted": outcome.accepted,
                "text": outcome.decision,
                "best": outcome.best_candidate,
            },
        )
        self._save()

    def _report(self, outcome: Outcome, ranked: list) -> str:
        lines = [
            f"# Navigation tuning study {self.state['study_id']}",
            "",
            f"**Decision:** {outcome.decision}",
            "",
        ]
        lines += [f"- {note}" for note in outcome.notes]
        if outcome.best_knobs is not None:
            lines += [
                "",
                f"Best candidate on the dev scenarios: `{outcome.best_candidate}`"
                f" {json.dumps(outcome.best_knobs)}",
            ]
        if outcome.holdout:
            held = outcome.holdout
            lines += [
                "",
                f"Held out ({held['scenarios']} scenarios x {held['repeats']} repeats,"
                " rounded to 0.05): "
                f"baseline {_held_value(held, 'baseline')}, best {_held_value(held, 'best')}.",
            ]
        lines += [
            "",
            "| candidate | knobs | explore | feasible | finalist |",
            "|---|---|---|---|---|",
        ]
        for row in candidate_rows(
            self.attempts, self.objective.aggregate_, [s.id for s in self.scenarios.scenarios]
        ):
            lines.append(row_line(row))
        executions = self.directory / "runner" / "executor" / "executions"
        if outcome.best_candidate and executions.is_dir():
            shown = [
                f"- `{a['candidate_id']}` {a['scenario']}: {p}"
                for a in self.done.values()
                if a["phase"] == "finalist"
                and a["candidate_id"] in (outcome.best_candidate, "c0000")
                and (p := executions / str(a["execution_id"]) / "artifacts" / RECORDING).exists()
            ]  # fmt: skip
            if shown:
                lines += ["", "Recordings to open:", *shown]
        return "\n".join(lines) + "\n"


def _held_value(held: dict, who: str) -> str:
    """Say a held-out objective, or in words why there is none."""
    value = held.get(f"objective_{who}")
    if value is not None:
        return str(value)
    status = held.get(f"{who}_status") or "could not be scored"
    return f"no objective value (the {who} {status})"


def nav_holdout_error() -> Exception:
    """Return the error for a study asked to use a holdout set it did not commit to."""
    from bagel_mcp.nav.holdout import CommitmentError

    return CommitmentError("This study committed to a different holdout set.")


# -- reading a study back -------------------------------------------------------------------


def candidate_rows(
    attempts: list[dict], how: nav_objective.Aggregate, scenarios: list[str]
) -> list[dict]:
    """One row per candidate: its knobs and its explore and finalist evaluations."""
    rows: dict[str, dict] = {}
    for attempt in attempts:
        if attempt["reason"] == "infrastructure":
            continue
        row = rows.setdefault(
            attempt["candidate_id"],
            {
                "id": attempt["candidate_id"],
                "knobs": attempt["knobs"],
                "explore": {},
                "finalist": {},
            },
        )
        phase = "finalist" if attempt["phase"] == "finalist" else "explore"
        row[phase].setdefault(attempt["scenario"], []).append(_evaluation(attempt))
    for row in rows.values():
        for phase in ("explore", "finalist"):
            runs = {s: row[phase][s] for s in scenarios if s in row[phase]}
            row[phase] = nav_objective.combine(runs, how) if runs else None
    return sorted(rows.values(), key=lambda r: r["id"])


def row_line(row: dict) -> str:
    """Return one report row."""

    def value(evaluation: Evaluation | None) -> str:
        return "-" if evaluation is None or evaluation.value is None else f"{evaluation.value:.3f}"

    explore = row["explore"]
    feasible = "-" if explore is None else ("yes" if explore.feasible else "no")
    cells = [row["id"], json.dumps(row["knobs"]), value(explore), feasible, value(row["finalist"])]
    return "| " + " | ".join(cells) + " |"


def show(directory: Path | str) -> str:
    """Return a table of a study's candidates, from its ledger alone."""
    directory = Path(directory)
    state = json.loads((directory / "study.json").read_text())
    attempts = Ledger(directory / "attempts.jsonl").read()
    scenarios = sorted(
        {a["scenario"] for a in attempts},
        key=lambda s: next(a["seq"] for a in attempts if a["scenario"] == s),
    )
    how = nav_objective.Aggregate.model_validate(state["aggregate"])
    header = f"study {state['study_id']}: {state['status']}"
    if decision := state.get("decision"):
        header += f", {decision['text']}"
    rows = candidate_rows(attempts, how, scenarios)
    table = ["| candidate | knobs | explore | feasible | finalist |", "|---|---|---|---|---|"]
    return "\n".join([header, "", *table, *(row_line(r) for r in rows)]) + "\n"
