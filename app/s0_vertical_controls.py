"""Current S0 vertical observation and click geometry; no IO or pose grants.

FloorContract retains semantic IDs across declared modes and seasons. This
module owns the observed S0 right-side column and its current-frame map proof.
"""
from __future__ import annotations
import math
from floor_contract import floor_contract

S0_VERTICAL_ORDERS = {"difficult": (2, 1), "nightmare": (2, 1, -1)}
LAYOUT = "localized-s0-vertical"


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def validated_control_rects(read):
    """Strictly validate a complete same-frame layout before click admission."""
    if not isinstance(read, dict):
        return None
    if not isinstance(read.get("mode"), str):
        return None
    order = S0_VERTICAL_ORDERS.get(read.get("mode"))
    contract = floor_contract(read.get("mode"), season=read.get("season"))
    if (read.get("season") != "s0" or order is None or contract is None
            or set(order) != set(contract.observed_values)
            or read.get("layout") != LAYOUT or read.get("controlAxis") != "vertical"
            or read.get("mapOpen") is not True or read.get("controlGeometryVerified") is not True
            or type(read.get("selectedFloor")) is not int or read["selectedFloor"] not in order):
        return None
    visual = read.get("observedOrder")
    if not isinstance(visual, (list, tuple)) or any(type(v) is not int for v in visual) or tuple(visual) != order:
        return None
    size = read.get("controlFrameSize")
    if not isinstance(size, (list, tuple)) or len(size) != 2 or any(type(v) is not int or v < 100 for v in size):
        return None
    rows = read.get("controlRects")
    if not isinstance(rows, (list, tuple)) or len(rows) != len(order):
        return None
    rectangles = []
    for floor, row in zip(order, rows):
        if not isinstance(row, dict) or type(row.get("floor")) is not int or row["floor"] != floor:
            return None
        rect = row.get("rect")
        if not isinstance(rect, (list, tuple)) or len(rect) != 4 or not all(_number(x) for x in rect):
            return None
        x0, y0, x1, y1 = rect
        if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
            return None
        rectangles.append(tuple(rect))
    # No overlap even at shared borders. Each row belongs to one visual column.
    for a, b in zip(rectangles, rectangles[1:]):
        if not (a[3] < b[1] and max(a[0], b[0]) < min(a[2], b[2])):
            return None
    return tuple(zip(order, rectangles))


def bind_control_geometry(read, mode, frame_size, *, map_open):
    """Bind detector output to independent map-open evidence and current pixels.

    Click regions are conservative interiors, smaller than both the measured
    highlight and the neighboring-label pitch. Missing/ambiguous data fails
    closed; never retain legacy scalar centers or a prior frame's rectangles.
    """
    out = dict(read)
    for key in ("controlRects", "controlFrameSize"):
        out.pop(key, None)
    out.update(season="s0", mode=mode, mapOpen=map_open is True,
               layout="vertical-floor-read-only", controlGeometryVerified=False)
    order = S0_VERTICAL_ORDERS.get(mode)
    try:
        points, evidence = read["centerPoints"], read["labelEvidence"]
        x, y, w, h = read["tileBounds"]
        size = tuple(frame_size)
        if (map_open is not True or order is None or read.get("controlAxis") != "vertical"
                or ("season" in read and read["season"] != "s0")
                or ("mode" in read and read["mode"] != mode)
                or tuple(read.get("observedOrder", ())) != order
                or type(read.get("selectedFloor")) is not int or read["selectedFloor"] not in order
                or len(points) != len(order) or len(evidence) != len(order)
                or not all(_number(v) for v in (x, y, w, h))
                or not (0 <= x < x+w <= 1 and 0 <= y < y+h <= 1)):
            raise ValueError("unverified layout")
        for floor, point, glyph in zip(order, points, evidence):
            if (len(point) != 2 or not all(_number(v) and 0 < v < 1 for v in point)
                    or not isinstance(glyph, dict)
                    or type(glyph.get("floor")) is not int or glyph["floor"] != floor
                    or glyph.get("negative") is not (floor < 0)):
                raise ValueError("unverified label")
        if any(abs(point[0] - (x+w/2)) > w*.1 for point in points):
            raise ValueError("not one column")
        selected_point = points[order.index(read["selectedFloor"])]
        if abs(selected_point[1] - (y+h/2)) > h*.1:
            raise ValueError("selected glyph and highlight disagree")
        gaps = [b[1]-a[1] for a,b in zip(points, points[1:])]
        if min(gaps) <= 0 or max(gaps) > min(gaps)*1.2:
            raise ValueError("invalid spacing")
        half_y = min(h*.48, min(gaps)*.45)
        rows = [dict(floor=floor, rect=[max(0., cx-w*.48), max(0., cy-half_y), min(1., cx+w*.48), min(1., cy+half_y)])
                for floor,(cx,cy) in zip(order,points)]
        out.update(layout=LAYOUT, controlGeometryVerified=True,
                   controlFrameSize=list(size), controlRects=rows)
        if validated_control_rects(out) is None:
            raise ValueError("invalid rectangles")
        return out
    except (KeyError, TypeError, ValueError, IndexError):
        out.pop("controlRects", None)
        out.update(selectedFloor=None, layout="vertical-floor-read-only",
                   controlGeometryVerified=False, reason="vertical-control-geometry-unverified")
        return out


