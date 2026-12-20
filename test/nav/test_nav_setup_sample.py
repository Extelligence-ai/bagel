"""``setup-sample``: the host preparation for a simulator sample, without a container engine."""

import json
from pathlib import Path

import pytest
import yaml

from bagel_mcp.nav import __main__ as nav_cli
from bagel_mcp.nav import catalogue, setup_sample, yamlpath
from bagel_mcp.nav import objective as nav_objective
from bagel_mcp.nav import scenarios as nav_scenarios
from bagel_mcp.nav import space as nav_space
from bagel_mcp.nav.runner import load_catalogue, runtime_class_for
from bagel_mcp.nav.scores import SCORE_NAMES
from bagel_mcp.sink.publish.trials import contract
from bagel_mcp.sink.publish.trials.profile import TrialProfile

ROOT = Path(__file__).resolve().parents[2]
TB3 = ROOT / "docker" / "nav-sim" / "tb3"
EXAMPLES = ROOT / "examples" / "nav_tuning"


def _check_study_files(folder: Path, catalogue_folder: Path) -> None:
    """The space, objective and scenarios fit together and fit the driver's catalogue."""
    space = nav_space.load(folder / "space.yaml")
    schema, knobs = load_catalogue(catalogue_folder)
    space.check_catalogue(schema, knobs)
    baseline = yaml.safe_load((folder / space.params_file).read_text())
    space.check_baseline(baseline)
    declared = sorted(set(schema["properties"]) - {*knobs, *nav_space.SCENARIO_PARAMS})
    scenarios = nav_scenarios.load(folder / "scenarios.dev.yaml")
    for scenario in scenarios.scenarios:
        params = scenarios.to_params(scenario, declared=declared)
        try:
            tried = space.grid(space.grid_size())
        except ValueError:  # no steps: a random study
            tried = space.random(0, 8)
        for candidate in tried:
            trial = {**candidate.knobs, **params}
            contract.check_local_params(trial)
            contract.validate_params(schema, trial)
    objective = nav_objective.load(folder / "objective.yaml")
    assert objective.score_names() <= set(SCORE_NAMES)


def test_every_sample_knob_names_one_scalar_of_its_type_in_the_baseline() -> None:
    knobs = catalogue.load(TB3 / "knobs.yaml")
    baseline = yaml.safe_load((TB3 / "config" / "nav2_params.yaml").read_text())
    kinds = {"float": float, "int": int, "bool": bool, "enum": str}
    for name, spec in knobs.knobs.items():
        for path in spec.paths:
            value = yamlpath.get(baseline, path)  # exactly one scalar, or PathError
            assert type(value) is kinds[spec.type], (name, path, value)
            if spec.type == "float":
                assert spec.minimum <= value <= spec.maximum, (name, value)
            if spec.type == "enum":
                assert value in spec.values, (name, value)
    assert len(knobs.knobs) >= 14


def test_the_example_study_fits_the_sample_image(tmp_path: Path) -> None:
    catalogue.write(catalogue.load(TB3 / "knobs.yaml"), tmp_path)
    _check_study_files(EXAMPLES, tmp_path)


@pytest.mark.parametrize("sample", ["tb3", "toy"])
def test_a_dry_run_writes_a_profile_the_runner_accepts_and_files_that_fit(
    sample: str, tmp_path: Path
) -> None:
    out = tmp_path / "sample"
    prepared = setup_sample.setup(sample, out, dry_run=True)
    profile = json.loads((out / "profile.json").read_text())
    parsed = TrialProfile.from_config(profile)
    assert parsed is not None
    assert (parsed.sut_runtime, parsed.driver_runtime) == ("runsc", "runsc")
    assert parsed.capture_installed is False
    assert parsed.limits_ceiling == setup_sample.LIMITS[sample] | {"offline_grace_seconds": 300}
    _check_study_files(out, prepared.catalogue)
    # Nothing was built, so no image is pinned yet, and the next steps say what to run.
    assert prepared.images is None
    assert "docker build" in prepared.commands_text()


