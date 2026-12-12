"""Qt reference-window adapter. All capture, native key polling and integration
run on a single worker. UI delivery is bounded to one outstanding tick.
"""
from collections import deque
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
    from .player_dead_reckoning import EncumbranceState, MotionObservation, PlayerContext, PlayerDeadReckoning, ReckoningConfig, SkillState
    from .player_skill_inputs import SkillInputs, TrackingOptions
    from .player_structure_collision import clip_motion
else:
    import player_hud_sensors as hud
    import player_motion_sensors as sensors
    from player_dead_reckoning import EncumbranceState, MotionObservation, PlayerContext, PlayerDeadReckoning, ReckoningConfig, SkillState
    from player_skill_inputs import SkillInputs, TrackingOptions
    from player_structure_collision import clip_motion


HUD_SAMPLE_INTERVAL = .1
MOVING_HEADING_INTERVAL = .03
HEADING_HOLD_SECONDS = .18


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
        return {key for key, vk in (("W",87), ("A",65), ("S",83), ("D",68), ("SHIFT",16), ("SPACE",32),
                                    ("E",69), ("F",70), ("LMB",1), ("RMB",2))
                if ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000}

    def capture_heading(self, hwnd, cancelled):
        from client_region_capture import client_capture_context
        ctx = client_capture_context(hwnd)
        box = tuple(round(n*s) for n, s in zip(hud.HEADING_ROI, ctx.full_client_size * 2))
        return hud.read_heading(self._regions(hwnd, ctx, (box,), cancelled)[0])[0]

    def capture(self, hwnd, cancelled=lambda: False, *, extra_rois=()):
        from client_region_capture import client_capture_context
        ctx = client_capture_context(hwnd)
        w, h = ctx.full_client_size
        def rect(bounds):
            return tuple(round(n*s) for n, s in zip(bounds, (w,h,w,h)))
        flow_box = rect((55/2560,115/1417,285/2560,336/1417))
        arc_box = rect((684/1334,450/750,731/1334,587/750))
        bag_box = rect(hud.ENCUMBRANCE_ICON_ROI)
        body_box = (min(arc_box[0], bag_box[0]), min(arc_box[1], bag_box[1]),
                    max(arc_box[2], bag_box[2]), max(arc_box[3], bag_box[3]))
        boxes = (flow_box, rect(hud.AROMA_BAR_ROI), body_box,
                 rect(hud.SPRINT_ICON_ROI)) + tuple(rect(roi) for roi in extra_rois)
        frames = self._regions(hwnd, ctx, boxes, cancelled)
        flow, bar, body, icon = frames[:4]
        def body_crop(box):
            left, top = body_box[:2]
            x0, y0, x1, y1 = box
            return body[y0-top:y1-top, x0-left:x1-left]
        arc = body_crop(arc_box)
        load, _ = hud.read_encumbrance_icon(body_crop(bag_box))
        l,t,r,b = rect(hud.HEADING_ROI)
        x,y = flow_box[:2]
        heading = hud.read_heading(flow[t-y:b-y,l-x:r-x])[0]
        stamina = (sensors.analyze_stamina_roi(arc) if arc.max() > 4
                   else sensors.StaminaObservation(sensors.StaminaState.UNKNOWN))
        image = cv2.resize(flow, (230,221)) if flow.max() > 4 else None
        result = heading, hud.read_aroma(bar), (stamina, load), image, hud.read_sprint_icon(icon)[0]
        return (*result, frames[4:]) if extra_rois else result

    def _regions(self, hwnd, ctx, boxes, cancelled):
        from client_region_capture import (CaptureContextChanged, client_capture_context,
                                           capture_client_region, capture_screen_regions)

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
                if len(frames) < 4 and pixels.max() <= 4:
                    break
                frames.append(pixels)
        used_screen = len(frames) != len(boxes)
        if used_screen:
            check_context()
            frames = capture_screen_regions(ctx, boxes, cancelled=cancelled)
        check_context()
        self.prefer_screen_dc = used_screen
        return frames


class LoadDebouncer:
    """Two consecutive observations confirm a tier. A short HUD gap retains it."""
    hold_seconds = .6

    def __init__(self):
        self.current = self.candidate = None
        self.last_seen = float("-inf")

    def update(self, raw, now):
        if now - self.last_seen > self.hold_seconds:
            self.current = self.candidate = None
        if raw is not None:
            if raw == self.candidate:
                self.current = raw
            if raw == self.current or self.current is None:
                self.last_seen = now
        self.candidate = raw
        return self.current