def control_hit(cursor, client_bounds, read):
    rows = validated_control_rects(read)
    if rows is None:
        return None
    try:
        if (len(cursor) != 2 or len(client_bounds) != 4
                or not all(_number(v) for v in (*cursor, *client_bounds))):
            return None
        left, top, right, bottom = client_bounds
        width, height = right-left, bottom-top
        if (width < 100 or height < 100
                or any(abs(a-b) > 1 for a,b in zip((width,height), read["controlFrameSize"]))):
            return None
        x, y = (cursor[0]-left)/width, (cursor[1]-top)/height
        hits = [floor for floor,(x0,y0,x1,y1) in rows if x0 <= x <= x1 and y0 <= y <= y1]
        return hits[0] if len(hits) == 1 else None
    except (TypeError, ValueError):
        return None


def _observe_s0_map_geometry(frame, mode, read, observation):
    """Alternate proof for a revealed/bright map, never a texture relaxation.

    Only the caller's current detector output is eligible. The shared geometric
    primitive observer has an S1 name but no season/floor authority: reuse its
    X, distinct +/- and rail checks without changing S1 behavior.
    """
    import cv2
    from client_space_geometry import centered_safe_viewport
    from map_interface_observation import MAP_REGIONS, backdrop_ratio, neutral_ratio

    tinted = observation.get("detectionMode") == "damage-tint"
    if "controlExposure" in read or tinted:
        # The old damage-tint color bands can also match a uniform blue field.
        # Neither normalized nor ordinary floor evidence may activate that
        # tolerant path alone: require independent complete UI proof even when
        # the legacy observer reported a color-based positive.
        observation = dict(observation, detected=False, reason="map-evidence-insufficient")
    if observation.get("detected") is True or observation.get("shapeAccepted") is not True:
        return observation
    height, width = frame.shape[:2]
    candidate = bind_control_geometry(read, mode, (width, height), map_open=True)
    if validated_control_rects(candidate) is None:
        return observation

    # Remove the complete measured column, including unselected signed labels,
    # before any independent color sampling. The extra margin is outside the
    # conservative click interiors; exclude the strip for the entire height so
    # no floor glyph can become an anchor even with an expanded/saved ROI.
    x, _, tile_width, _ = read["tileBounds"]
    left = max(0, math.floor((x - tile_width * .25) * width))
    right = min(width, math.ceil((x + tile_width * 1.25) * width))
    anchors = ("closeButton", "zoomControl", "bottomControls")
    from client_space_geometry import CLIENT_COMPONENT_POLICIES, normalized_rect_to_client
    from map_interface_observation import BACKDROP

    def _masked_roi(src, region, *, stride=2, policy="full-client"):
        rx0, ry0, rx1, ry1 = normalized_rect_to_client((width, height), region[:4], policy=policy)
        step = max(1, int(stride))
        roi = src[ry0:ry1:step, rx0:rx1:step]
        if left < rx1 and right > rx0 and roi.size:
            roi = roi.copy()
            cl = max(0, (left - rx0 + step - 1) // step)
            cr = min(roi.shape[1], (right - rx0 + step - 1) // step)
            if cr > cl:
                roi[:, cl:cr] = 0
        return roi

    def _ratio_on_roi(roi, *, tinted_mode):
        if not roi.size:
            return 0.0
        pixels = roi.astype(np.int16)
        maximum = pixels.max(axis=2)
        minimum = pixels.min(axis=2)
        mean = pixels.mean(axis=2)
        if tinted_mode:
            mask = (mean >= 52) & (mean <= 230) & ((maximum - minimum) <= 90)
        else:
            mask = (mean >= 90) & (mean <= 230) & ((maximum - minimum) <= 55)
        return float(mask.mean())

    def _backdrop_on_roi(roi):
        if not roi.size:
            return 0.0
        p = roi.astype(np.int16)
        blue, green, red = p[:, :, 0], p[:, :, 1], p[:, :, 2]
        mean = p.mean(axis=2)
        mask = (mean >= 14) & (mean <= 88) & (blue >= red - 4) & (blue >= green - 8)
        return float(mask.mean())

    import numpy as np
    ui_policy = CLIENT_COMPONENT_POLICIES["ui-roi"]
    anchor_rois = {name: _masked_roi(frame, MAP_REGIONS[name], stride=2, policy=ui_policy) for name in anchors}
    backdrop_roi = _masked_roi(frame, BACKDROP, stride=4, policy="full-client")
    # Color ranges are calibrated at a nominal gain. Try each bounded gain
    # as a complete independent-anchor/backdrop proof, never mixing anchors
    # between exposures. The geometric templates below still see raw pixels.
    for map_exposure in (1., 2. / 3., 1.5):
        ratios = {
            name: _ratio_on_roi(
                roi if map_exposure == 1. else cv2.convertScaleAbs(roi, alpha=map_exposure),
                tinted_mode=tinted,
            )
            for name, roi in anchor_rois.items()
        }
        backdrop = _backdrop_on_roi(
            backdrop_roi if map_exposure == 1. else cv2.convertScaleAbs(backdrop_roi, alpha=map_exposure)
        )
        if (all(ratios[name] >= MAP_REGIONS[name][4] for name in anchors)
                and backdrop >= observation["requiredBackdropRatio"]):
            break
    else:
        return observation
    viewport = centered_safe_viewport((width, height))
    # The shape observer isolates bytes before blurring. Keep its original
    # exclusion domain and extend it when a measured column is further right.
    floor_right = max(.92, (right - viewport.left) / viewport.width)
    if floor_right >= .99:
        return observation
    from s1_map_ui_geometry import observe_s1_map_ui_geometry
    geometry = observe_s1_map_ui_geometry(frame, floor_search_right=floor_right, minimum_height=540)
    if geometry.get("verified") is not True:
        return observation
    return dict(observation, detected=True, reason="map-interface-detected",
                detectionMode="s0-signed-controls-ui-geometry",
                independentAnchorRatios=ratios, independentBackdropRatio=backdrop,
                mapControlExposure=map_exposure,
                independentFloorExclusion=[left, 0, right, height],
                mapUiGeometry=geometry)


def _observe_s0_map_original(frame, mode, *, settings=None, season="s0"):
    """Compose same-frame signed controls, canvas proof and calibrated geometry."""
    from floor_control_region import apply_floor_region, locate_vertical_floor_controls
    from map_interface_observation import detect_map_interface
    contract = floor_contract(mode, season=season)
    if season != "s0" or contract is None:
        reason = "floor-control-detector-unvalidated" if contract else "floor-contract-unavailable"
        read = dict(selectedFloor=None, season=season, mode=mode, controlAxis="vertical",
                    controlGeometryVerified=False, floorSource="unavailable", reason=reason)
        return dict(detected=False, mapOpen=None, reason=reason), read
    current = locate_vertical_floor_controls(frame, mode, season=season)
    read = dict(current, season=season, mode=mode,
                layout="vertical-floor-read-only", controlGeometryVerified=False)
    read = apply_floor_region(dict(settings or {}, gameSeason=season), mode, frame, read)
    observation = detect_map_interface(frame, floor_read=read)
    observation = _observe_s0_map_geometry(frame, mode, read, observation)
    opened = observation.get("detected") is True
    read = bind_control_geometry(read, mode, frame.shape[1::-1], map_open=opened)
    return dict(observation, mapOpen=opened, floor=contract.floor_id_for(read.get("selectedFloor")),
                layoutFamily="s0-vertical", controlAxis="vertical"), read


def observe_s0_map(frame, mode, *, settings=None, season="s0", controls=None):
    from imported_original_controls import require_original_controls
    require_original_controls(controls, season=season, mode=mode)
    result = _observe_s0_map_original(frame, mode, settings=settings, season=season)
    if controls is not None:
        controls.assert_current()
    return result
