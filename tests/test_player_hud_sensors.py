"""Held-out HUD frames. Targets are phase-1 manual readings, not prototype predictions."""

import json
from pathlib import Path
from time import perf_counter_ns

import cv2
import numpy as np
import pytest

from app.player_hud_sensors import (
    AROMA_BAR_ROI, AROMA_ICON_ROI, HEADING_ROI, SPRINT_ICON_ROI, crop_roi, read_aroma,
    read_heading, read_sprint_icon,
)


ROOT = Path(__file__).resolve().parents[1] / "experiments/dead_reckoning_calibration"


def test_blank_invalid_and_no_cone_are_unknown():
    for roi in (None, np.zeros((0, 0, 3), np.uint8), np.zeros((139, 141, 3), np.uint8)):
        assert read_heading(roi) == (None, 0.0)
        assert read_aroma(roi) == (None, None, 0.0)
        assert read_sprint_icon(roi) == (None, 0.0)
    assert read_sprint_icon(np.full((40, 44, 3), (65,175,215), np.uint8)) == (None, 0.0)
    marker = np.zeros((139, 141, 3), np.uint8)
    cv2.circle(marker, (70, 41), 4, (0, 210, 245), -1)
    assert read_heading(marker)[0] is None


def test_synthetic_north_and_ambiguous_gold():
    roi = np.zeros((139, 141, 3), np.uint8)
    cv2.ellipse(roi, (70, 69), (60, 60), 0, 236, 304, (90, 90, 90), -1)
    cv2.circle(roi, (70, 42), 4, (0, 210, 245), -1)
    heading, confidence = read_heading(roi)
    assert heading is not None and abs((heading + 180) % 360 - 180) <= 3 and confidence > 0.4
    cv2.circle(roi, (70, 96), 4, (0, 210, 245), -1)
    assert read_heading(roi)[0] is None


def sample(group, frame, bounds):
    path = ROOT / "formal" / group / (frame + ".jpg")
    if not path.is_file():
        pytest.skip(f"optional phase-1 sample unavailable: {group}/{frame}")
    image = cv2.imread(str(path))
    assert image is not None
    return crop_roi(image, bounds).copy()


def latency(reader, images, repeats):
    # Predecoded, pre-cropped samples. Report jitter separately from central tendency.
    times = []
    for im in images:
        reader(im)
        for _ in range(repeats):
            start = perf_counter_ns()
            reader(im)
            times.append((perf_counter_ns() - start) / 1e6)
    p50, p95, maximum = np.percentile(times, [50, 95, 100])
    print(f"{reader.__name__}: n={len(times)} p50/p95/max={p50:.3f}/{p95:.3f}/{maximum:.3f} ms")


def test_real_heading_pairs_and_latency():
    truth = (115, 130, 145, 165, 180, 180, 195, 215, 230, 250, 265, 280, 295, 315)
    images = [sample("heading", f"hud{i:02}", HEADING_ROI) for i in range(len(truth))]
    errors = []
    for im, target in zip(images, truth):
        heading, confidence = read_heading(im)
        assert heading is not None and confidence > 0
        errors.append(abs((heading - target + 180) % 360 - 180))
    assert np.mean(errors) <= 3.5
    print(f"heading MAE={np.mean(errors):.3f} degrees")
    assert read_heading(cv2.GaussianBlur(images[0], (17, 17), 4))[0] is None
    latency(read_heading, images, 15)


def test_shifted_real_icon_keeps_its_direction():
    truth = (115, 130, 145, 165, 180, 180, 195, 215, 230, 250, 265, 280, 295, 315)
    for index, target in enumerate(truth):
        im = sample("heading", f"hud{index:02}", HEADING_ROI)
        height, width = im.shape[:2]
        shift = np.float32([[1, 0, 6], [0, 1, -5]])
        moved = cv2.warpAffine(im, shift, (width, height))
        heading, _ = read_heading(moved)
        assert heading is not None
        assert abs((heading - target + 180) % 360 - 180) <= 6


def test_real_aroma_holdout_and_latency():
    path = ROOT / "calibration_params.json"
    if not path.is_file():
        pytest.skip("optional phase-1 labels unavailable")
    rows = json.loads(path.read_text(encoding="utf-8"))["aroma"]["tests"]
    assert len(rows) == 147
    images = []
    for row in rows:
        roi = sample(row["group"], row["frame"], AROMA_BAR_ROI)
        images.append(roi)
        active, stacks, confidence = read_aroma(roi)
        target = row["target"]
        assert (active, stacks) == (target is not None, target or 0), row
        assert confidence > 0
    latency(read_aroma, images, 3)


def test_aroma_resizing_and_unreadable_digits():
    roi = sample("hall_aroma", "04_moving0_000", AROMA_BAR_ROI)
    slot = sample("hall_aroma", "04_moving0_000", AROMA_ICON_ROI)
    assert read_aroma(slot)[:2] == (True, 100)
    for scale in (0.75, 1.5, 2):
        assert read_aroma(cv2.resize(roi, None, fx=scale, fy=scale))[:2] == (True, 100)
    assert read_aroma(cv2.GaussianBlur(roi, (17, 17), 4))[0] is None
    roi[30:45, 65:90] = 0
    assert read_aroma(roi)[:2] == (True, None)


def test_real_sprint_icons_and_latency():
    # Visual labels from hall_off's chronological contact sheet. Some first
    # frames retain the previous gait, including the start of the reverse legs.
    labels = {
        "00":"000", "01":"000", "02":"000000", "03":"000000",
        "04":"000000000", "05":"000000000", "06":"111", "07":"100",
        "08":"011111", "09":"100000", "10":"011111111", "11":"100000000",
        "13":"000", "14":"000", "15":"000",
    }
    images = []
    for leg, sequence in labels.items():
        for i, state in enumerate(sequence):
            if (leg, i) == ("00", 1):
                continue  # Shape template frame.
            roi = sample("hall_off", f"{leg}_moving0_{i:03}", SPRINT_ICON_ROI)
            value, confidence = read_sprint_icon(roi)
            assert value is (state == "1") and confidence > 0, (leg, i)
            images.append(roi)
            if leg in ("00","06") and i == 2:
                for factor in (0.75, 1.5, 2):
                    resized = cv2.resize(roi, None, fx=factor, fy=factor)
                    assert read_sprint_icon(resized)[0] is value
                assert read_sprint_icon(cv2.GaussianBlur(roi,(17,17),4))[0] is None
    exhausted = sample("hall_stamina_near_empty","late_forward_000",SPRINT_ICON_ROI)
    assert read_sprint_icon(exhausted)[0] is True
    latency(read_sprint_icon, images + [exhausted], 10)
