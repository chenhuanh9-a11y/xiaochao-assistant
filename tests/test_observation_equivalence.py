"""Reference comparisons for the byte-preserving observation fast paths."""
from pathlib import Path
import sys

import cv2
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from map_observation import _translation_canvas, map_reuse_evidence, structure_current_map_evidence
from nightmare_candidate import map_color_mask
from season_optional_room import _channel_extrema, _edge_runs
from single_map_structure import regional_observed_edges, _regional_observed_edges_patch


@pytest.mark.parametrize("bounds", [
    (0, 0, 91, 77), (30, 0, 110, 47), (0, 66, 51, 120),
    (130, 34, 191, 120), (20, 18, 127, 109), (0, 0, 191, 120), (0, 1, 12, 14),
])
def test_full_resolution_and_resized_masks_match_previous_canvas(bounds):
    frame = np.random.default_rng(35).integers(0, 256, (120, 191, 3), dtype=np.uint8)
    x, y, right, bottom = bounds
    patch = frame[y:bottom, x:right]
    patch[:, :22] = 121
    raw = map_color_mask(patch, live=True)
    visible = (patch, bounds, dict(center=(0, 0), width=right-x, height=bottom-y, area=int(raw.sum())))
    result = structure_current_map_evidence(frame, visible_override=visible)
    reused = map_reuse_evidence(frame, maximum_width=76, visible_override=visible)
    if raw.sum() < 300:
        assert result is None and reused["translationMask"] is None
        return
    canvas = np.zeros(frame.shape[:2], np.uint8)
    canvas[y:bottom, x:right] = raw
    expected = cv2.dilate(canvas, np.ones((3, 3), np.uint8))
    np.testing.assert_array_equal(result["query"], expected, strict=True)
    assert result["observationBounds"] == bounds
    small, scale = reused["translationMask"]
    resized = cv2.resize(expected, (76, round(120*scale)), interpolation=cv2.INTER_AREA)
    np.testing.assert_array_equal(small, (resized > .22).astype(np.float32), strict=True)


def test_mask_area_floor_and_client_edge_clipping():
    mask = np.ones((15, 20), np.uint8)
    assert _translation_canvas((14, 19, 3), mask, (0, 0, 20, 15)).all()
    mask[0, 0] = 0
    assert _translation_canvas((14, 19, 3), mask, (0, 0, 20, 15)) is None


@pytest.mark.parametrize("turn", range(4))
def test_optional_room_runs_keep_column_order_and_endpoints(turn):
    rng = np.random.default_rng(17)
    for h, w in ((0, 0), (3, 31), (13, 64), (129, 66), (127, 201)):
        edge = np.rot90(rng.random((h, w)) < .48, turn)
        for pad in (3, 5):
            band = edge[pad:edge.shape[0]-pad]
            expected = []
            for col in np.flatnonzero(band.any(axis=0)):
                steps = np.diff(np.pad(band[:, col].astype(np.int8), (1, 1)))
                expected.append((col, (np.flatnonzero(steps) + pad).reshape(-1, 2).tolist()))
            assert [(x, spans.tolist()) for x, spans in _edge_runs(edge, pad)] == expected


@pytest.mark.parametrize("turn", range(4))
def test_integer_channels_and_regional_halo_preserve_measurements(turn):
    original = np.random.default_rng(28).integers(0, 256, (118, 184, 3), dtype=np.uint8)
    frame = np.rot90(original[::2, ::2], turn)
    before = frame.copy()
    high, low = _channel_extrema(frame)
    np.testing.assert_array_equal(high, frame.max(axis=2), strict=True)
    np.testing.assert_array_equal(low, frame.min(axis=2), strict=True)
    query = np.zeros(frame.shape[:2], np.uint8)
    for bounds in (None, (0, 0, 3, 3), (19, 5, 27, 52), (35, 40, 93, 93)):
        if bounds:
            x, y, r, b = bounds
            query[y:b, x:r] = 1
        edge = cv2.morphologyEx(query, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0
        expected = np.zeros_like(edge)
        yy, xx = np.nonzero(edge)
        if len(xx):
            roi = np.s_[max(0, yy.min()-5):yy.max()+6, max(0, xx.min()-5):xx.max()+6]
            expected[roi] = _regional_observed_edges_patch(frame[roi], query[roi]) & edge[roi]
        np.testing.assert_array_equal(regional_observed_edges(frame, query), expected, strict=True)
    np.testing.assert_array_equal(frame, before, strict=True)
