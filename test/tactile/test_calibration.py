"""Baseline computation and per-sensor_id storage, on synthetic frames."""

import pathlib

import numpy as np
import pytest

from bagel_mcp.tactile.calibration import (
    CalibrationStore,
    baseline,
    calibrate,
    ema_update,
    lowest_variance_window,
)


def test_baseline_median_std_and_floor() -> None:
    rng = np.random.default_rng(0)
    frames = 100 + rng.normal(0, 3.0, size=(200, 8, 10))
    frames[:, 0, 0] = 50  # a perfectly still pixel
    reference, sigma, global_sigma = baseline(frames, sigma_floor=1.0)
    assert reference.shape == sigma.shape == (8, 10)
    assert abs(float(np.median(reference)) - 100) < 1.0
    assert sigma[0, 0] == 1.0  # clamped up to the floor
    assert 2.5 < global_sigma < 3.5


def test_lowest_variance_window_skips_a_contact_at_stream_start() -> None:
    rng = np.random.default_rng(1)
    frames = 100 + rng.normal(0, 1.0, size=(90, 6, 6))
    frames[:40] += rng.normal(0, 25.0, size=(40, 6, 6))  # stream starts mid-contact
    start = lowest_variance_window(frames, 30)
    assert start >= 40


def test_lowest_variance_window_short_stream_uses_everything() -> None:
    assert lowest_variance_window(np.zeros((10, 4, 4)), 30) == 0


def test_median_first_n_uses_the_first_frames() -> None:
    frames = np.concatenate([np.full((30, 4, 4), 10.0), np.full((30, 4, 4), 200.0)])
    cal = calibrate(
        frames,
        sensor_id="u",
        sensor_model="digit",
        sensor_kind="vision",
        method="median_first_n",
        n_reference_frames=30,
        sigma_floor=0.5,
    )
    assert float(cal.reference.mean()) == 10.0
    assert cal.n_reference_frames == 30


def test_taxel_shaped_baseline_round_trips_without_an_image(tmp_path: pathlib.Path) -> None:
    rng = np.random.default_rng(2)
    taxels = rng.normal(0, 0.1, size=(50, 16, 3))  # e.g. 16 taxels x 3 force axes
    cal = calibrate(
        taxels,
        sensor_id="xela/unit 7",
        sensor_model="future_taxel",
        sensor_kind="taxel",
        method="median_first_n",
        n_reference_frames=30,
        sigma_floor=0.0,
    )
    store = CalibrationStore(tmp_path)
    saved = store.save(cal)
    assert saved.reference_frame_path is None
    loaded = store.load("xela/unit 7")
    assert loaded is not None
    np.testing.assert_array_equal(loaded.reference, cal.reference)
    np.testing.assert_array_equal(loaded.noise_sigma, cal.noise_sigma)
    assert loaded.sensor_kind == "taxel"
    assert store.load("someone_else") is None


def test_vision_calibration_writes_a_png(tmp_path: pathlib.Path) -> None:
    pytest.importorskip("cv2")
    frames = np.full((30, 12, 16), 120.0)
    cal = calibrate(
        frames,
        sensor_id="D1",
        sensor_model="digit",
        sensor_kind="vision",
        method="median_first_n",
        n_reference_frames=30,
        sigma_floor=2.0,
    )
    saved = CalibrationStore(tmp_path).save(cal)
    assert saved.reference_frame_path and saved.reference_frame_path.endswith("reference.png")
    assert saved.noise_sigma_path.endswith(".npy")


def test_sanitized_id_collision_is_not_reused(tmp_path: pathlib.Path) -> None:
    store = CalibrationStore(tmp_path)
    cal = calibrate(
        np.zeros((5, 3)), sensor_id="a/b", sensor_model="m", sensor_kind="taxel",
        method="median_first_n", n_reference_frames=5, sigma_floor=0.0,
    )  # fmt: skip
    store.save(cal)
    assert store.load("a_b") is None  # same directory name, different unit


def test_ema_update() -> None:
    out = ema_update(np.zeros((2, 2), np.float32), np.full((2, 2), 100.0), alpha=0.01)
    assert np.allclose(out, 1.0)


def test_store_directories_are_distinct_and_inside_the_root(tmp_path: pathlib.Path) -> None:
    store = CalibrationStore(tmp_path)
    ids = ["a/b", "a_b", "..", ".", "/etc/passwd", "D20001"]
    dirs = [store.directory(i) for i in ids]
    assert len(set(dirs)) == len(ids)
    for d in dirs:
        assert d.parent == tmp_path
        assert d.name not in ("..", ".")


