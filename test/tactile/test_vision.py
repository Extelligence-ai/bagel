"""Contact and slip measurement on rendered (synthetic) gel frames."""

import numpy as np
import pytest

pytest.importorskip("cv2")

from bagel_mcp.tactile.calibration import calibrate
from bagel_mcp.tactile.config import TactileConfig
from bagel_mcp.tactile.images import raw_to_gray
from bagel_mcp.tactile.vision import VisionDetector, preprocess
from test.tactile import synthetic

W, H = 64, 48
SECOND = 1_000_000_000


def _gray(rgb: np.ndarray) -> np.ndarray:
    return raw_to_gray("rgb8", H, W, W * 3, rgb.tobytes())


def _detector(rng: np.random.Generator) -> VisionDetector:
    config = TactileConfig.load().model("digit")
    idle = [_gray(synthetic.render(0.0, synthetic.DIGIT_PHASE, W, H, rng)) for _ in range(30)]
    cal = calibrate(
        np.stack([preprocess(f, config) for f in idle]),
        sensor_id="D1",
        sensor_model="digit",
        sensor_kind="vision",
        method="median_first_n",
        n_reference_frames=30,
        sigma_floor=config.calibration.sigma_floor,
    )
    return VisionDetector(config, cal)


def test_idle_frames_score_zero_and_never_enter_contact() -> None:
    rng = np.random.default_rng(3)
    detector = _detector(rng)
    for i in range(60):
        frame = _gray(synthetic.render(0.0, synthetic.DIGIT_PHASE, W, H, rng))
        m = detector.update(frame, round(i * SECOND / 30))
        assert not m.contact_state
        assert m.contact_score < 0.005
        assert m.flow_mag_mean is None and not m.slip_flag


def test_press_hold_slide_release() -> None:
    rng = np.random.default_rng(4)
    detector = _detector(rng)
    phase = synthetic.DIGIT_PHASE
    measures = {}
    for i in range(int(5.0 * 30)):
        t = i / 30
        measures[t] = detector.update(
            _gray(synthetic.render(t, phase, W, H, rng)), round(t * SECOND)
        )
    hold = [m for t, m in measures.items() if phase.hold + 0.1 < t < phase.slide]
    slide = [m for t, m in measures.items() if phase.slide + 0.1 < t < phase.slide_end]
    after = [m for t, m in measures.items() if t > phase.lifted + 0.2]
    assert all(m.contact_state for m in hold + slide)
    assert all(m.contact_area_px > 0 and m.centroid_x is not None for m in hold)
    assert not any(m.slip_flag for m in hold)
    assert all(m.slip_flag for m in slide)
    assert all(m.shear_x > 0 for m in slide)  # the contact slides toward +x
    assert not any(m.contact_state for m in after)


def test_frame_size_must_match_the_calibration() -> None:
    detector = _detector(np.random.default_rng(5))
    with pytest.raises(ValueError, match="recalibrate"):
        detector.update(np.zeros((H + 2, W), np.uint8))


def test_raw_encodings_decode_to_the_same_gray() -> None:
    rgb = synthetic.render(0.0, synthetic.DIGIT_PHASE, W, H, np.random.default_rng(6))
    bgr = rgb[:, :, ::-1].copy()
    a = raw_to_gray("rgb8", H, W, W * 3, rgb.tobytes())
    b = raw_to_gray("bgr8", H, W, W * 3, bgr.tobytes())
    np.testing.assert_array_equal(a, b)
    padded = np.zeros((H, W * 3 + 4), np.uint8)  # step larger than width * channels
    padded[:, : W * 3] = rgb.reshape(H, -1)
    np.testing.assert_array_equal(raw_to_gray("rgb8", H, W, W * 3 + 4, padded.tobytes()), a)