def test_the_tb3_profile_is_the_designed_sample_profile(tmp_path: Path) -> None:
    setup_sample.setup("tb3", tmp_path, dry_run=True)
    ceiling = json.loads((tmp_path / "profile.json").read_text())["trials"]["limits_ceiling"]
    assert ceiling["cpus"] == 4
    assert ceiling["memory_bytes"] == 4 * 2**30
    assert ceiling["pids"] == 1024
    assert ceiling["tmpfs_bytes"] == 512 * 2**20
    assert ceiling["wall_seconds"] == 600
    assert ceiling["output_total_bytes"] <= 256 * 2**20


@pytest.mark.parametrize(
    ("sample", "runtime_class", "repeats"),
    [("tb3", "operator", "5"), ("toy", "candidate", None)],
)
def test_the_acceptance_table_decides_runtime_and_repeats(
    tmp_path: Path, sample: str, runtime_class: str, repeats: str | None
) -> None:
    # Design 4.5, applied as measured: TurtleBot3 missed real time under gVisor on amd64 and
    # arm64 (F1: the simulator runs under runc), and its same-seed spread under runc went
    # past 10% (finalist repeats 5). The toy keeps runsc and the default repeats.
    prepared = setup_sample.setup(sample, tmp_path, dry_run=True)
    parsed = TrialProfile.from_config(json.loads((tmp_path / "profile.json").read_text()))
    assert runtime_class_for(parsed) == runtime_class
    assert (parsed.sut_runtime, parsed.driver_runtime) == ("runsc", "runsc")
    assert ("simulator runs under runc" in prepared.next_steps()) == (runtime_class == "operator")
    command = prepared.tune_command().split()
    if repeats is None:
        assert "--repeats" not in command
    else:
        assert command[command.index("--repeats") + 1] == repeats


class FakeDocker:
    """Answers the engine commands ``setup`` runs, and remembers them."""

    def __init__(self, map_folder: Path) -> None:
        self.calls: list[list[str]] = []
        self.map_folder = map_folder

    def __call__(self, *args: str) -> str:
        self.calls.append(list(args))
        if args[:2] == ("image", "inspect"):
            tag = args[2]
            repo = tag.rsplit(":", 1)[0]
            return json.dumps([{"RepoDigests": [f"{repo}@sha256:{'ab' * 32}"], "Config": {}}])
        if args[0] == "create":
            return "cid123\n"
        if args[0] == "cp":
            source, target = args[1], Path(args[2])
            name = source.rsplit("/", 1)[1]
            target.write_bytes((self.map_folder / name).read_bytes())
        return ""


def _map(folder: Path) -> Path:
    folder.mkdir()
    width = height = 80  # 4 m x 4 m of free space with a wall around it
    cells = bytearray([254] * (width * height))
    for i in range(width):
        for j in (0, height - 1):
            cells[j * width + i] = cells[i * width + j] = 0
    (folder / "tb3_sandbox.pgm").write_bytes(b"P5\n80 80\n255\n" + bytes(cells))
    (folder / "tb3_sandbox.yaml").write_text(
        "image: tb3_sandbox.pgm\nresolution: 0.05\norigin: [-2.0, -2.0, 0.0]\n"
        "negate: 0\noccupied_thresh: 0.65\nfree_thresh: 0.196\n"
    )
    return folder


def test_a_full_setup_builds_pushes_pins_and_makes_a_holdout_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BAGEL_NAV_HOLDOUT_DIR", str(tmp_path / "store"))
    docker = FakeDocker(_map(tmp_path / "maps"))
    out = tmp_path / "sample"
    prepared = setup_sample.setup(
        "tb3", out, registry="127.0.0.1:5017", docker=docker, registry_up=lambda _: True
    )
    builds = [c for c in docker.calls if c[0] == "build"]
    pushes = [c for c in docker.calls if c[0] == "push"]
    assert len(builds) == len(pushes) == 2
    driver, sut = prepared.images["driver"], prepared.images["sut"]
    assert driver.startswith("127.0.0.1:5017/bagel-nav/sim-drivers/") and "@sha256:" in driver
    assert sut.startswith("127.0.0.1:5017/bagel-nav/") and "@sha256:" in sut
    profile = TrialProfile.from_config(json.loads((out / "profile.json").read_text()))
    profile.check_images({"driver_image": driver, "software_image": sut})
    assert json.loads((out / "sample.json").read_text())["images"] == prepared.images
    # The map came out of the image the user built, and the held-out routes were drawn on it.
    assert (out / "map" / "tb3_sandbox.yaml").is_file()
    assert prepared.holdout_set is not None
    commitment = json.loads((out / "holdout.commitment.json").read_text())
    assert commitment["set"] == prepared.holdout_set
    # No held-out coordinate is anywhere in the sample folder.
    store = tmp_path / "store" / prepared.holdout_set / "scenarios.yaml"
    held = yaml.safe_load(store.read_text())["scenarios"]
    text = "".join(p.read_text(errors="ignore") for p in out.rglob("*") if p.is_file())
    for scenario in held:
        for x, y, _ in (scenario["start"], *scenario["goals"]):
            for pair in (f"{x}, {y}", f"{x},{y}"):
                assert pair not in text
    command = prepared.tune_command()
    for flag in ("--profile", "--driver-image", "--sut-image", "--catalogue", "--holdout"):
        assert flag in command


