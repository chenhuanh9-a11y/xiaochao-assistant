import unittest
import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.player_motion_sensors import (
    ContactState,
    FlowObservation,
    StaminaDebouncer,
    StaminaObservation,
    StaminaState,
    WallContactDetector,
    analyze_stamina_roi,
    estimate_local_flow,
)


def stamina_roi(*, red: bool, fill: bool) -> np.ndarray:
    roi = np.zeros((137, 47, 3), dtype=np.uint8)
    if red:
        roi[24:116, 9:15] = (0, 0, 220)
    if fill:
        roi[32:105, 17:22] = (225, 225, 225)
    return roi


def textured_roi(seed: int = 17) -> np.ndarray:
    rng = np.random.default_rng(seed)
    image = np.zeros((120, 160), dtype=np.uint8)
    for _ in range(65):
        x, y = rng.integers(8, 152), rng.integers(8, 112)
        cv2.circle(image, (int(x), int(y)), 2, int(rng.integers(100, 256)), -1)
    return image


class StaminaSensorTests(unittest.TestCase):
    def test_classifies_red_arc_and_near_empty_fill(self):
        normal = analyze_stamina_roi(stamina_roi(red=False, fill=True))
        low = analyze_stamina_roi(stamina_roi(red=True, fill=True))
        near_empty = analyze_stamina_roi(stamina_roi(red=True, fill=False))
        self.assertEqual(normal.state, StaminaState.NORMAL)
        self.assertEqual(low.state, StaminaState.LOW)
        self.assertEqual(near_empty.state, StaminaState.NEAR_EMPTY)

    def test_invalid_or_borderline_roi_is_unknown(self):
        self.assertEqual(analyze_stamina_roi(np.zeros((8, 8, 3), np.uint8)).state,
                         StaminaState.UNKNOWN)
        borderline = np.zeros((137, 47, 3), np.uint8)
        borderline[50, 20] = (0, 0, 220)
        self.assertEqual(analyze_stamina_roi(borderline).state, StaminaState.UNKNOWN)

    def test_debouncer_rejects_single_frame_and_times_out_unknown(self):
        debounce = StaminaDebouncer(confirmations=3)
        self.assertEqual(debounce.update(StaminaState.NORMAL), StaminaState.UNKNOWN)
        debounce.update(StaminaState.NORMAL)
        self.assertEqual(debounce.update(StaminaState.NORMAL), StaminaState.NORMAL)
        debounce.update(StaminaState.UNKNOWN)
        debounce.update(StaminaState.UNKNOWN)
        self.assertEqual(debounce.update(StaminaState.UNKNOWN), StaminaState.UNKNOWN)


class LocalFlowTests(unittest.TestCase):
    def test_static_texture_produces_zero_flow_and_wall_after_continuity(self):
        frame = textured_roi()
        detector = WallContactDetector()
        result = None
        for _ in range(4):
            result = detector.update(frame, frame.copy(), 0.17,
                                     movement_input=True, view_stable=True)
        self.assertEqual(result.state, ContactState.WALL)
        self.assertIsNotNone(result.flow.speed_px_s)
        self.assertLessEqual(result.flow.speed_px_s, 0.35)

    def test_low_feature_count_and_unstable_view_remain_unknown(self):
        blank = np.zeros((120, 160), np.uint8)
        self.assertFalse(estimate_local_flow(blank, blank, 0.17).known)
        detector = WallContactDetector()
        result = detector.update(blank, blank, 0.17,
                                 movement_input=True, view_stable=False)
        self.assertEqual(result.state, ContactState.UNKNOWN)

    def test_motion_resets_wall_streak(self):
        base = textured_roi()
        shifted = np.roll(base, 3, axis=1)
        detector = WallContactDetector(stationary_threshold_px_s=0.1)
        for _ in range(2):
            detector.update(base, base.copy(), 0.17,
                            movement_input=True, view_stable=True)
        moved = detector.update(base, shifted, 0.17,
                                movement_input=True, view_stable=True)
        self.assertEqual(moved.state, ContactState.MOVING)
        self.assertEqual(detector._low_intervals, 0)


FORMAL = Path(__file__).resolve().parents[1] / "experiments/dead_reckoning_calibration/formal"


@pytest.mark.parametrize(("name", "expected"), [
    ("hall_stamina/shuttle14_001", StaminaState.NORMAL),
    ("hall_stamina/shuttle14_002", StaminaState.LOW),
    ("hall_stamina_near_empty/late_forward_000", StaminaState.NEAR_EMPTY),
])
def test_real_stamina_frames(name, expected):
    path = FORMAL / (name + ".jpg")
    if not path.is_file():
        pytest.skip("phase 1 stamina frame unavailable")
    assert analyze_stamina_roi(cv2.imread(str(path))[450:587, 684:731]).state == expected


@pytest.mark.parametrize(("group", "wall"), [("wall_a", True), ("clear_reverse", False)])
def test_real_flow_sequence(group, wall):
    folder = FORMAL / group
    frames = sorted(folder.glob("motion*.jpg"))
    if not frames or not (folder / "timing.json").is_file():
        pytest.skip("phase 1 motion sequence unavailable")
    times = dict(json.loads((folder / "timing.json").read_text())["events"])
    detector = WallContactDetector()
    states = []
    previous = None
    for frame in frames:
        current = cv2.imread(str(frame), cv2.IMREAD_GRAYSCALE)[115:336, 55:285]
        if previous is not None:
            result = detector.update(previous, current, times[frame.stem]-last_time,
                                     movement_input=True, view_stable=True)
            states.append(result.state)
        previous, last_time = current, times[frame.stem]
    assert (ContactState.WALL in states) == wall
    assert states[-1] == (ContactState.WALL if wall else ContactState.MOVING)


if __name__ == "__main__":
    unittest.main()
