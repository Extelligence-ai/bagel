"""The example dataset converters write the documented MCAP encoding (tiny synthetic inputs)."""

import importlib.util
import pathlib

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from mcap.reader import make_reader  # noqa: E402

from bagel_mcp.tactile.logs import McapLog  # noqa: E402

EXAMPLES = pathlib.Path("examples/tactile")
pytestmark = pytest.mark.skipif(not EXAMPLES.exists(), reason="examples/ is repo-only")


def _load(name: str) -> object:
    spec = importlib.util.spec_from_file_location(name, EXAMPLES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _uncompressed(path: pathlib.Path) -> bool:
    with open(path, "rb") as stream:
        reader = make_reader(stream)
        stats = reader.get_summary().chunk_indexes
        return all(chunk.compression == "" for chunk in stats)


def test_ycb_slide_converter(tmp_path: pathlib.Path) -> None:
    ycb = _load("convert_ycb_slide")
    frames = tmp_path / "dataset_0" / "frames"
    frames.mkdir(parents=True)
    rng = np.random.default_rng(0)
    for i in (0, 1, 2, 10):  # numeric, not lexicographic, order
        cv2.imwrite(str(frames / f"frame_{i:07d}.jpg"), rng.integers(0, 255, (32, 24, 3), np.uint8))
    out = tmp_path / "ycb.mcap"
    assert ycb.convert(tmp_path / "dataset_0", out, sim=False, start_ns=1_000) == 4
    decoded = list(McapLog([out]).iter_frames([ycb.TOPIC]))
    assert [f.timestamp_ns for f in decoded] == [1_000 + round(i * 1e9 / 30) for i in range(4)]
    assert (decoded[0].width, decoded[0].height, decoded[0].encoding) == (24, 32, "rgb8")
    assert _uncompressed(out)


def test_touch_and_go_converter(tmp_path: pathlib.Path) -> None:
    tag = _load("convert_touch_and_go")
    trial = tmp_path / "20220101_000000"
    trial.mkdir()
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    for name, n in (("video.mp4", 6), ("gelsight.mp4", 5)):
        writer = cv2.VideoWriter(str(trial / name), fourcc, 30.0, (64, 48))
        for i in range(n):
            writer.write(np.full((48, 64, 3), 20 * i, np.uint8))
        writer.release()
    stamps = 1_650_000_000.0 + np.arange(7) / 29.0
    np.save(trial / "time2.npy", stamps)
    out = tmp_path / "tag.mcap"
    assert tag.convert(trial, out) == 5  # min(frames in the two videos)
    capped = tmp_path / "capped.mcap"
    assert tag.convert(trial, capped, max_frames=3) == 3
    decoded = list(McapLog([out]).iter_frames([tag.TOPIC]))
    assert [f.timestamp_ns for f in decoded] == [round(s * 1e9) for s in stamps[:5]]
    assert (decoded[0].width, decoded[0].height) == (64, 48)
    assert _uncompressed(out)