def test_setup_refuses_an_unknown_sample(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown sample"):
        setup_sample.setup("rover", tmp_path, dry_run=True)


def test_the_command_line_dry_run_prints_the_root_steps(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    code = nav_cli.main(["setup-sample", "--tb3", "--dir", str(tmp_path), "--dry-run"])
    output = capsys.readouterr().out
    assert code == 0
    assert "mkfs.ext4" in output
    assert "runsc install" in output
    assert "python -m bagel_mcp.nav tune" in output


TIMID = EXAMPLES / "timid_start"


def test_the_timid_start_study_fits_the_sample_image(tmp_path: Path) -> None:
    catalogue.write(catalogue.load(TB3 / "knobs.yaml"), tmp_path)
    _check_study_files(TIMID, tmp_path)


def test_the_timid_baseline_differs_from_the_sample_baseline_only_in_the_knobs_it_slows() -> None:
    sample = yaml.safe_load((TB3 / "config" / "nav2_params.yaml").read_text())
    timid = yaml.safe_load((TIMID / "nav2_params.yaml").read_text())
    space = nav_space.load(TIMID / "space.yaml")

    def leaves(node: object, prefix: str = "") -> dict:
        if not isinstance(node, dict):
            return {prefix.rstrip("."): node}
        found: dict = {}
        for key, child in node.items():
            found.update(leaves(child, f"{prefix}{key}."))
        return found

    before, after = leaves(sample), leaves(timid)
    assert before.keys() == after.keys()
    changed = {path for path in before if before[path] != after[path]}
    searched = {path for knob in space.knobs.values() for path in knob.yaml_paths}
    # Every key the poor start changes is one the study may move back; nothing else drifts.
    assert changed and changed <= searched, changed - searched
    for path in changed:
        assert after[path] < before[path], path  # slower or more timid, never faster


@pytest.mark.parametrize(
    ("study", "baseline"),
    [(None, TB3 / "config" / "nav2_params.yaml"), (TIMID, TIMID / "nav2_params.yaml")],
)
def test_the_image_carries_the_baseline_the_study_starts_from(
    tmp_path: Path, study: Path | None, baseline: Path
) -> None:
    prepared = setup_sample.setup("tb3", tmp_path, dry_run=True, study=study)
    staged = tmp_path / "build" / "sut" / "nav2_params.yaml"
    assert staged.read_bytes() == baseline.read_bytes()
    assert (tmp_path / "nav2_params.yaml").read_bytes() == baseline.read_bytes()
    _check_study_files(tmp_path, prepared.catalogue)


def test_a_study_folder_that_is_missing_a_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "space.yaml").write_text((TIMID / "space.yaml").read_text())
    with pytest.raises(ValueError, match="objective.yaml"):
        setup_sample.setup("tb3", tmp_path / "out", dry_run=True, study=tmp_path)


def test_the_command_line_takes_a_study_folder(tmp_path: Path) -> None:
    code = nav_cli.main(
        ["setup-sample", "--tb3", "--dir", str(tmp_path), "--study", str(TIMID), "--dry-run"]
    )
    assert code == 0
    assert (tmp_path / "nav2_params.yaml").read_bytes() == (TIMID / "nav2_params.yaml").read_bytes()
