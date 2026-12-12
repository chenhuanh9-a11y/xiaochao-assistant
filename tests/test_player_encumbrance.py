"""Load glyph, merged client capture, debounce and movement integration."""
import os
from pathlib import Path
import sys
from timeit import repeat
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import client_region_capture as capture
from player_dead_reckoning import PlayerContext, ReckoningConfig
from player_hud_sensors import ENCUMBRANCE_ICON_ROI, HEADING_ROI, crop_roi, read_encumbrance_icon
from player_live_tracker import NativeSampler, TrackingSession


def icon(category):
    tile = np.full((50, 44, 3), 56, np.uint8)
    tile[::3] = 60
    if category == "light":
        return tile
    colour = {"medium": (135, 204, 221), "heavy": (50, 151, 235),
              "overloaded": (87, 85, 224)}[category]
    if category == "overloaded":
        cv2.ellipse(tile, (25, 23), (9, 9), -30, 0, 360, colour, -1)
        cv2.circle(tile, (34, 18), 4, colour, -1)
        cv2.circle(tile, (19, 21), 5, colour, -1)
    else:
        cv2.ellipse(tile, (23, 23), (7, 8), 12, 0, 360, colour, -1)
        cv2.circle(tile, (27, 13), 3, colour, -1)
        cv2.line(tile, (27, 15), (25, 19), colour, 3)
    return tile


@pytest.mark.parametrize("category", ["light", "medium", "heavy", "overloaded"])
def test_synthetic_load_glyphs_at_client_scales(category):
    for scale in (.8, 1., 2.5):
        tile = cv2.resize(icon(category), None, fx=scale, fy=scale)
        assert read_encumbrance_icon(tile)[0] == category


def test_invalid_and_warm_scenery():
    for bad in (None, np.zeros((50, 44, 3), np.uint8),
                np.full((50, 44, 3), (15, 30, 60), np.uint8), np.array([1])):
        assert read_encumbrance_icon(bad) == (None, 0.)
    tile = icon("light")
    # A bright rectangular patch, a vertical arc and coloured clothing.
    for a, b in [((17, 13), (32, 34)), ((29, 5), (31, 43)), ((0, 6), (32, 41))]:
        scene = cv2.rectangle(tile.copy(), a, b, (135, 204, 221), -1)
        assert read_encumbrance_icon(scene)[0] == "light"


def test_recorded_load_glyphs_and_latency():
    files = [("media_1796824750727_e3d86b83.jpg", "medium"),
             ("media_1796824778600_5ac7f123.jpg", "heavy"),
             ("media_1796824860902_32bbcf53.jpg", "overloaded")]
    directory = os.getenv("XINGTU_LOAD_SAMPLE_DIR")
    if not directory:
        uploads = Path.home() / ".gemini/antigravity/brain"
        sample = next(uploads.glob("*/.user_uploaded/" + files[0][0]), None)
        if sample is None:
            pytest.skip("optional private load captures unavailable")
        directory = sample.parent
    for name, expected in files:
        frame = cv2.imread(str(Path(directory) / name))
        assert frame is not None, name
        tile = crop_roi(frame, ENCUMBRANCE_ICON_ROI)
        found, score = read_encumbrance_icon(tile)
        assert found == expected and score > .7
        ms = np.median(repeat(lambda: read_encumbrance_icon(tile), number=200, repeat=5)) * 5
        print(f"{expected}: score={score:.3f}, {ms:.3f} ms/frame")
        assert ms < .5


def test_recorded_light_hud_frames():
    root = ROOT / "experiments/dead_reckoning_calibration"
    frames = [p for p in root.rglob("*.jpg")
              if any(label in p.stem.lower() for label in ("moving", "hud", "forward", "base_0"))]
    if not frames:
        pytest.skip("optional phase-one HUD frames unavailable")
    for p in frames:
        assert read_encumbrance_icon(crop_roi(cv2.imread(str(p)), ENCUMBRANCE_ICON_ROI))[0] == "light", p
    print(f"{len(frames)} light HUD frames")


def test_four_captures_drive_confirmed_load_speed_and_reset(monkeypatch):
    frame = np.full((576, 1024, 3), 60, np.uint8)
    heading = np.zeros((139, 141, 3), np.uint8)
    cv2.ellipse(heading, (70, 69), (60, 60), 0, 236, 304, (90, 90, 90), -1)
    cv2.circle(heading, (70, 42), 4, (0, 210, 245), -1)
    heading_roi = crop_roi(frame, HEADING_ROI)
    heading_roi[:] = cv2.resize(heading, heading_roi.shape[1::-1])
    ctx = capture.ClientCaptureContext((1024,576), (0,0,1024,576), 96)
    boxes = []
    def grab(hwnd, box, *, expected_context):
        assert expected_context == ctx
        boxes.append(box)
        l, t, r, b = box
        return SimpleNamespace(frame_bgr=frame[t:b, l:r])
    monkeypatch.setattr(capture, "client_capture_context", lambda hwnd: ctx)
    monkeypatch.setattr(capture, "capture_client_region", grab)
    sampler = NativeSampler()
    monkeypatch.setattr(sampler, "foreground", lambda hwnd: True)
    monkeypatch.setattr(sampler, "keys", lambda: {"W"})
    session = TrackingSession(PlayerContext("difficult","map","1","test",1), sampler,
                              ReckoningConfig(cell_px=60))
    session.anchor((250,250), None, 0, (0.,0.))
    def tick(now):
        return session.tick(1, now, lambda: False)[0][1]
    previous = 1.
    for i, (category, multiplier) in enumerate(zip(
            ("light", "medium", "heavy", "overloaded"), (1., .955, .865, .745))):
        now = i * .3
        crop_roi(frame, ENCUMBRANCE_ICON_ROI)[:] = icon(category)
        tick(now)
        assert session.engine.ground_speed() == pytest.approx(25 * previous)
        y = tick(now + .11)
        assert session.engine.ground_speed() == pytest.approx(25 * multiplier)
        angle = np.deg2rad(session.engine.heading_deg)
        assert y - tick(now + .16) == pytest.approx(.05 * 25 * multiplier * np.cos(angle))
        previous = multiplier
    # The four intermediate polls must acquire only the heading crop.
    heading_box = tuple(round(n*s) for n, s in zip(HEADING_ROI, (1024,576,1024,576)))
    assert boxes[8::9] == [heading_box] * 4
    full = [box for box in boxes if box != heading_box]
    assert len(full) == 8 * 4 and len(set(full)) == 4
    crop_roi(frame, ENCUMBRANCE_ICON_ROI)[:] = 0
    tick(1.2)
    assert session.engine.ground_speed() == pytest.approx(25 * .745)
    tick(1.8)
    assert session.engine.ground_speed() == 25
    crop_roi(frame, ENCUMBRANCE_ICON_ROI)[:] = icon("heavy")
    tick(2.)
    tick(2.11)
    assert session.engine.ground_speed() == pytest.approx(25 * .865)
    session.anchor((240,240), None, 2.2)
    tick(2.2)
    assert session.engine.ground_speed() == 25
