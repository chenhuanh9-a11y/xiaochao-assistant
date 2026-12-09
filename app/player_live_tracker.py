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
    from .player_dead_reckoning import MotionObservation, PlayerContext, PlayerDeadReckoning
else:
    import player_hud_sensors as hud
    import player_motion_sensors as sensors
    from player_dead_reckoning import MotionObservation, PlayerContext, PlayerDeadReckoning


def _point(matrix, xy):
    p = np.asarray(matrix, float) @ (*xy, 1)
    if not np.isfinite(p).all() or abs(p[2]) < 1e-9:
        raise ValueError("invalid projection")
    return tuple(p[:2] / p[2])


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
    """Worker only. Resolve a marker from the same frame that authorized the fit."""
    display_point, bridge, frame, component, render, provider = source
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
    return _point(bridge, display_point), provider(cancelled)


class NativeSampler:
    def foreground(self, hwnd):
        api = ctypes.windll.user32
        return api.GetForegroundWindow() == hwnd and api.IsWindowVisible(hwnd) and not api.IsIconic(hwnd)

    def keys(self):
        return {key for key, vk in (("W",87), ("A",65), ("S",83), ("D",68), ("SHIFT",16), ("SPACE",32))
                if ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000}

    def capture(self, hwnd):
        from client_region_capture import client_capture_context, capture_client_region
        ctx = client_capture_context(hwnd)
        w, h = ctx.full_client_size
        def rect(bounds):
            return tuple(round(n*s) for n, s in zip(bounds, (w,h,w,h)))
        def grab(box):
            return capture_client_region(hwnd, box, expected_context=ctx).frame_bgr
        flow_box = rect((55/2560,115/1417,285/2560,336/1417))
        flow = grab(flow_box)
        l,t,r,b = rect(hud.HEADING_ROI)
        x,y = flow_box[:2]
        heading = hud.read_heading(flow[t-y:b-y,l-x:r-x])[0]
        aroma = hud.read_aroma(grab(rect(hud.AROMA_BAR_ROI)))
        stamina = sensors.analyze_stamina_roi(grab(rect((684/1334,450/750,731/1334,587/750))))
        sprint, _ = hud.read_sprint_icon(grab(rect(hud.SPRINT_ICON_ROI)))
        return heading, aroma, stamina, cv2.resize(flow, (230,221)), sprint


class TrackingSession:
    """One worker-owned structure context, independent of author/display source."""
    def __init__(self, context, sampler, config=None):
        self.context, self.sampler = context, sampler
        self.engine = PlayerDeadReckoning(config) if config is not None else PlayerDeadReckoning()
        self.token = None
        self.wait_space_release = False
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
        self.previous = None
        self.stamina = sensors.StaminaDebouncer()
        self.contact = sensors.WallContactDetector()

    def anchor(self, point, reference, now):
        identity = None if reference is None else (
            str(reference.path), reference.metadata.get("binding"), reference.metadata.get("structureVersionKey"))
        if self.token is None or self.reference_identity != identity:
            self.reference_identity = identity
            bound = replace(self.context, resource_identity=repr((self.context.resource_identity, identity)))
            self.token = self.engine.bind_context(bound, reference)
        if not self.engine.reanchor_from_big_map(self.token, now, point):
            return None
        self.reset_inputs()
        return self.engine.position, self.engine.heading_deg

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
            heading, aroma, raw, image, sprint = self.sampler.capture(hwnd)
        if cancelled():
            return None
        if not self.sampler.foreground(hwnd):
            self.reset_inputs(True)
            return None
        changes = self.keys ^ keys
        for key in changes - {"SPACE"}:
            self.engine.key_event(self.token, now, key, key in keys)
        self.keys = keys
        if capture:
            stamina = self.stamina.update(raw)
            blocked = None
            if self.previous is not None:
                old, angle, then, old_keys = self.previous
                stable = (heading is not None and angle is not None
                          and abs((heading-angle+180)%360-180) < 3 and now-then < 0.35)
                movement = bool(("W" in keys) != ("S" in keys) or ("A" in keys) != ("D" in keys))
                result = self.contact.update(old, image, now-then, movement_input=movement and keys==old_keys,
                                             view_stable=stable)
                if result.state != sensors.ContactState.UNKNOWN:
                    blocked = result.state == sensors.ContactState.WALL
            self.previous = image, heading, now, keys
            self.next_capture = now+0.1
            exhausted = None if stamina == sensors.StaminaState.UNKNOWN else stamina == sensors.StaminaState.NEAR_EMPTY
            self.engine.observe(self.token, now, MotionObservation(
                heading, exhausted, aroma[0], aroma[1], blocked, sprint_active=sprint))
        # A poll has one timestamp. Resolve its direction, gait and HUD before
        # taking the jump edge, regardless of set iteration order.
        if "SPACE" in changes:
            self.engine.key_event(self.token, now, "SPACE", "SPACE" in keys)
        self.engine.advance(self.token, now)
        return self.engine.position, self.engine.heading_deg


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
        if not self.session or self.session.context != ctx:
            self.clear("waiting-for-anchor")
            self.session = TrackingSession(ctx, self.sampler, self.config)
        self.hwnd, self.bridge = hwnd, sheet["playerDisplayBridge"]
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
                        pose = session.anchor(*anchor, monotonic())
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
