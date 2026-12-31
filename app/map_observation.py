"""Shared current-frame observation primitives; no UI or capture dependency."""
from __future__ import annotations

import cv2
import numpy as np
from nightmare_candidate import visible_map_component, map_color_mask
from g_cycle_observation import emit as _test_evidence


def _translation_canvas(shape, live_mask, bounds):
    """Return the binary full-client observation, including its one-pixel halo."""
    if int(live_mask.sum()) < 300:
        return None
    height, width = shape[:2]
    x0, y0, x1, y1 = map(int, bounds)
    h = min(live_mask.shape[0], y1 - y0, height - y0)
    w = min(live_mask.shape[1], x1 - x0, width - x0)
    if h <= 0 or w <= 0:
        return None
    canvas = np.zeros((height, width), np.uint8)
    canvas[y0:y0+h, x0:x0+w] = live_mask[:h, :w]
    # The rest of this canvas is zero. A 3x3 dilation cannot reach beyond
    # the island and its one-pixel border, even for a client-edge crop.
    roi = canvas[max(0, y0-1):y0+h+1, max(0, x0-1):x0+w+1]
    cv2.dilate(roi, np.ones((3, 3), np.uint8), dst=roi)
    return canvas


def map_reuse_evidence(
    frame: np.ndarray | None,
    *,
    maximum_width: int = 640,
    visible_override: tuple | None = None,
) -> dict:
    """Extract every reopen-reuse feature with one visible-map scan."""
    if frame is None:
        return {"component": None, "componentShape": None, "translationMask": None}
    visible = visible_override if visible_override is not None else visible_map_component(frame)
    if visible is None:
        return {"component": None, "componentShape": None, "translationMask": None}
    patch, bounds, component = visible
    geometry = {
        "bounds": tuple(bounds),
        "center": tuple(float(value) for value in component["center"]),
        "width": int(component["width"]),
        "height": int(component["height"]),
        "area": int(component["area"]),
    }
    live_mask = map_color_mask(patch, live=True).astype(np.uint8)
    mask = live_mask
    if int(mask.sum()) < 300:
        gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
        mask = ((gray >= 75) & (gray <= 220)).astype(np.uint8)
    shape = None
    if int(mask.sum()) >= 300:
        shape = cv2.resize(
            mask, (96, 96), interpolation=cv2.INTER_NEAREST,
        ).astype(np.uint8)
    translation_mask = None
    canvas = _translation_canvas(frame.shape, live_mask, bounds)
    if canvas is not None:
        height, width = canvas.shape
        scale = min(1.0, float(maximum_width) / max(width, 1))
        if scale < 1.0:
            canvas = cv2.resize(
                canvas,
                (max(1, round(width * scale)), max(1, round(height * scale))),
                interpolation=cv2.INTER_AREA,
            )
        translation_mask = ((canvas > 0.22).astype(np.float32), scale)
    return {
        "component": geometry,
        "componentShape": shape,
        "translationMask": translation_mask,
    }


def structure_current_map_evidence(frame: np.ndarray | None, *, observation_bounds=None, visible_override=None) -> dict | None:
    """Return existing pixels plus their actual, exclusive observation bounds.

    The consumer must treat the 3px crop-edge band as unknown, not a wall.
    Bounds are measured before any source/pose/residual is consulted. Keeping
    the original extraction avoids linking transient HUD glow into the map.
    """
    if frame is None:
        return None
    visible = visible_override
    if visible is None:
        visible = visible_map_component(frame, observation_bounds=observation_bounds) if observation_bounds is not None else visible_map_component(frame)
    if visible is None:
        return None
    # map_color_mask returns 0/1. At full resolution the former float32
    # translation mask and a second threshold leave those bytes unchanged.
    current = _translation_canvas(frame.shape, map_color_mask(visible[0], live=True), visible[1])
    if current is None:
        return None
    result = dict(query=current, observationBounds=tuple(visible[1]), visible=visible)
    from season_optional_room import filter_query
    result['query'] = filter_query(frame, result['query'], result['observationBounds'])
    _test_evidence("structure-input", frame, result)
    return result


def map_translation_mask(
    frame: np.ndarray | None,
    *,
    maximum_width: int = 640,
) -> tuple[np.ndarray, float] | None:
    """Render only the visible map island on a small full-client canvas."""
    return map_reuse_evidence(
        frame, maximum_width=maximum_width,
    )["translationMask"]