class TrackingSession:
    """One worker-owned structure context, independent of author/display source."""
    def __init__(self, context, sampler, config=None, options=TrackingOptions()):
        self.context, self.sampler = context, sampler
        self.engine = PlayerDeadReckoning(config) if config is not None else PlayerDeadReckoning()
        self.token = None
        self.options = options
        self.to_canvas = self.from_canvas = None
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
        self.next_heading = 0
        self.last_heading = None
        self.heading_time = float("-inf")
        self.last_sprint = None
        self.sprint_time = float("-inf")
        self.previous = None
        self.map_open = False
        self.history = deque(maxlen=128)
        self.stamina = sensors.StaminaDebouncer()
        self.load = LoadDebouncer()
        self.contact = sensors.WallContactDetector()
        self.actions = SkillInputs(self.options)

    def configure(self, options):
        if options != self.options:
            self.options = options
            self.actions = SkillInputs(options)
            self.engine.reset_skills()
            self.next_capture = 0

    def pose(self):
        xy, heading = self.engine.position, self.engine.heading_deg
        if self.from_canvas is None:
            return xy, heading
        p = _point(self.from_canvas, xy)
        if heading is not None:
            angle = radians(heading)
            tip = _point(self.from_canvas, (xy[0]+sin(angle), xy[1]-cos(angle)))
            heading = degrees(atan2(tip[0]-p[0], p[1]-tip[1]))
        return p, heading

    def _forward_fix(self, point, reference, observed_at, now):
        # Replay only motion *after* this capture. Preserve corners, including
        # a partial tick when capture falls between two samples.
        self.engine.advance(self.token, now)
        self.history.append((now, self.engine.position))
        prev_t, prev = self.history[0]
        for t, xy in list(self.history)[1:]:
            if t > observed_at and t > prev_t:
                fraction = min(1., (t-observed_at)/(t-prev_t))
                delta = tuple((b-a)*fraction for a, b in zip(prev, xy))
                point = clip_motion(reference, point, delta).position
            prev_t, prev = t, xy
        return point

    def anchor(self, point, reference, now, heading_sample=(None, None)):
        identity = None if reference is None else (
            str(reference.path), reference.metadata.get("binding"), reference.metadata.get("structureVersionKey"))
        if self.token is None or self.reference_identity != identity:
            self.reset_inputs()
            self.reference_identity = identity
            bound = replace(self.context, resource_identity=repr((self.context.resource_identity, identity)))
            self.token = self.engine.bind_context(bound, reference)
            self.to_canvas = reference.reference_to_canvas_matrix if reference is not None and self.engine.scale_locked else None
            self.from_canvas = np.linalg.inv(self.to_canvas) if self.to_canvas is not None else None
        native_point = _point(self.to_canvas, point) if self.to_canvas is not None else point
        heading, observed_at = heading_sample
        # A lone anchor has no sampled movement to carry forward.
        continuous = len(self.history) > 1 and observed_at is not None
        if continuous:
            if not self.history[0][0] <= observed_at <= now:
                return None
            native_point = self._forward_fix(native_point, reference, observed_at, now)
        if not self.engine.reanchor_from_big_map(self.token, now, native_point, continuous=continuous):
            return None
        if not continuous:
            self.reset_inputs()
        self.history.clear()
        self.history.append((now, self.engine.position))
        if (heading is not None and observed_at is not None and observed_at >= self.heading_time
                and 0 <= now - observed_at < HEADING_HOLD_SECONDS):
            self.last_heading, self.heading_time = heading, observed_at
            self.engine.update_heading(self.token, now, heading)
        return self.pose()

    def tick(self, hwnd, now, cancelled, *, map_open=False):
        if cancelled():
            return None
        if self.token is None or not self.sampler.foreground(hwnd):
            self.reset_inputs(True)
            return None
        keys = self.sampler.keys()
        if self.wait_space_release:
            self.wait_space_release = "SPACE" in keys
            keys = keys - {"SPACE"}
        if self.map_open != map_open:
            self.map_open = map_open
            self.previous = None
            self.contact.reset()
            self.next_capture = self.next_heading = 0
            if map_open:
                self.engine.enter_map(self.token, now)
        capture = not map_open and (now >= self.next_capture or self.actions.confirmation_due(now))
        moving = ("W" in keys) != ("S" in keys) or ("A" in keys) != ("D" in keys)
        narrow = not capture and now >= self.next_heading and (
            map_open or (moving and hasattr(self.sampler, "capture_heading")))
        extras, active = (), None
        if capture:
            rois = self.actions.rois
            if rois:
                heading, aroma, raw, image, sprint, extras = self.sampler.capture(hwnd, cancelled, extra_rois=rois)
            else:
                heading, aroma, raw, image, sprint = self.sampler.capture(hwnd, cancelled)
            active = aroma[0]
        elif narrow:
            heading = (self.sampler.capture_heading(hwnd, cancelled) if hasattr(self.sampler, "capture_heading")
                       else self.sampler.capture(hwnd, cancelled)[0])
        if cancelled():
            return None
        if not self.sampler.foreground(hwnd):
            self.reset_inputs(True)
            return None
        if self.last_heading is not None and now >= self.heading_time + HEADING_HOLD_SECONDS:
            self.engine.update_heading(self.token, self.heading_time + HEADING_HOLD_SECONDS, None)
            self.last_heading = None
        changes = self.keys ^ keys
        if "SHIFT" in changes:
            self.last_sprint = None
        # Finish the previous chord before starting a new one. In particular
        # a released direction must not cancel a simultaneous new Shift edge.
        for key in sorted(changes & {"W", "A", "S", "D", "SHIFT"}, key=keys.__contains__):
            self.engine.key_event(self.token, now, key, key in keys)
        self.keys = keys
        if capture or narrow:
            self.next_heading = now + (HUD_SAMPLE_INTERVAL if map_open and not moving else MOVING_HEADING_INTERVAL)
            if heading is not None:
                self.last_heading, self.heading_time = heading, now
                if narrow:
                    self.engine.update_heading(self.token, now, heading)
        if capture:
            # A single unreadable icon at the opening transition must not
            # turn a latched run into a walk for the entire map interval.
            if sprint is not None:
                self.last_sprint, self.sprint_time = sprint, now
            elif now - self.sprint_time < 2 * HUD_SAMPLE_INTERVAL:
                sprint = self.last_sprint
            raw_stamina, raw_load = raw
            stamina = self.stamina.update(raw_stamina)
            load = self.load.update(raw_load, now)
            blocked = None
            if image is None:
                self.previous = None
                self.contact.reset()
                blocked = False
            elif self.previous is not None:
                old, angle, then, old_keys = self.previous
                stable = (heading is not None and angle is not None
                          and abs((heading-angle+180)%360-180) < 3 and now-then < 0.35)
                result = self.contact.update(old, image, now-then, movement_input=moving and keys==old_keys,
                                             view_stable=stable)
                if result.state != sensors.ContactState.UNKNOWN:
                    blocked = result.state == sensors.ContactState.WALL
            if image is not None:
                self.previous = image, heading, now, keys
            self.next_capture = now + HUD_SAMPLE_INTERVAL
            exhausted = None if stamina == sensors.StaminaState.UNKNOWN else stamina == sensors.StaminaState.NEAR_EMPTY
            self.engine.observe(self.token, now, MotionObservation(
                self.last_heading, exhausted, aroma[0], aroma[1], blocked, sprint_active=sprint,
                encumbrance=EncumbranceState(category=load, upgrade_level=self.options.upgrade_level),
                skill_state=SkillState(treasure_route=self.options.role == "sage" and self.options.treasure_route)))
        self.actions.update(self.engine, self.token, now, keys, sampled=capture, extras=extras, aroma=active)
        # A poll has one timestamp. Resolve its direction, gait and HUD before
        # taking the jump edge, regardless of set iteration order.
        if "SPACE" in changes:
            self.engine.key_event(self.token, now, "SPACE", "SPACE" in keys)
        self.engine.advance(self.token, now)
        self.history.append((now, self.engine.position))
        return self.pose()


