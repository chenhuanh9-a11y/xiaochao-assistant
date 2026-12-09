"""Qt reference-window adapter. All capture, native key polling and integration
run on a single worker. UI delivery is bounded to one outstanding tick.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import ctypes
from math import atan2, degrees, radians, sin, cos
from threading import Event
from time import monotonic

import cv2
import numpy as np
from PySide6.QtCore import QObject, Property, QTimer, Qt, Signal, Slot

if __package__:
    from . import player_hud_sensors as hud, player_motion_sensors as sensors
    from .player_dead_reckoning import HUD_HOLD_SECONDS, MotionObservation, PlayerContext, PlayerDeadReckoning
else:
    import player_hud_sensors as hud
    import player_motion_sensors as sensors
    from player_dead_reckoning import HUD_HOLD_SECONDS, MotionObservation, PlayerContext, PlayerDeadReckoning


def _point(matrix, xy):
    p = np.asarray(matrix, float) @ (*xy, 1)
    if not np.isfinite(p).all() or abs(p[2]) < 1e-9:
        raise ValueError("invalid projection")
    return tuple(p[:2] / p[2])


def _pose_in(matrix, xy, heading):
    point = _point(matrix, xy)
    if heading is None:
        return point, None
    angle = radians(heading)
    tip = _point(matrix, (xy[0]+sin(angle), xy[1]-cos(angle)))
    return point, degrees(atan2(tip[0]-point[0], point[1]-tip[1]))


def project_marker(pose, display_to_structure, width, height):
    """Normalized image coordinates; the QML image owns letterboxing/placement."""
    if not pose or min(width, height) <= 0:
        return {}
    xy, heading = pose
    inv = np.linalg.inv(display_to_structure)
    x, y = _point(inv, xy)
    if not (0 <= x < width and 0 <= y < height):
        return {}
    out = dict(u=float(x/width), v=float(y/height))
    if heading is not None:
        a = radians(heading)
        tx, ty = _point(inv, (xy[0]+sin(a), xy[1]-cos(a)))
        out["heading"] = degrees(atan2(tx-x, y-ty))
    return out


def resolve_anchor(source, cancelled):
    """Worker only. Use the frame and structure retained by the verified fit."""
    if cancelled():
        return None
    display_point, bridge, frame, component, render, reference, frame_time = source
    if display_point is None:
        from round_layer_group_commit import map_anchor_focus_point
        if not component or not component.get("bounds"):
            from nightmare_candidate import visible_map_component
            found = visible_map_component(frame)
            if found is None:
                return None
            component = dict(found[2], bounds=found[1])
        marker, detected = map_anchor_focus_point(frame, component, return_detection=True)
        if not detected:
            return None
        display_point = _point(np.linalg.inv(render), marker)
    heading = None
    if frame is not None and frame_time is not None:
        heading, _ = hud.read_heading(hud.crop_roi(frame, hud.HEADING_ROI))
    return _point(bridge, display_point), reference, (heading, frame_time)


class NativeSampler:
    def __init__(self):
        self.prefer_screen_dc = False
        self._dc_hwnd = None

    def foreground(self, hwnd):
        api = ctypes.windll.user32
        return api.GetForegroundWindow() == hwnd and api.IsWindowVisible(hwnd) and not api.IsIconic(hwnd)

    def keys(self):
        return {key for key, vk in (("W",87), ("A",65), ("S",83), ("D",68), ("SHIFT",16), ("SPACE",32))
                if ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000}

    def capture(self, hwnd, cancelled=lambda: False):
        from client_region_capture import (CaptureContextChanged, client_capture_context,
                                           capture_client_region, capture_screen_regions)
        ctx = client_capture_context(hwnd)
        w, h = ctx.full_client_size
        def rect(bounds):
            return tuple(round(n*s) for n, s in zip(bounds, (w,h,w,h)))
        flow_box = rect((55/2560,115/1417,285/2560,336/1417))
        boxes = (flow_box, rect(hud.AROMA_BAR_ROI), rect((684/1334,450/750,731/1334,587/750)),
                 rect(hud.SPRINT_ICON_ROI))
        def check_context():
            if cancelled() or not self.foreground(hwnd) or client_capture_context(hwnd) != ctx:
                raise CaptureContextChanged("HUD capture context changed")
        if hwnd != self._dc_hwnd:
            self._dc_hwnd, self.prefer_screen_dc = hwnd, False
        check_context()
        frames = []
        if not self.prefer_screen_dc:
            for box in boxes:
                if cancelled():
                    raise CaptureContextChanged("HUD capture cancelled")
                try:
                    pixels = capture_client_region(hwnd, box, expected_context=ctx).frame_bgr
                except OSError:
                    break
                if pixels.max() <= 4:
                    break
                frames.append(pixels)
        used_screen = len(frames) != len(boxes)
        if used_screen:
            check_context()
            frames = capture_screen_regions(ctx, boxes, cancelled=cancelled)
        check_context()
        self.prefer_screen_dc = used_screen
        flow, bar, arc, icon = frames
        l,t,r,b = rect(hud.HEADING_ROI)
        x,y = flow_box[:2]
        heading = hud.read_heading(flow[t-y:b-y,l-x:r-x])[0]
        stamina = (sensors.analyze_stamina_roi(arc) if arc.max() > 4
                   else sensors.StaminaObservation(sensors.StaminaState.UNKNOWN))
        image = cv2.resize(flow, (230,221)) if flow.max() > 4 else None
        return heading, hud.read_aroma(bar), stamina, image, hud.read_sprint_icon(icon)[0]


class TrackingSession:
    """One worker-owned structure context, independent of author/display source."""
    def __init__(self, context, sampler, config=None):
        self.context, self.sampler = context, sampler
        self.engine = PlayerDeadReckoning(config) if config is not None else PlayerDeadReckoning()
        self.token = None
        self.wait_space_release = False
        self.to_canvas = self.from_canvas = np.eye(3)
        self.display = None
        self.reset_inputs()

    def reset_inputs(self, lost=False):
        # Clearing held inputs must not turn a still-held Space into another
        # physical press on focus return or immediately after a reanchor.
        if "SPACE" in getattr(self, "keys", ()):
            self.wait_space_release = True
        if self.token is not None:
            self.engine.suspend(self.token, lost_observation=lost)
        self.keys = set()
        self.next_capture = 0
        self.last_heading = None
        self.heading_time = float("-inf")
        self.previous = None
        self.stamina = sensors.StaminaDebouncer()
        self.contact = sensors.WallContactDetector()

    def anchor(self, point, reference, now, heading_sample=(None, None)):
        matrix = reference.reference_to_canvas_matrix if reference is not None else None
        identity = None if reference is None else (
            str(reference.path), reference.metadata.get("binding"), reference.metadata.get("structureVersionKey"),
            None if matrix is None else tuple(matrix.flat))
        if self.token is None or self.reference_identity != identity:
            if matrix is None and reference is not None and (reference.metadata.get("calibration") or {}).get("matrixCurrentReferenceToNative") is not None:
                raise ValueError("invalid reference-to-canvas calibration")
            self.to_canvas = np.eye(3) if matrix is None else matrix
            self.from_canvas = np.linalg.inv(self.to_canvas)
            self.reference_identity = identity
            bound = replace(self.context, resource_identity=repr((self.context.resource_identity, identity)))
            if reference is not None and reference.unknown_mask is None and reference.clean_mask is not None:
                # Texture footprints certify an outer contour, not internal walls.
                outline = np.zeros(reference.clean_mask.shape, np.uint8)
                contours, _ = cv2.findContours(reference.clean_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                cv2.drawContours(outline, contours, -1, 1, cv2.FILLED)
                reference = replace(reference, clean_mask=outline)
            self.token = self.engine.bind_context(bound, reference)
            if self.display is not None:
                self.set_display(*self.display)
        if not self.engine.reanchor_from_big_map(self.token, now, _point(self.to_canvas, point)):
            return None
        self.reset_inputs()
        heading, observed_at = heading_sample
        if heading is not None and 0 <= now - observed_at < HUD_HOLD_SECONDS:
            self.last_heading, self.heading_time = heading, observed_at
            self.engine.observe(self.token, now, MotionObservation(heading_deg=heading))
        return _pose_in(self.from_canvas, self.engine.position, self.engine.heading_deg)

    def set_display(self, bridge, width, height):
        self.display = bridge, width, height
        inverse = np.linalg.inv(self.to_canvas @ bridge)
        # Four native-space half planes of the actual rendered image.
        x, y, w = inverse
        self.engine.display_planes = (x, y, (width-1)*w-x, (height-1)*w-y)

    def tick(self, hwnd, now, cancelled):
        if cancelled():
            return None
        if self.token is None or not self.sampler.foreground(hwnd):
            self.reset_inputs(True)
            return None
        keys = self.sampler.keys()
        if self.wait_space_release:
            self.wait_space_release = "SPACE" in keys
            keys = keys - {"SPACE"}
        capture = now >= self.next_capture
        if capture:
            heading, aroma, raw, image, sprint = self.sampler.capture(hwnd, cancelled)
        if cancelled():
            return None
        if not self.sampler.foreground(hwnd):
            self.reset_inputs(True)
            return None
        if self.last_heading is not None and now >= self.heading_time + HUD_HOLD_SECONDS:
            self.engine.expire_heading(self.token, self.heading_time + HUD_HOLD_SECONDS)
            self.last_heading = None
        changes = self.keys ^ keys
        for key in changes - {"SPACE"}:
            self.engine.key_event(self.token, now, key, key in keys)
        self.keys = keys
        if capture:
            stamina = self.stamina.update(raw)
            blocked = None
            if image is None:
                self.previous = None
                self.contact.reset()
                blocked = False
            elif self.previous is not None:
                old, angle, then, old_keys = self.previous
                stable = (heading is not None and angle is not None
                          and abs((heading-angle+180)%360-180) < 3 and now-then < 0.35)
                movement = bool(("W" in keys) != ("S" in keys) or ("A" in keys) != ("D" in keys))
                result = self.contact.update(old, image, now-then, movement_input=movement and keys==old_keys,
                                             view_stable=stable)
                if result.state != sensors.ContactState.UNKNOWN:
                    blocked = result.state == sensors.ContactState.WALL
            if image is not None:
                self.previous = image, heading, now, keys
            # Only measured headings establish view stability for optical flow.
            if heading is not None:
                self.last_heading, self.heading_time = heading, now
            elif now - self.heading_time <= HUD_HOLD_SECONDS:
                heading = self.last_heading
            self.next_capture = now+0.1
            exhausted = None if stamina == sensors.StaminaState.UNKNOWN else stamina == sensors.StaminaState.NEAR_EMPTY
            self.engine.observe(self.token, now, MotionObservation(
                heading, exhausted, aroma[0], aroma[1], blocked, sprint_active=sprint))
        # A poll has one timestamp. Resolve its direction, gait and HUD before
        # taking the jump edge, regardless of set iteration order.
        if "SPACE" in changes:
            self.engine.key_event(self.token, now, "SPACE", "SPACE" in keys)
        self.engine.advance(self.token, now)
        return _pose_in(self.from_canvas, self.engine.position, self.engine.heading_deg)


class PlayerLiveTracker(QObject):
    changed = Signal()
    statusChanged = Signal()
    delivered = Signal(object)

    def __init__(self, parent=None, sampler=None, config=None):
        super().__init__(parent)
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="player-roi")
        self.sampler = sampler or NativeSampler()
        self.config = config
        self.session = self.frame = self.pose = self.pending = None
        self.marker = {}
        self._status = "waiting-for-anchor"
        self.cancel = Event()
        self.anchor_cancel = Event()
        self.hwnd = 0
        self.running = self.ready = self.closed = False
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._tick)
        self.delivered.connect(self._receive, Qt.QueuedConnection)

    value = Property("QVariantMap", lambda s: s.marker, notify=changed)
    statusReason = Property(str, lambda s: s._status, notify=statusChanged)

    def _set_status(self, reason):
        if self._status != reason:
            self._status = reason
            self.statusChanged.emit()

    def _publish(self, marker):
        if marker != self.marker:
            self.marker = marker
            self.changed.emit()

    def pause(self, lost=False):
        if lost:
            self.clear("foreground-lost")
            return
        self.timer.stop()
        self.cancel.set()
        if self.running and self.session:
            self.pool.submit(self.session.reset_inputs, lost)
        self.running = False

    def clear(self, reason="context-cleared"):
        self.pause()
        self.anchor_cancel.set()
        self.session = self.frame = None
        self.ready = False
        self.pose = None
        self._publish({})
        self._set_status(reason)

    def sync(self, sheet, hwnd, running, source=None):
        if self.closed:
            return
        if not (sheet and hwnd and sheet.get("identityLocked") and sheet.get("referenceAuthorized")
                and sheet.get("playerDisplayBridge") is not None and sheet.get("mapId") == sheet.get("durableMapId")):
            self.clear("reference-unavailable")
            return
        ctx = PlayerContext(sheet["mode"], sheet["mapId"], str(sheet["floor"]),
            repr((sheet["season"], sheet["engineIdentity"], sheet["captureGeneration"], hwnd)), sheet["roundId"],
            variant=sheet.get("variantId") or "")
        new_context = not self.session or self.session.context != ctx
        if new_context:
            self.clear("waiting-for-anchor")
            self.session = TrackingSession(ctx, self.sampler, self.config)
        bridge = sheet["playerDisplayBridge"]
        h, w = sheet["pixels"].shape[:2]
        if new_context or (w,h) != (self.width,self.height) or not np.array_equal(bridge,self.bridge):
            self.pool.submit(self.session.set_display, np.array(bridge), w, h)
        self.hwnd, self.bridge = hwnd, bridge
        self.height, self.width = sheet["pixels"].shape[:2]
        if source and self.frame != source[0]:
            self.pause()
            self.anchor_cancel.set()
            self.anchor_cancel = Event()
            self.frame, args = source
            self.ready = False
            self._set_status("resolving-anchor")
            cancel, session = self.anchor_cancel, self.session
            def work():
                pose, reason = None, "map-marker-undetected"
                try:
                    anchor = None if cancel.is_set() else resolve_anchor(args, cancel.is_set)
                    if anchor is not None and not cancel.is_set():
                        point, reference, heading_sample = anchor
                        pose = session.anchor(point, reference, monotonic(), heading_sample)
                        reason = "anchored" if pose is not None else "anchor-rejected"
                except Exception as exc:
                    reason = f"anchor-error/{type(exc).__name__}"
                if not cancel.is_set():
                    self.delivered.emit(("anchor", cancel, pose, reason))
            self.pool.submit(work)
        if not running:
            self.pause()
        elif not self.running:
            self.cancel = Event()
            self.running = True
        if self.running and self.ready:
            if not self.timer.isActive():
                self.timer.start()
        if self.pose:
            self._draw()

    def _draw(self, reason=None):
        try:
            marker = project_marker(self.pose, self.bridge, self.width, self.height)
        except (ValueError, TypeError, np.linalg.LinAlgError):
            marker = {}
        if self.pose and not marker:
            reason = "outside-display-or-invalid-bridge"
        if reason:
            self._set_status(reason)
        self._publish(marker)

    @Slot()
    def _tick(self):
        if self.pending is not None or not self.ready or not self.running:
            return
        token, session, hwnd = self.cancel, self.session, self.hwnd
        self.pending = token
        def work():
            try:
                pose = session.tick(hwnd, monotonic(), token.is_set)
                reason = ("foreground-lost" if pose is None else
                          "tracking-wall-unknown" if session.engine.wall_collision_unknown else "tracking")
            except Exception as exc:
                session.reset_inputs(True)
                pose = None
                reason = f"sample-error/{type(exc).__name__}"
            self.delivered.emit(("tick", token, pose, reason))
        self.pool.submit(work)

    @Slot(object)
    def _receive(self, result):
        kind, token, value, reason = result
        if kind == "tick":
            self.pending = None
        if self.closed or token.is_set():
            return
        if reason == "foreground-lost":
            self.clear(reason)
            return
        if value is not None:
            self.pose = value
            self._draw(reason)
        else:
            self._set_status(reason)
        if kind == "anchor":
            self.ready = self.pose is not None
            if self.running and self.ready:
                self.timer.start()

    def shutdown(self):
        self.closed = True
        self.clear()
        self.pool.shutdown(wait=True, cancel_futures=True)
