from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

APP = Path(__file__).resolve().parents[1] / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import s1_floor_observation as s1f


def _fake_column(*, selected=-3):
    return dict(
        reason="s1-floor-observed" if selected is not None else "s1-floor-signed-labels-incomplete",
        selectedFloor=selected,
        observedFloorValidated=selected is not None,
        automaticFloorEligible=selected is not None,
        centerPoints=[(2240.0, 260.0 + i * 95.0) for i in range(4)],
        centers=[260.0 + i * 95.0 for i in range(4)],
        labelEvidence=[dict(floor=f) for f in (-1, -2, -3, -4)] if selected is not None else [],
        localization="default",
    )


def _tinted_map_obs(*, anchors=4, dark_ratio=0.796, gray_std=25.3, backdrop=0.804):
    return dict(
        detected=False,
        reason="map-canvas-texture-mismatch",
        detectionMode="damage-tint",
        flatMapCanvas=False,
        tintedMatchedAnchors=anchors,
        backdropRatio=backdrop,
        backdropTexture=dict(darkRatio=dark_ratio, grayStd=gray_std),
    )


@pytest.mark.parametrize("mode", ("nightmare", "difficult"))
def test_explored_damage_tint_map_with_complete_signed_column_is_observed(monkeypatch, mode):
    frame = np.zeros((1417, 2560, 3), dtype=np.uint8)
    monkeypatch.setattr(s1f, "detect_map_interface", lambda *_a, **_k: _tinted_map_obs())
    monkeypatch.setattr(s1f, "_observe_signed_column", lambda *_a, **_k: _fake_column(selected=-3))
    result = s1f.detect_s1_floor(frame, season="s1", mode=mode)
    assert result["mapOpen"] is True
    assert result["selectedFloor"] == -3
    assert result["observedFloorValidated"] is True
    assert result["automaticFloorEligible"] is True
    assert result["reason"] == "s1-floor-observed"


@pytest.mark.parametrize(
    "obs_kwargs,selected",
    [
        (dict(anchors=3), -3),
        (dict(dark_ratio=0.68), -3),
        (dict(gray_std=34.0), -3),
        (dict(backdrop=0.75), -3),
        (dict(), None),
    ],
)
def test_explored_damage_tint_rejects_weak_evidence_or_incomplete_column(monkeypatch, obs_kwargs, selected):
    frame = np.zeros((1417, 2560, 3), dtype=np.uint8)
    monkeypatch.setattr(s1f, "detect_map_interface", lambda *_a, **_k: _tinted_map_obs(**obs_kwargs))
    monkeypatch.setattr(s1f, "_observe_signed_column", lambda *_a, **_k: _fake_column(selected=selected))
    monkeypatch.setattr(s1f, "_s1_independent_map_evidence", lambda *_a, **_k: None)
    result = s1f.detect_s1_floor(frame, season="s1", mode="nightmare")
    assert result["mapOpen"] is False
    assert result["selectedFloor"] is None
    assert result["reason"] == "s1-floor-map-not-open"