class PlayerLiveTracker(QObject):
    changed = Signal()
    statusChanged = Signal()
    delivered = Signal(object)

    def __init__(self, parent=None, sampler=None, config=None):
        super().__init__(parent)
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="player-roi")
        self.sampler = sampler or NativeSampler()
        self.config = config if config is not None else ReckoningConfig()
        self.options = TrackingOptions(faction=self.config.faction)
        self.session = self.frame = self.pose = self.pending = None
        self.marker = {}
        self._status = "waiting-for-anchor"
        self.cancel = Event()
        self.anchor_cancel = Event()
        self.hwnd = 0
        self.running = self.ready = self.closed = False
        self.map_open = False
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

    @property
    def enabled(self):
        return self.options.enabled

    def configure(self, values):
        """Return whether the coordinator should look for a fresh anchor."""
        options = TrackingOptions.from_settings(values)
        if self.closed or options == self.options:
            return False
        restart = (options.enabled, options.faction) != (self.options.enabled, self.options.faction)
        self.options = options
        if restart:
            self.clear("waiting-for-anchor")
            return self.enabled
        if self.session is not None:
            self.pool.submit(self.session.configure, options)
        return False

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
        self._set_status(reason if self.enabled else "disabled")

    def sync(self, sheet, hwnd, running, source=None):
        if self.closed or not self.enabled:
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
            config = replace(self.config, faction=self.options.faction)
            self.session = TrackingSession(ctx, self.sampler, config, self.options)
        self.hwnd, self.bridge = hwnd, sheet["playerDisplayBridge"]
        self.height, self.width = sheet["pixels"].shape[:2]
        if source and self.frame != source[0]:
            # Serialize the fix behind the previous tick without dropping
            # held keys or the motion history needed to date the correction.
            self.timer.stop()
            self.cancel.set()
            self.cancel = Event()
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
        map_open = self.map_open
        self.pending = token
        def work():
            try:
                pose = session.tick(hwnd, monotonic(), token.is_set, map_open=map_open)
                reason = ("foreground-lost" if pose is None else
                          "tracking-wall-unknown" if session.engine.wall_collision_unknown else "tracking")
            except Exception as exc:
                session.reset_inputs(True)
                pose = session.pose()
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