def test_load_waits_out_a_concurrent_save_instead_of_seeing_the_gap(
    tmp_path: pathlib.Path,
) -> None:
    """save() briefly removes the unit's directory; load() must not report "none" then."""
    import threading

    store = CalibrationStore(tmp_path)
    cal = calibrate(
        np.zeros((5, 3)), sensor_id="gap", sensor_model="m", sensor_kind="taxel",
        method="median_first_n", n_reference_frames=5, sigma_floor=0.0,
    )  # fmt: skip
    store.save(cal)
    final = store.directory("gap")
    retired = final.with_name(final.name + ".retired")
    result: list = []
    with store._lock("gap"):  # a save in progress, inside its swap window
        final.rename(retired)
        reader = threading.Thread(target=lambda: result.append(store.load("gap")))
        reader.start()
        reader.join(timeout=0.5)
        assert reader.is_alive(), "load must wait for the lock, not check outside it"
        retired.rename(final)
    reader.join(timeout=5)
    assert result and result[0] is not None and result[0].sensor_id == "gap"


@pytest.mark.parametrize("dir_fd", [True, False])
def test_unlocked_read_never_mixes_generations(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, dir_fd: bool
) -> None:
    """A save that lands between the dry run's file reads must not mix old and new."""
    import os

    from bagel_mcp.tactile import calibration as calibration_module

    if not dir_fd:
        monkeypatch.setattr(os, "supports_dir_fd", set())
    store = CalibrationStore(tmp_path)

    def generation(value: float, created: int) -> object:
        cal = calibrate(
            np.full((5, 4), value), sensor_id="g", sensor_model="m", sensor_kind="taxel",
            method="median_first_n", n_reference_frames=5, sigma_floor=value,
        )  # fmt: skip
        cal.created_at_ns = created
        return cal

    store.save(generation(1.0, 1))
    real_load = np.load
    swapped: list[bool] = []

    def load_and_swap(*args: object, **kwargs: object) -> object:
        array = real_load(*args, **kwargs)
        if not swapped:  # after the first array is read, another run saves gen 2
            swapped.append(True)
            store.save(generation(2.0, 2))
        return array

    monkeypatch.setattr(calibration_module.np, "load", load_and_swap)
    cal = store.read("g")
    assert swapped and cal is not None
    assert cal.created_at_ns == 2  # retried onto the new generation, consistently
    assert float(cal.reference.mean()) == 2.0
    assert float(cal.noise_sigma.mean()) == 2.0


def test_unlocked_read_of_nothing_stored_is_none(tmp_path: pathlib.Path) -> None:
    assert CalibrationStore(tmp_path).read("absent") is None
    assert not tmp_path.joinpath("absent").exists()


def test_calibration_records_its_window_start(tmp_path: pathlib.Path) -> None:
    rng = np.random.default_rng(3)
    frames = 100 + rng.normal(0, 1.0, size=(90, 6, 6))
    frames[:40] += rng.normal(0, 25.0, size=(40, 6, 6))
    cal = calibrate(
        frames, sensor_id="w", sensor_model="digit", sensor_kind="taxel",
        method="lowest_variance_window", n_reference_frames=30, sigma_floor=0.0,
    )  # fmt: skip
    assert cal.window_start_index is not None and cal.window_start_index >= 40
    store = CalibrationStore(tmp_path)
    store.save(cal)
    assert store.load("w").window_start_index == cal.window_start_index


def test_lowest_variance_window_tolerance_prefers_the_earliest_still_window() -> None:
    """Two noise-only stretches at different levels: with a tolerance the first wins."""
    from bagel_mcp.tactile.calibration import lowest_variance_window

    rng = np.random.default_rng(0)
    idle = 100.0 + rng.normal(0.0, 2.0, (100, 48))  # 16 taxels x 3 axes
    ramp = np.linspace(100.0, 700.0, 30)[:, None] + rng.normal(0.0, 2.0, (30, 48))
    hold = 700.0 + rng.normal(0.0, 1.9, (100, 48))  # a hair stiller than the idle start
    frames = np.vstack([idle, ramp, hold])
    # Seed 0 makes the hold's least-variance window a hair stiller than any idle one.
    assert lowest_variance_window(frames, 50) >= 130  # without one: the hold
    assert lowest_variance_window(frames, 50, tolerance=0.5) <= 50  # the idle start


def test_lowest_variance_window_constant_float_frames() -> None:
    """Running sums can leave variance a hair below 0; the tolerance must still match."""
    from bagel_mcp.tactile.calibration import lowest_variance_window

    frames = np.full((500, 16, 3), 1000.1, dtype=np.float32)
    assert lowest_variance_window(frames, 50, tolerance=0.5) == 0
