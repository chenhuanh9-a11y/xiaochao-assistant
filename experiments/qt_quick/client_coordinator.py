"""Qt-owned live commands, display delivery and ordered shutdown."""
from __future__ import annotations
from copy import deepcopy
import ctypes
from ctypes import wintypes
import os
import json
import math
from pathlib import Path
import threading
import time
from PySide6.QtCore import QObject, Property, QTimer, QUrl, Qt, Signal, Slot
from PySide6.QtGui import QGuiApplication, QImage
from PySide6.QtQuick import QQuickImageProvider
from client_paths import APP_ROOT, WORK_ROOT
import sys
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))
from reference_position_editor import ReferencePositionEdit
from client_problem_messages import operation_problem, user_floor_layer
from client_fit_reporting import RETRY_REASONS, reportable_opening_reason
from client_input_diagnostics import InputDiagnostics, map_attempt
from client_manual_map import MANUAL_PICKER_ACTION, normalize_selection_mode
from season_context import SEASONS, season_label, normalize_season, context_key, selected_profile, CONTEXTS, get_context


def _presentation_error_details(error):
    details = getattr(error, "diagnostics", None)
    return str(error) + ("\n" + json.dumps(details, ensure_ascii=False) if details else "")


def _aligned_material_scope(payload):
    """Content scope, deliberately separate from per-frame live authorization."""
    return tuple(deepcopy(payload.get(key)) for key in
                 ("roundId", "season", "mode", "profileId", "mapId", "floor", "resourceIdentity",
                  "routeWidth", "routeHeight"))


class LiveImages(QQuickImageProvider):
    """Source, staged target and reference images, bounded without disk encoding."""
    def __init__(self):
        super().__init__(QQuickImageProvider.Image)
        self._lock = threading.RLock()
        self._images = {}
        self._staged_key = None
        self._material = None
        self._staged_material = None

    def publish(self, key, pixels, *, material_scope=None):
        import numpy as np
        # Check the pixel bound before making a contiguous/conversion copy.
        pixels = np.asarray(pixels)
        if pixels.ndim != 3 or pixels.shape[2] != 4 or pixels.shape[0] * pixels.shape[1] > 20_000_000:
            raise ValueError("Invalid RGBA display payload")
        pixels = np.ascontiguousarray(pixels, dtype=np.uint8)
        view = QImage(pixels.data, pixels.shape[1], pixels.shape[0], pixels.strides[0], QImage.Format_RGBA8888)
        with self._lock:
            # Frame grants expire independently of immutable display pixels.
            # Reusing a *material* URL never reuses its authorization token,
            # geometry or ACK. Compare bytes too: resource names alone cannot
            # prove that a changed author layer contains the same image.
            if (material_scope is not None and not str(key).startswith("pending:")
                    and self._material is not None):
                scope, previous_key = self._material
                if (scope == material_scope and previous_key in self._images
                        and self._images[previous_key] == view):
                    return "image://live/" + previous_key
        # Keep the one necessary ownership copy: external NumPy memory may be
        # modified/released after publish. Do not allocate it for equal material.
        image = view.copy()
        with self._lock:
            if str(key).startswith("reference:"):
                self._images = {name:value for name,value in self._images.items()
                                if not name.startswith("reference:")}
            self._images.pop(str(key), None)
            self._images[str(key)] = image
            if str(key).startswith("pending:"):
                self._staged_key = str(key)
                self._staged_material = (deepcopy(material_scope), str(key)) if material_scope is not None else None
            elif material_scope is not None:
                self._material = (deepcopy(material_scope), str(key))
            while len(self._images) > (3 if self._staged_key else 2):
                self._images.pop(next(name for name in self._images if not name.startswith("reference:")))
        return "image://live/" + str(key)

    def finish_staging(self, token, accepted):
        key = "pending:" + str(token)
        with self._lock:
            if self._staged_key != key:
                return
            self._staged_key = None
            if not accepted:
                self._images.pop(key, None)
            elif self._staged_material is not None:
                self._material = self._staged_material
            self._staged_material = None
            while len(self._images) > 2:
                self._images.pop(next(name for name in self._images if not name.startswith("reference:") and name != key))

    def requestImage(self, identifier, size, requestedSize):
        with self._lock:
            # A distinct QImage value shares our immutable Qt-owned pixels.
            # Qt detaches on writes; eviction/clear cannot invalidate the value
            # held by a render consumer. Returning the same Python object would
            # not provide this isolation, and .copy() needlessly duplicates it.
            image = QImage(self._images.get(identifier, QImage()))
        if size is not None:
            size.setWidth(image.width()); size.setHeight(image.height())
        return image

    def clear(self):
        with self._lock:
            self._images.clear()
            self._staged_key = None
            self._material = self._staged_material = None

    def clear_aligned(self):
        with self._lock:
            self._images = {key:value for key,value in self._images.items() if key.startswith("reference:")}
            self._staged_key = None
            self._material = self._staged_material = None

    def clear_reference(self):
        with self._lock:
            self._images = {key:value for key,value in self._images.items() if not key.startswith("reference:")}


def game_window_rows():
    """Read only matching game-window metadata, on an explicit user request."""
    if os.name != "nt":
        return []
    import psutil
    from identityv_live_mvp import identityv_window_identity_is_allowed
    from client_region_capture import client_capture_context
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.IsWindowVisible.restype = wintypes.BOOL
    user.IsIconic.argtypes = [wintypes.HWND]
    user.IsIconic.restype = wintypes.BOOL
    user.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user.GetWindowTextLengthW.restype = ctypes.c_int
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    rows = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    @callback_type
    def callback(hwnd, extra):
        try:
            if not user.IsWindowVisible(hwnd):
                return True
            length = user.GetWindowTextLengthW(hwnd)
            if not length:
                return True
            buffer = ctypes.create_unicode_buffer(min(length + 1, 1025))
            user.GetWindowTextW(hwnd, buffer, len(buffer))
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            process = psutil.Process(pid.value)
            if process.name().casefold() != "dwrg.exe":
                return True
            if not identityv_window_identity_is_allowed(buffer.value, process.exe()):
                return True
            row = dict(hwnd=str(int(hwnd)), title=buffer.value, pid=int(pid.value),
                       processCreateTime=process.create_time(), executable=process.exe())
            if user.IsIconic(hwnd):
                # A minimized game is still the same game: keep it listed so an
                # existing binding and round survive; geometry is read once it is
                # restored (a minimized window has no client area to read).
                rows.append(dict(row, minimized=True, width=0, height=0, dpi=0, clientBounds=None))
                return True
            context = client_capture_context(int(hwnd))
            rows.append(dict(row, minimized=False,
                             width=context.full_client_size[0], height=context.full_client_size[1],
                             dpi=context.dpi, clientBounds=list(context.client_screen_bounds)))
        except (OSError, ValueError, psutil.Error):
            pass
        return True
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.EnumWindows(callback, 0)
    return rows


def another_assistant_running():
    """Only known assistant executable names; no command lines or foreign data."""
    import psutil
    for process in psutil.process_iter(["pid", "name"]):
        try:
            if process.info["pid"] != os.getpid() and (process.info.get("name") or "").casefold() in {
                    "星图.exe", "第五人格小助手.exe", "第五人格小抄助手.exe", "xingtuqtclienttest.exe"}:
                return True
        except (psutil.Error, OSError):
            continue
    return False


class ClientCoordinator(QObject):
    changed = Signal()
    pageRequested = Signal(str)
    quitRequested = Signal()
    runtimeEvent = Signal(object)
    controlVisibilityChanged = Signal(bool, str)
    errorReported = Signal(object)
    traceReported = Signal(object)
    lifecycleEvent = Signal(object)
    notificationRequested = Signal(str, str, str)

    def __init__(self, *, backend, settings, resources, session, windows, native_input,
                 capture, runtime, images, window_catalog=game_window_rows):
        super().__init__()
        self.backend, self.settings, self.resources = backend, settings, resources
        self.session, self.windows, self.input = session, windows, native_input
        self.capture, self.runtime, self.images = capture, runtime, images
        self._manual_map_picker = None
        self._diagnostics = getattr(runtime, "_diagnostics", None)
        self._catalog = window_catalog
        self._window_rows = []
        self._automatic_live = window_catalog is game_window_rows
        self._binding_identity = None
        from client_window_binding import probe_game_binding
        self._binding_probe = probe_game_binding
        self._binding_suspended = self._binding_resume_pending = False
        self._input_diagnostics = InputDiagnostics(self.traceReported.emit)
        self._last_catalog_notice = None
        self._last_round_active = False
        self._last_prepared_round = None
        self._last_round_preparing = False
        self._notified = set()
        self._private_experiment_notice_state = None
        self._bound = ""
        self._message = "选择游戏窗口后，再按需启用实时功能"
        self._reference = {}
        from player_live_tracker import PlayerLiveTracker
        self._player_tracker = PlayerLiveTracker(self)
        self._player_tracker.configure(settings.persistedValues)
        self._focus_notice = ""
        self._aligned = {}
        self._pending_aligned = {}
        self._accepted_material = {}
        self._last_material_ack = None
        from route_display_notice import FallbackNoticeTracker
        self._fallback_notices = FallbackNoticeTracker()
        self._edit = None
        self._before_edit = None
        self._edit_generation = 0
        self._reference_clickthrough = True
        self._reference_placement_signature = None
        self._reference_preview_provider = None
        self._reference_preview_context = None
        self._saving_position = False
        self._last_render_token = None
        values = settings.persistedValues
        mode = values.get("gameMode", "nightmare")
        self._applied_context = self._settings_context(values)
        self._pending_context = None
        self._pending_display_refresh = False
        self._route_point_numbers = values.get("routePointNumbers", False)
        self._map_landmarks = self._landmark_signature(values)
        self._binding_signature = (values.get("hotkey"), tuple(values.get("actionHotkeys", ())))
        from client_input import NativeWindowAPI
        self._native_windows = NativeWindowAPI()
        self._closed = False
        self._text_entry = False
        self._shortcut_recording = bool(settings.shortcutRecording)
        self._requested_action = ""
        self._map_input_sequence = 0
        self._last_manual_floor_observation_at = float("-inf")
        self._map_resource_notified = set()
        self._focus_loss_map_sequence = None
        self._pointer_drag = None
        self._pointer_floor_gesture = None
        self._pointer_sequence = 0
        self._waiting_foreground = False
        self._map_was_open = False
        self._main_recapture_active = False
        self._closing = False
        self._close_ready = False
        self._last_close_wait = None
        from client_game_focus import GameFocusService
        self._game_focus = GameFocusService(lambda: int(self._bound) if self._bound else None,
            is_closed=lambda: self._closed or self._closing, parent=self)
        self.close_writers = ()
        self._close_timer = QTimer(self)
        self._close_timer.setInterval(40)
        self._close_timer.timeout.connect(self._finish_close)
        self._material_timer = QTimer(self)
        self._material_timer.setSingleShot(True)
        self._material_timer.setInterval(5000)
        self._material_timer.timeout.connect(lambda: self._cancel_pending_material("target-material-timeout"))
        self._discovery_timer = QTimer(self)
        self._discovery_timer.setInterval(750)
        self._discovery_timer.timeout.connect(self._discover_game)
        self._startup_timer = QTimer(self)
        self._startup_timer.setSingleShot(True)
        self._startup_timer.timeout.connect(self.startLiveServices)
        settings.setModeChangeGuard(lambda: not self._game_context_locked())
        settings.changed.connect(self._draft_changed)
        settings.saved.connect(self._settings_saved)
        settings.saved.connect(self._player_settings_saved)
        settings.controlsVisibilitySaveFailed.connect(self._controls_save_failed)
        settings.shortcutRecordingChanged.connect(self._set_shortcut_recording)
        session.changed.connect(self._session_changed)
        session.contextFinished.connect(self._context_finished)
        session.actionRequested.connect(self._action_requested)
        session.siblingRegistryValidated.connect(self._sibling_registry_validated)
        resources.resourcesChanged.connect(self._resources_changed)
        resources.changed.connect(self._resource_readiness_changed)
        native_input.actionTriggered.connect(self._native_action)
        self._ordered_map_input = True
        native_input.mapInputRequested.connect(self._map_input_requested)
        native_input.setOrderedMapInputEnabled(True)
        native_input.setGamePointerContextProvider(runtime.game_floor_click_context)
        native_input.gamePointerEvent.connect(self._game_pointer_event)
        native_input.changed.connect(self.changed)
        native_input.changed.connect(self._input_changed)
        self._foreground_timer = QTimer(self)
        self._foreground_timer.setInterval(100)
        self._foreground_timer.timeout.connect(self._watch_foreground)
        self._foreground_timer.start()
        self._context_timer = QTimer(self)
        self._context_timer.setInterval(10)
        self._context_timer.timeout.connect(self._try_apply_context)
        self._tracking_timer = QTimer(self)
        self._tracking_timer.setInterval(200)
        self._tracking_timer.timeout.connect(self._track_map)
        self._tracking_timer.start()
        self.runtimeEvent.connect(self._on_runtime_event, Qt.QueuedConnection)
        self.runtime.set_event_callback(self.runtimeEvent.emit)
        if self._automatic_live:
            self._startup_timer.start(0)

    message = Property(str, lambda s: s._message, notify=changed)
    gameWindows = Property("QVariantList", lambda s: deepcopy(s._window_rows), notify=changed)
    boundWindow = Property(str, lambda s: s._bound, notify=changed)
    referenceData = Property("QVariantMap", lambda s: dict(s._reference), notify=changed)
    playerTracker = Property(QObject, lambda s: s._player_tracker, constant=True)
    referenceEditing = Property(bool, lambda s: s._edit is not None, notify=changed)
    alignedData = Property("QVariantMap", lambda s: dict(s._aligned), notify=changed)
    pendingAlignedData = Property("QVariantMap", lambda s: dict(s._pending_aligned), notify=changed)
    inputEnabled = Property(bool, lambda s: s.input.enabled, notify=changed)
    closing = Property(bool, lambda s: s._closing, notify=changed)
    closeReady = Property(bool, lambda s: s._close_ready, notify=changed)
    textEntryActive = Property(bool, lambda s: s._text_entry or s._shortcut_recording, notify=changed)

    def _trace(self, stage, *, state=None, payload=None, reason="", window=None, **extra):
        data = payload or state or {}
        row = dict(role="presentation", stage=stage, reason=reason,
                   season=data.get("season", "s0"), contextKey=data.get("contextKey"), mode=data.get("mode"), groupid=data.get("groupId"),
                   identityPhase=data.get("identityPhase"), provisional=data.get("provisional"),
                   durablemap=data.get("durableMapId", data.get("mapId")), floor=data.get("floor"),
                   round=data.get("roundId"), cycle=data.get("cycleId"), frame=data.get("frameId"),
                   generation=data.get("generation"), token=data.get("token"))
        if window is not None:
            row["window"] = window
        row.update(extra)
        if self._diagnostics is not None and stage in {"clear", "drop", "publish", "surface-state", "publish-transform"}:
            surface = window or {}
            self._diagnostics.record("presentation-" + stage, reason=reason,
                token=data.get("token"), frameId=data.get("frameId"), floor=data.get("floor"),
                imageStatus=surface.get("imageStatus"), visible=surface.get("visible"),
                materialReady=surface.get("materialReady"))
        self.traceReported.emit(row)

    @Slot(str, "QVariantMap")
    def reportPresentation(self, name, details):
        if name not in {"aligned", "reference"} or self._closed:
            return
        data = self._aligned if name == "aligned" else self._reference
        self._trace("surface-state", payload=data, window=dict(details, name=name))
        if name == "reference" and data and not self._closing:
            self._restore_reference_placement(details.get("preferredSize"))
        if name == "aligned" and not self._closing:
            self._accept_current_material(data, details)
        if (details.get("imageStatus") == "error" and details.get("visible")
                and details.get("sourceMatchesPayload", True) and not self._closing):
            key = ("surface-error", name, data.get("key", data.get("token")))
            if key not in self._notified:
                self._notified.add(key)
                summary = "地图图像读取失败，详细原因已保存在帮助页的“最近问题”。"
                self.errorReported.emit(dict(title="地图显示未完成", summary=summary,
                    raw=str(details), phase="presentation", action=name, kind="error"))
                self.notificationRequested.emit("地图显示未完成", summary, "error")

    def _accept_current_material(self, data, details):
        """Image readiness acknowledges material only, never identity or a pose."""
        token = data.get("token")
        if (not token or details.get("token") != token or not details.get("visible")
                or details.get("materialReady") is not True
                or details.get("sourceMatchesPayload") is not True
                or details.get("validPayload") is not True or not data.get("liveAuthorization")):
            return
        current = self.runtime.render_payload(token)
        if not current or current.get("token") != token or not current.get("liveAuthorization"):
            return
        geometry = details.get("geometry", ())
        import math
        expected = (data.get("originX"), data.get("originY"),
                    math.ceil(data["clientWidth"] / data["deviceScale"]),
                    math.ceil(data["clientHeight"] / data["deviceScale"]))
        if len(geometry) != 4 or any(not isinstance(a, (int, float)) or not math.isfinite(a)
                                    or abs(a-b) > 1 for a,b in zip(geometry, expected)):
            return
        if self._last_material_ack != token:
            receipt = self.runtime.acknowledge_render_material(token)
            if receipt.get("success"):
                self._last_material_ack = token
                if self._automatic_live:
                    self._sync_player(*self.runtime.player_reference_state())
        if current.get("provisional") or current.get("previewOnly"):
            return
        from route_display_notice import DisplayNoticeContext
        def context(payload):
            return DisplayNoticeContext((payload.get("season", "s0"), payload.get("roundId")), payload.get("mode"),
                payload.get("mapId"), payload.get("floor"), repr(payload.get("resourceIdentity")),
                (payload.get("season", "s0"), payload.get("cycleId"), payload.get("frameId"), payload.get("generation")))
        self._fallback_notices.begin_round((current.get("season", "s0"), current.get("roundId")))
        notice = self._fallback_notices.consume(context(data), context(current),
            display_kind=current.get("displayKind", ""), author_status=current.get("authorStatus", "none"),
            current_commit=True)
        if notice:
            self.notificationRequested.emit("地图显示已就绪", notice, "info")

    def _cancel_pending_material(self, reason):
        pending = self._pending_aligned
        self._pending_aligned = {}
        self._material_timer.stop()
        if pending:
            result = self.runtime.acknowledge_sibling(pending["token"], False, reason=reason)
            self.images.finish_staging(pending["token"], False)
            self._trace("sibling-material-rejected", payload=pending, reason=reason)
            if reason == "target-material-timeout":
                self._report_display_failure(pending, reason, reason)
                if not result.get("sourceRetained"):
                    self._present_runtime_state(self.runtime.snapshot(), trigger="sibling-source-expired")
            self.changed.emit()

    def _prepare_sibling_material(self, event):
        token = event.get("token")
        payload = self.runtime.pending_sibling_payload(token) if token else None
        if not payload or not payload.get("liveAuthorization"):
            self._trace("drop", payload=event, reason="pending-sibling-not-current-live")
            return
        if self._pending_aligned.get("token") == token:
            return
        self._cancel_pending_material("target-material-replaced")
        public = {key: value for key, value in payload.items() if key != "pixels"}
        try:
            self._convert_client_geometry(public)
            path = public.pop("routePath", None)
            if path:
                public["routeUrl"] = QUrl.fromLocalFile(str(path)).toString()
            elif payload.get("pixels") is not None:
                public["routeUrl"] = self.images.publish("pending:" + str(token), payload["pixels"],
                                                        material_scope=_aligned_material_scope(payload))
            else:
                raise ValueError("target-route-material-unavailable")
        except (OSError, ValueError) as error:
            result = self.runtime.acknowledge_sibling(token, False, reason="target-material-invalid")
            self._trace("sibling-material-rejected", payload=payload, reason="target-material-invalid",
                        diag=dict(error=str(error)))
            self._report_display_failure(payload, "target-material-invalid", _presentation_error_details(error))
            if not result.get("sourceRetained"):
                self._present_runtime_state(self.runtime.snapshot(), trigger="sibling-source-expired")
            return
        self._pending_aligned = public
        self._material_timer.start()
        self._trace("sibling-material-loading", payload=public)
        self.changed.emit()

    @Slot(str, bool)
    def acceptSiblingMaterial(self, token, accepted):
        pending = self._pending_aligned
        if self._closed or self._closing or not pending or pending.get("token") != token:
            return
        self._material_timer.stop()
        result = self.runtime.acknowledge_sibling(
            token, bool(accepted), reason="target-material-ready" if accepted else "target-material-rejected")
        self._pending_aligned = {}
        committed = bool(accepted and result.get("success"))
        if committed:
            self._accepted_material = pending
            self._present_runtime_state(self.runtime.snapshot(), trigger="sibling-material-accepted")
            if not self.session.busy:
                self.session.refreshRuntime()
        else:
            self._trace("sibling-material-rejected", payload=pending,
                        reason=result.get("reason", "target-material-rejected"))
            if not accepted:
                self._report_display_failure(pending, "target-material-rejected", "Target Image rejected the route material")
            if not result.get("sourceRetained"):
                self._present_runtime_state(self.runtime.snapshot(), trigger="sibling-source-expired")
        self.images.finish_staging(token, committed)
        self.changed.emit()

    @Slot(str, dict)
    def _sibling_registry_validated(self, token, receipt):
        pending = self._pending_aligned
        if (self._closed or self._closing or not pending or pending.get('token') != token
                or not pending.get('registryCheckPending')):
            return
        self._finish_sibling_material(token, bool(receipt.get('success')),
                                     reason=receipt.get('reason', 'registered-group-resource-unavailable'))

    def _finish_sibling_material(self, token, accepted, *, reason):
        pending = self._pending_aligned
        if self._closed or self._closing or not pending or pending.get('token') != token:
            return
        self._material_timer.stop()
        result = self.runtime.acknowledge_sibling(token, bool(accepted), reason=reason)
        self._pending_aligned = {}
        committed = bool(accepted and result.get("success"))
        if committed:
            self._accepted_material = pending
            self._present_runtime_state(self.runtime.snapshot(), trigger="sibling-material-accepted")
        else:
            self._trace("sibling-material-rejected", payload=pending,
                        reason=result.get("reason", "target-material-rejected"))
            if not accepted and reason == 'target-material-rejected':
                self._report_display_failure(pending, "target-material-rejected", "Target Image rejected the route material")
            if not result.get("sourceRetained"):
                self._present_runtime_state(self.runtime.snapshot(), trigger="sibling-source-expired")
        if not self.session.busy:
            self.session.refreshRuntime()
        self.images.finish_staging(token, committed)
        self.changed.emit()

    @staticmethod
    def _is_package_season(state):
        return (state or {}).get("season", "s0") != "s0"

    def _manual_floor_observation_ready(self, state):
        """A narrow manual identity capability, never global live readiness."""
        return bool(self._is_package_season(state) and state.get("roundActive")
                    and state.get("manualAlignmentSession") and state.get("mapId")
                    and state.get("automaticFloorObservationAvailable")
                    and not self._pending_context and not state.get("contextPending")
                    and not self.resources.busy and not self.resources.pendingKind
                    and not state.get("resourceLocked")
                    and not self.session.snapshot.get("resourceLocked")
                    and not self.session.snapshot.get("contextPending"))

    @staticmethod
    def _native_candidate_preview_ready(state):
        return (state.get("nativeCandidatePreviewAvailable") is True
                and not state.get("manualAlignmentSession"))

    def _map_resource_problem(self, state=None, *, allow_manual_floor=False):
        """Cached readiness only: never read or prepare resources on input/UI."""
        state = self.session.snapshot if state is None else state
        mode = state.get("mode", self._applied_context[0])
        season = state.get("season", "s0")
        if self._pending_context or state.get("contextPending"):
            return ((mode, "context-pending"), "正在切换地图资源，请稍后再打开地图")
        from season_context import is_retired_mode, RETIRED_MODE_MESSAGE
        if is_retired_mode(mode, season):
            return ((season, mode, "retired-mode"), RETIRED_MODE_MESSAGE)
        if not get_context(context_key(mode, season)).registered:
            return ((season, mode, "season-resources-unregistered"), f"{season_label(season)} 地图资源尚未登记，暂不能开始识别")
        if self.resources.busy or self.resources.pendingKind or state.get("resourceLocked"):
            return ((mode, "resource-operation"), "正在更新地图资源，请等待资源操作完成后再打开地图")
        report = (state.get("savedFrameCapabilities") or {}).get(mode) or {}
        candidate_ready = (report.get('dataReady') is True
            and season == 's0' and state.get('candidateStructureAvailable') is True
            and not state.get('manualAlignmentSession')) or self._native_candidate_preview_ready(state)
        reason = str(report.get("reason") or state.get("liveUnavailableReason") or "")
        if reason == "resource-validation-pending" or state.get("pendingAction") == "inspect_engine_resources":
            return ((mode, "resource-validation-pending"), "正在校验地图识别资源，请稍后再打开地图")
        if report.get("available") is False and not candidate_ready:
            if report.get('dataReady') is True and report.get('rankReady') is False:
                return ((season, mode, 'recognition-data-only'),
                    f"{season_label(season)} 地图数据已就绪，识别功能尚未开放，暂不能开始识别")
            label = {"difficulty2": "普通模式", "difficult": "困难模式", "nightmare": "噩梦模式"}.get(mode, "当前模式")
            if "missing-resource:" in reason or "FileNotFoundError" in reason:
                summary = f"{label}缺少地图识别资源，请到地图资源页补齐或重新导入资源"
            else:
                summary = f"{label}地图识别资源未通过校验或无法读取，请到地图资源页检查并重新导入"
            return ((mode, reason), summary)
        if (not report.get("liveReady", season == "s0")
                and not (allow_manual_floor and self._manual_floor_observation_ready(state))
                and not candidate_ready):
            gaps = ";".join(report.get("liveGaps", ())) or "season-live-contract-unavailable"
            summary = (f"{season_label(season)} 地图数据可读取，实时识别尚未完成验证，暂不能开始识别"
                       if season == "s0" else
                       f"{season_label(season)} 生产结构资源可离线读取，楼层控件尚未完成验证，暂不能开始实机识别")
            return ((season, mode, gaps), summary)
        return None

    def _show_map_resource_problem(self, problem):
        key, self._message = problem
        if key not in self._map_resource_notified:
            self._map_resource_notified.add(key)
            self.notificationRequested.emit("地图资源未就绪", self._message, "warning")
        self.changed.emit()

    @Slot()
    def _resource_readiness_changed(self):
        if self._closing or self._closed:
            return
        if self.resources.busy or self.resources.pendingKind:
            self._player_tracker.clear()
        # A ready interval rearms an identical later reason. Repeated reads or
        # key presses within the same unavailable interval cannot spam toasts.
        if self._map_resource_problem() is None:
            self._map_resource_notified.clear()
        self.changed.emit()

    def _status_text(self):
        if self._focus_notice:
            return self._focus_notice
        state = self.session.snapshot
        resource_problem = self._map_resource_problem(state, allow_manual_floor=True)
        if resource_problem is not None:
            return resource_problem[1]
        if self.session.busy and state.get("pendingAction") != "refresh_map":
            return {"inspect_engine_resources": "正在准备识别资源…", "start_round": "正在准备本局…"}.get(self._requested_action, "正在核对地图与位置…")
        receipt = state.get("lastReceipt", {})
        if receipt.get("success") is False and not receipt.get("fitReportingDeferred"):
            reason = str(receipt.get("reason", ""))
            if "capture" in reason:
                return "截图暂不可用，请检查游戏前台与窗口尺寸后重新连接"
            if "map" in reason:
                return "尚未看到稳定的地图画面，打开地图后可重试"
            return "本次核对未完成，可查看诊断信息后重试"
        if state.get("fitReportingWaiting"):
            return "正在继续核对地图位置，请保持地图打开"
        if state.get("roundActive"):
            return "当前地图位置已核对" if state.get("displayAuthorized") else "本局已开始，切回游戏并打开地图"
        return "已准备本局，等待游戏窗口并打开地图" if state.get("roundPreparing") else "游戏窗口已连接，可以开始本局" if self._bound else "可先准备本局，启动游戏并打开地图后开始"

    runtimeStatus = Property(str, _status_text, notify=changed)

    @Slot(object)
    def _cancel_session_frame(self, reason):
        self.session.cancelPending(reason)

    def _clear_focus_return_plan(self):
        self._waiting_foreground = False
        self._map_was_open = False
        self._focus_loss_map_sequence = None

    def _reset_map_input(self, reason, *, open_intent=False):
        self.runtime.cancel_map_open_recovery(reason)
        if reason != "foreground-lost":
            # Only the first focus loss preserves a same-round return plan.
            self._clear_focus_return_plan()
        self._cancel_pointer_drag(reason)
        self.input.resetMapInput(bool(open_intent))

    def _close_map_from_input(self, payload):
        # Close is an urgent lifetime boundary, not an idempotent queued job.
        # Retain the independently correct static reference and this round's ID.
        state = self.runtime.snapshot()
        self._trace("close-input", state=state, reason=payload.get("inputSource", "map-key"),
            diag=dict(inputSource=payload.get("inputSource", "map-key"),
                inputSequence=payload.get("inputSequence"), pointerSequence=payload.get("pointerSequence"),
                inputCreatedAt=payload.get("inputCreatedAt")))
        if self._diagnostics is not None:
            self._diagnostics.record("close-input", source=payload.get("inputSource", "map-key"),
                inputAt=payload.get("inputCreatedAt"), sequence=payload.get("inputSequence"))
        self._reset_map_input("map-closed")
        self._revoke_runtime("map-closed")
        self._cancel_session_frame("map-closed")
        self._map_was_open = False
        self.session.refreshRuntime()
        self.session.dispatchWithPayload("close_map", dict(payload, openIntent=False))

    def _map_round_ready(self, *, opening=True):
        state = self.session.snapshot
        current = self.runtime.snapshot()
        active = current.get("roundActive", state.get("roundActive", False))
        preparing = current.get("roundPreparing", state.get("roundPreparing", False))
        pending = state.get("pendingAction", "") if self.session.busy else ""
        if pending in {"start_round", "prepare_manual_alignment"}:
            message = "正在准备本局，完成后请重新打开游戏地图"
        elif pending in {"end_round", "stop_round", "reset_round", "cancel", "toggle_round"}:
            message = "正在切换本局状态，完成后请重新打开游戏地图"
        elif active or preparing:
            return True
        else:
            # Outside a round, pass-through map keys are deliberately silent.
            # Preserve the input phase, previews and any existing status/error.
            return False
        # The pass-through key still changed the game's map while our round
        # work was idle/pending. Preserve that physical phase: its next G is
        # a close, not a new open. Escape already records a close in the input
        # owner. Refusing round work proves neither visual open nor closed.
        # Do not cancel explicit start/end, reset recovery, or clear previews.
        self._message = message
        key = ("map-round-not-ready", current.get("roundId", state.get("roundId")), pending)
        if opening and key not in self._notified:
            self._notified.add(key)
            self.notificationRequested.emit("请等待本局状态更新", message, "info")
        self.changed.emit()
        return False

    @Slot(object)
    def _map_input_requested(self, event):
        if self._closing or self._closed or not isinstance(event, dict):
            return
        sequence, opening = event.get("sequence"), event.get("openIntent")
        created = event.get("createdAt")
        if (type(sequence) is not int or sequence <= self._map_input_sequence
                or type(opening) is not bool or isinstance(created, bool)
                or not isinstance(created, (int, float)) or not math.isfinite(created)
                or not self._bound or event.get("hwnd") != int(self._bound)):
            return
        try:
            if self._native_windows.foreground_window() != int(self._bound):
                return
        except OSError:
            return
        self._map_input_sequence = sequence
        # Only the already-accepted game action, never raw keys or other apps.
        # Sequence participates in dedup; the existing bounded writer owns IO.
        try:
            input_state = self.session.snapshot
            self._trace("map-input", state=input_state, role="input", reason="map-input-accepted",
                decision=dict(inputSequence=sequence),
                diag=dict(inputSequence=sequence, openIntent=opening, inputCreatedAt=created,
                    inputSource=event.get("source") if event.get("source") in {"hotkey", "escape"} else "map-key",
                    state=InputDiagnostics._state(input_state)))
        except Exception:
            pass  # Optional diagnostic delivery cannot swallow the accepted action.
        if not self._map_round_ready(opening=opening):
            return
        self.runtime.cancel_map_open_recovery("new-map-input")
        if self._diagnostics is not None:
            self._diagnostics.record("map-input", source=event.get("source", "map-key"),
                inputAt=created, sequence=sequence, openIntent=opening)
        # A new physical edge supersedes an older focus-return capture plan.
        self._waiting_foreground = False
        self._map_was_open = False
        payload = dict(inputSequence=sequence, openIntent=opening,
                       inputCreatedAt=created, inputSource=event.get("source", "hotkey"))
        if not opening:
            self._close_map_from_input(payload)
        else:
            state = self.session.snapshot
            manual_floor = self._manual_floor_observation_ready(state)
            problem = self._map_resource_problem(state, allow_manual_floor=manual_floor)
            if problem is not None:
                # Reject this opening edge before dispatch, while preserving
                # sequence identity. The next physical edge must retry opening,
                # not close a map that was never accepted.
                self._reset_map_input("map-input-resources-unready")
                self._show_map_resource_problem(problem)
                return
            self._map_resource_notified.clear()
            self._cancel_pointer_drag("map-key-open")
            self._revoke_runtime("map-key-open")
            # Runtime may activate only an explicitly prepared round here.
            # Distinct sequence payloads cannot be swallowed by Session dedup.
            self.session.dispatchWithPayload("fit_manual_frame" if manual_floor else "map",
                dict(payload, s1OpenEdge=True) if manual_floor else payload)

    @staticmethod
    def _pointer_context_fields(context):
        return {key: value for key, value in context.items() if key != "createdAt"}

    def _cancel_pointer_drag(self, reason):
        self._pointer_floor_gesture = None
        drag, self._pointer_drag = self._pointer_drag, None
        if drag is None:
            return
        try:
            self.runtime.observe_game_drag(dict(phase="cancel", gestureId=drag["gestureId"], context=drag["context"], reason=reason))
        except (OSError, ValueError, TypeError, KeyError) as error:
            self._trace("drag-cancel-rejected", reason=reason, diag=dict(error=str(error)))

    def _floor_click_refresh_action(self):
        def pick(state):
            if self._native_candidate_preview_ready(state):
                return "observe_candidate_floor"
            if self._is_package_season(state) and self._manual_floor_observation_ready(state):
                return "observe_manual_floor"
            return "refresh_map"
        state = self.session.snapshot
        preferred = pick(state)
        if preferred not in state.get("availableCommands", ()):
            self.session.refreshRuntime()
            state = self.session.snapshot
            preferred = pick(state)
        return preferred if preferred in state.get("availableCommands", ()) else None

    def _dispatch_floor_click_refresh(self, event):
        action = self._floor_click_refresh_action()
        if action is not None:
            self.session.dispatchWithPayload(action, dict(
                floorClickSequence=event.get("sequence"), floorClickCreatedAt=event.get("createdAt")))

    @Slot(object)
    def _game_pointer_event(self, event):
        if self._closing or self._closed or not isinstance(event, dict):
            return
        phase, gesture = event.get("phase"), event.get("gestureId")
        if phase == "cancel":
            if self._pointer_floor_gesture and gesture == self._pointer_floor_gesture.get("gestureId"):
                self._pointer_floor_gesture = None
            if self._pointer_drag and gesture == self._pointer_drag["gestureId"]:
                self._cancel_pointer_drag(event.get("reason", "pointer-cancelled"))
            return
        sequence = event.get("sequence")
        if (phase not in {"down", "move", "up"} or type(sequence) is not int
                or sequence <= self._pointer_sequence or not self._bound
                or event.get("hwnd") != int(self._bound) or self.resources.busy
                or self.resources.pendingKind or self._pending_context
                or self.session.snapshot.get("resourceLocked")):
            return
        try:
            if self._native_windows.foreground_window() != int(self._bound):
                self._cancel_pointer_drag("foreground-lost")
                return
            self._pointer_sequence = sequence
            if phase == "down":
                self._cancel_pointer_drag("new-pointer-press")
                floor = self._game_pointer_pressed(event)
                if not isinstance(floor, dict):
                    return
                if floor.get("success"):
                    self._pointer_floor_gesture = dict(gestureId=gesture, sequence=sequence,
                        createdAt=event.get("createdAt"))
                    return
                if floor.get("reason") != "floor-click-not-a-control":
                    return  # Expired/native-geometry-rejected input cannot become X/drag.
                if floor.get("floorColumnHit") is True:
                    return  # Clicks between floor buttons must not start a map drag.
                # observe_game_floor_click just validated this press. Runtime
                # rechecks the complete scope under its lock for drag updates;
                # a nonblocking metadata read returning None is not cancellation.
                context = event["context"]
                if floor.get("closeControlHit") is True:
                    self._close_map_from_input(dict(inputSequence=self._map_input_sequence,
                        pointerSequence=sequence, inputCreatedAt=event.get("createdAt"),
                        inputSource="mouse-close-control"))
                    return
                from client_map_input import DragMotionAccumulator
                motion = DragMotionAccumulator((event["x"], event["y"]), context["clientBounds"],
                    context.get("dragBoundaryNormalized"))
                result = self.runtime.observe_game_drag(dict(phase="down", gestureId=gesture, context=context,
                    pointerSequence=sequence, createdAt=event.get("createdAt"), delta=[0., 0.], totalDelta=[0., 0.]))
                if result.get("success"):
                    self._pointer_drag = dict(gestureId=gesture, context=deepcopy(context), motion=motion, moved=False)
                return
            if self._pointer_floor_gesture is not None and gesture == self._pointer_floor_gesture.get("gestureId"):
                if phase == "up":
                    self._pointer_floor_gesture = None
                    if getattr(self.runtime, "has_pending_floor_intent", lambda: False)():
                        self._dispatch_floor_click_refresh(event)
                return
            drag = self._pointer_drag
            if drag is None or gesture != drag["gestureId"]:
                return
            if (not isinstance(event.get("context"), dict)
                    or self._pointer_context_fields(event["context"]) != self._pointer_context_fields(drag["context"])):
                self._cancel_pointer_drag("pointer-context-changed")
                return
            motion = drag["motion"].consume(event)
            if any(motion["delta"]) and not drag["moved"]:
                self._cancel_session_frame("mouse-drag-motion")
                drag["moved"] = True
            result = self.runtime.observe_game_drag(dict(phase=phase, gestureId=gesture, context=drag["context"],
                pointerSequence=sequence, createdAt=event.get("createdAt"),
                delta=motion["delta"], totalDelta=motion["totalDelta"]))
            if not result.get("success"):
                self._cancel_pointer_drag("runtime-drag-rejected")
                return
            if phase == "up":
                self._pointer_drag = None
            self._present_runtime_state(self.runtime.snapshot(), trigger="pointer-drag-" + phase)
            if phase == "up" and result.get("probeRequired") is True:
                # The old mouse-up requests observation only. Runtime scopes
                # this private probe and redirects later transient refreshes;
                # neither this request nor raw motion may fit/commit a pose.
                self.session.refreshRuntime()
                self.session.dispatchWithPayload("probe_map_after_drag", dict(
                    gestureId=gesture, pointerSequence=sequence, context=deepcopy(drag["context"])))
        except (OSError, ValueError, TypeError, KeyError) as error:
            self._cancel_pointer_drag("invalid-pointer-input")
            self._trace("pointer-rejected", reason="invalid-input-context", diag=dict(error=str(error)))

    def _game_pointer_pressed(self, event):
        if (self._closed or self._closing or not isinstance(event, dict) or not self._bound
                or event.get("hwnd") != int(self._bound) or self.resources.busy
                or self.resources.pendingKind or self.session.snapshot.get("resourceLocked")
                or self._pending_context
                or not (self.session.snapshot.get("roundActive") or self.runtime.snapshot().get("roundActive"))):
            return
        try:
            if self._native_windows.foreground_window() != int(self._bound):
                return
            result = self.runtime.observe_game_floor_click(event["x"], event["y"], event.get("context"))
        except (OSError, ValueError, TypeError, KeyError) as error:
            self._trace("floor-click-rejected", reason="invalid-input-context", diag=dict(error=str(error)))
            return
        if self._diagnostics is not None and result.get("reason") != "floor-click-not-a-control":
            self._diagnostics.record("floor-input", source="floor-control", inputAt=event.get("createdAt"),
                sequence=event.get("sequence"), success=result.get("success"), reason=result.get("reason"),
                floor=result.get("clickedFloorId"))
        if not result.get("success"):
            return result
        self._invalidate_display("game-floor-control-intent")
        self._clear_reference()
        self._trace("floor-click-intent", state=self.runtime.snapshot(), reason=result.get("reason", ""),
                    diag=dict(clickedFloor=result.get("clickedFloorId"), expiresAt=result.get("expiresAt")))
        if result.get("captureRequired"):
            self._dispatch_floor_click_refresh(event)
        return result

    def _action_requested(self, action, payload):
        if action in {"bind_capture", "reselect_map", "map_reselection", "unlock_s1_candidate"}:
            self._player_tracker.clear()
        elif action == "map" or (action == "fit_manual_frame" and payload.get("openIntent")):
            self._player_tracker.map_open = True
        elif action in {"capture_now", "fit_manual_frame"}:
            self._player_tracker.pause()
        if (action in {"end_round", "stop_round", "reset_round", "bind_capture"}
                or (action == "set_context" and (payload.get("mode"), payload.get("season", "s0")) != (self._applied_context[0], self._applied_context[2]))):
            self._reset_map_input("action-" + action)
        if action in {"end_round", "stop_round", "reset_round", "set_floor", "cycle_floor"}:
            self._clear_reference()
        self._focus_notice = ""
        self._requested_action = action
        if action == "select_group_member":
            # Supersede an older candidate material, while retaining the current
            # surface until this explicit choice validates and is accepted.
            self._cancel_pending_material("group-choice-requested")
        state = self.session.snapshot
        if action == "select_candidate" and payload.get("index") != state.get("selectedCandidateIndex", -1):
            self._invalidate_display()
        elif action == "set_floor" and str(payload.get("floor", "")) != str(state.get("floor", "")):
            self._invalidate_display()
        elif action == "cycle_floor" and len(state.get("availableFloors", ())) > 1:
            self._invalidate_display()
        elif action == "confirm_route":
            candidate = state.get("selectedCandidate") or {}
            if not state.get("identityLocked") or candidate.get("mapId") != state.get("mapId"):
                self._invalidate_display()
        self.changed.emit()

    def _show_main(self):
        self.windows.show("main")
        window = self.windows._windows.get("main")
        if window is not None:
            window.showNormal()
            window.raise_()
            window.requestActivate()

    @Slot(str)
    def navigate(self, name):
        if name in {"home", "gallery", "resources", "downloads", "custom", "settings", "help", "plaza"}:
            self.pageRequested.emit(name)
            self._show_main()

    @Slot()
    def requestManualMapSelection(self):
        if self._closing or self._closed:
            return
        state = self.runtime.snapshot()
        if self._is_package_season(state) and not state.get("manualAlignmentSession"):
            return
        if ((normalize_selection_mode(self.settings.persistedValues.get("mapSelectionMode")) == "manual"
                or self.runtime.snapshot().get("manualAlignmentSession"))
                and self._manual_map_picker is not None):
            if self.runtime.snapshot().get("manualAlignmentSession") and self._bound:
                self._game_focus.requestFocus()
            # Manual mode keeps the game in the foreground and offers the
            # picker directly; no candidate reshuffle is needed.
            self._manual_map_picker.open(source="map-button")
            return
        self.session.dispatch("reselect_map")
        controls = self.windows._windows.get("controls")
        if controls is not None:
            controls.setProperty("collapsed", False)
            controls.setProperty("mapSelectionRequested", True)
        self.showControls()

    @Slot(str)
    def setMapSelectionMode(self, mode):
        # A stale package-season control must not overwrite the saved S0 preference.
        if mode not in ("auto", "manual") or self._is_package_season(self.runtime.snapshot()):
            return
        if self.settings.setValue("mapSelectionMode", mode):
            self.settings.saveFields(["mapSelectionMode"])

    @Slot(str, result=bool)
    def confirmManualMap(self, map_id, catalog_token=None):
        """Commit the picker choice through the existing confirm_route path."""
        if self._closing or self._closed or not map_id:
            return False
        if self.session.busy or self.resources.busy:
            self._message = "请等待当前操作完成后再选择本局地图"
            self.changed.emit()
            return False
        # The picker has its own availability. It deliberately does not use
        # the advertised confirm_route command: that command stays tied to a
        # selected/floor-ready candidate for the existing confirm buttons.
        state = self.runtime.snapshot()
        if self._is_package_season(state) and not state.get("manualAlignmentSession"):
            return False
        if not state.get("manualMapPickAvailable"):
            self._message = "请先开始本局并等待地图资源就绪，再选择本局地图"
            self.changed.emit()
            return False
        payload = {"mapId": str(map_id)}
        if catalog_token is not None:
            if not self.runtime.manual_catalog_current(catalog_token):
                return False
            payload["manualCatalogToken"] = catalog_token
        if (self._is_package_season(state) and state.get("manualAlignmentSession")
                and state.get("automaticFloorObservationAvailable")):
            payload["inputObservationSequence"] = self._map_input_sequence
        return self.session.dispatchWithPayload("confirm_route", payload)

    def _notification_geometry(self):
        from client_screen_geometry import project_client_geometry, ScreenGeometryError
        screen = None
        diagnostics = dict(placement="primary-fallback", gameMonitorMatched=False,
                           reason="no-bound-game")
        query = getattr(self._native_windows, "monitor_info", None)
        if self._bound:
            try:
                if not callable(query):
                    raise ValueError("native-monitor-info-unavailable")
                info = query(int(self._bound))
                left, top, right, bottom = info["monitorRect"]
                projection = project_client_geometry((left, top), (right-left, bottom-top),
                    info["device"], info["monitorRect"], QGuiApplication.screens())
                screen = projection.screen
                diagnostics = dict(placement="game-monitor", gameMonitorMatched=True,
                                   projection=projection.diagnostics)
            except ScreenGeometryError as error:
                diagnostics.update(reason="screen-projection-unverified", detail=str(error),
                                   projection=error.diagnostics)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as error:
                diagnostics.update(reason="native-monitor-unavailable", detail=str(error)[:512])
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        if screen is None:
            diagnostics.update(placement="default-fallback", fallbackReason="no-primary-screen")
            return dict(x=0, y=0, width=800, height=600, diagnostics=diagnostics)
        area = screen.availableGeometry()
        return dict(x=area.x(), y=area.y(), width=area.width(), height=area.height(), diagnostics=diagnostics)

    notificationGeometry = Property("QVariantMap", _notification_geometry, notify=changed)

    def manualMapPickerGeometry(self):
        """Bound game client rectangle in Qt logical pixels; work-area fallback.

        The catalog already carries the physical client bounds and DPI. The
        picker only needs the existing verified projection, never a title or a
        new native window query.
        """
        from client_screen_geometry import project_client_geometry, ScreenGeometryError
        diagnostics = dict(placement="primary-fallback", gameClientMatched=False,
                           reason="no-bound-client")
        row = next((row for row in self._window_rows
                    if str(row.get("hwnd")) == self._bound), None) if self._bound else None
        if row is not None and not row.get("minimized"):
            try:
                bounds = row.get("clientBounds")
                if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
                    raise ValueError("bound-client-bounds-unavailable")
                x, y, right, bottom = (int(value) for value in bounds)
                if right <= x or bottom <= y:
                    raise ValueError("bound-client-bounds-invalid")
                query = getattr(self._native_windows, "monitor_info", None)
                if not callable(query):
                    raise ValueError("native-monitor-info-unavailable")
                info = query(int(self._bound))
                monitor = info["monitorRect"]
                projection = project_client_geometry((x, y), (right-x, bottom-y),
                    info["device"], monitor, QGuiApplication.screens())
                return dict(x=projection.origin_x, y=projection.origin_y,
                            width=(right-x)/projection.device_scale,
                            height=(bottom-y)/projection.device_scale,
                            diagnostics=dict(placement="game-client", gameClientMatched=True,
                                             projection=projection.diagnostics))
            except ScreenGeometryError as error:
                diagnostics.update(reason="client-projection-unverified", detail=str(error),
                                   projection=error.diagnostics)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as error:
                diagnostics.update(reason="bound-client-unavailable", detail=str(error)[:512])
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return None
        area = screen.availableGeometry()
        return dict(x=area.x(), y=area.y(), width=area.width(), height=area.height(),
                    diagnostics=diagnostics)

    @Slot()
    def returnToGame(self):
        result = self._game_focus.requestFocus()
        self._message = str(result.get("message", ""))
        self._focus_notice = self._message
        self.changed.emit()

    @Slot()
    def recaptureFromMain(self):
        """Explicit main-page click only; never called by polling/background IO."""
        self._capture_from_main("capture_now", force_catalogue=True)

    @Slot()
    def fitManualFromMain(self):
        """Return to the bound game before an explicitly requested manual fit."""
        self._capture_from_main("fit_manual_frame")

    def _capture_from_main(self, action, *, force_catalogue=False):
        if (self._main_recapture_active or self._closing or self._closed or self.session.busy or self.resources.busy
                or self.resources.pendingKind or self._pending_context
                or self.session.snapshot.get("resourceLocked")
                or action not in self.session.snapshot.get("availableCommands", ())):
            return
        state = self.runtime.snapshot()
        fields = ("season", "mode", "profileId", "roundId", "roundActive", "roundPreparing")
        scope = tuple(state.get(key) for key in fields)
        binding, generation = self._bound, getattr(self.capture, "generation", None)
        session_generation = self.session.snapshot.get("generation")
        self._main_recapture_active = True
        try:
            result = self._game_focus.requestFocus()
        finally:
            self._main_recapture_active = False
        self._message = str(result.get("message", ""))
        self._focus_notice = self._message
        if result.get("success"):
            current = self.runtime.snapshot()
            try:
                same_foreground = bool(binding and self._native_windows.foreground_window() == int(binding))
            except (OSError, ValueError, TypeError):
                same_foreground = False
            if (not self._closing and not self._closed and not self.session.busy
                    and binding == self._bound and type(generation) is int
                    and generation == getattr(self.capture, "generation", None)
                    and str(self.capture.snapshot.get("hwnd", "")) == binding
                    and scope == tuple(current.get(key) for key in fields)
                    and session_generation == self.session.snapshot.get("generation")
                    and not self.resources.busy and not self.resources.pendingKind
                    and not self._pending_context and not self.session.snapshot.get("resourceLocked")
                    and same_foreground):
                # Consume an old focus-return plan so polling cannot enqueue a
                # duplicate recapture after this explicit request completes.
                if self._waiting_foreground and self._focus_loss_map_sequence == self._map_input_sequence:
                    self.input.resetMapInput(bool(self._map_was_open))
                self._clear_focus_return_plan()
                if force_catalogue and action == "capture_now" and self._native_candidate_preview_ready(current):
                    self.session.dispatchWithPayload(action, {"forceCatalogue": True})
                else:
                    self.session.dispatch(action)
            else:
                self._message = self._focus_notice = "识别环境已变化，未截图；请确认游戏地图已打开后重试"
        self.changed.emit()

    @Slot()
    def startLiveServices(self):
        """Startup only in the real composition; injected probe catalogs opt out."""
        if self._closing or self._closed:
            return
        self._automatic_live = True
        if self._input_enable_allowed() and self.input.configureSettings(self.settings.persistedValues):
            self.input.enableManagement()
        self._discovery_timer.start()
        self._discover_game()

    def _input_enable_allowed(self):
        if another_assistant_running():
            self._message = "检测到另一个小抄客户端仍在运行，请先退出后再启用快捷键"
            self.changed.emit()
            return False
        return True

    @staticmethod
    def _window_identity(row):
        return (str(row["hwnd"]), row.get("pid"), row.get("processCreateTime"), row.get("executable"))

    def _clear_reference(self, *, preserve_player=False):
        if preserve_player:
            self._player_tracker.pause()
        else:
            self._player_tracker.clear()
        if not self._reference and not self._edit and self._reference_preview_context is None:
            return
        self.cancelReferenceEdit()
        had_reference = bool(self._reference)
        self._reference = {}
        self.windows.hide("reference")
        if had_reference:
            self.images.clear_reference()

    def _drop_binding(self, reason):
        self._binding_suspended = False
        self._binding_resume_pending = False
        self._reset_map_input(reason)
        self.input.disable()
        self.capture.disable()
        self._revoke_runtime(reason)
        self._clear_reference()
        self.session.stop()
        self._bound, self._binding_identity = "", None
        self.input.bindWindow(0)
        self.session.dispatch("end_round")
        self._message = "游戏窗口已关闭，等待唯一游戏窗口后自动重新连接"
        self.notificationRequested.emit("游戏连接已断开", self._message, "warning")

    def _suspend_game_binding(self, reason):
        if not self._bound or self._binding_suspended:
            return
        self._binding_suspended = True
        self.input.suspendGameBinding()
        self.capture.disable()
        self._cancel_pointer_drag("game-binding-unavailable")
        self._revoke_runtime("capture-context-changed")
        self._cancel_session_frame("game-binding-unavailable")
        self.session.refreshRuntime()
        self._trace("binding-suspended", reason=reason)

    def _resume_game_binding(self):
        if not self._binding_suspended:
            return
        state = self.runtime.snapshot()
        # Active rounds bypass _ensure_round_active's capture enable step.
        # Resume the same provider without bind_capture, which ends the round.
        if state.get("roundActive"):
            if (self.session.busy or self.resources.busy or self.resources.pendingKind
                    or self._pending_context or self.session.snapshot.get("resourceLocked")):
                return
            try:
                if self._native_windows.foreground_window() != int(self._bound):
                    return
            except OSError:
                return
            if not self.capture.enable():
                return
            # The game could change its map state while observation was paused.
            # Keep game keys suspended until a current positive OR negative map
            # observation synchronizes intent. A failed capture retries on the
            # next bounded discovery tick; management keys remain available.
            self._binding_resume_pending = True
            manual_floor = self._manual_floor_observation_ready(state)
            if (self._is_package_season(state) and not manual_floor
                    and not self._native_candidate_preview_ready(state)):
                self._binding_resume_pending = False
                return
            self.session.dispatchWithPayload("fit_manual_frame" if manual_floor else "capture_now", {
                "inputObservationSequence": self._map_input_sequence,
                "foregroundReturn": True, "bindingResume": True})
            return
        self._binding_suspended = False
        self.input.resumeGameBinding()
        self._binding_resume_pending = False
        self.session.refreshRuntime()
        self._trace("binding-resumed", reason="same-window-identity")

    def _discover_game(self):
        if self._closing or self._closed:
            return
        if self._automatic_live and not self._input_enable_allowed():
            return
        self.input.recoverListening()
        try:
            rows = list(self._catalog())
        except Exception as error:
            # An unreadable catalog cannot authorize a replacement binding.
            self._suspend_game_binding("catalog-unavailable")
            self._message = f"窗口读取失败：{error}"
            self.changed.emit()
            return
        self._window_rows = rows
        identities = {self._window_identity(row) for row in rows}
        bound_row = next((row for row in rows if self._window_identity(row) == self._binding_identity), None)
        if self._bound and bound_row is not None and bound_row.get("minimized"):
            self._suspend_game_binding("game-window-minimized")
        elif self._bound and self._binding_identity is not None and self._binding_identity not in identities:
            verdict = self._binding_probe(self._binding_identity)
            if verdict.get("status") == "lost":
                self._drop_binding("game-window-lost")
            else:
                self._suspend_game_binding(verdict.get("reason", "binding-unverified"))
        elif self._bound and self._binding_identity in identities:
            self._resume_game_binding()
        if not self._bound:
            if (len(rows) == 1 and not rows[0].get("minimized") and not self.session.busy
                    and not self.resources.busy and not self.resources.pendingKind):
                self.bindGameWindow(rows[0]["hwnd"])
            elif len(rows) == 1 and rows[0].get("minimized"):
                self._message = "游戏窗口已最小化，恢复后自动连接"
            elif len(rows) > 1:
                self._message = "发现多个游戏窗口，请明确选择要连接的窗口"
            elif not rows:
                self._message = "等待第五人格游戏窗口；管理快捷键保持可用"
        signature = (tuple(sorted(identities, key=str)), self._bound)
        if signature != self._last_catalog_notice:
            self._last_catalog_notice = signature
            self.changed.emit()

    @Slot()
    def refreshGameWindows(self):
        try:
            self._window_rows = self._catalog()
            self._message = "请选择要连接的游戏窗口" if self._window_rows else "未找到可用游戏窗口，请先打开游戏"
        except Exception as error:
            self._message = f"窗口读取失败：{error}"
        self.changed.emit()

    @Slot(str)
    def bindGameWindow(self, hwnd):
        if self.session.busy or self.resources.busy:
            self._message = "请等待当前操作完成后再切换游戏窗口"
            self.changed.emit(); return
        row = next((row for row in self._window_rows if row["hwnd"] == str(hwnd)), None)
        if not row:
            self._message = "请刷新并选择一个有效的游戏窗口"
            self.changed.emit(); return
        if row.get("minimized"):
            self._message = "游戏窗口已最小化，请先恢复游戏窗口再连接"
            self.changed.emit(); return
        self._reset_map_input("binding-changed")
        self.input.disable()
        self.capture.disable()
        self._revoke_runtime("binding-changed")
        self._focus_notice = ""
        self._bound = str(hwnd)
        self._binding_identity = self._window_identity(row)
        self._binding_suspended = self._binding_resume_pending = False
        self._clear_reference()
        try:
            self.input.bindWindow(int(hwnd))
            self.input.configureSettings(self.settings.persistedValues)
            self.session.dispatchWithPayload("bind_capture", {"hwnd": int(hwnd),
                "region": [0, 0, int(row["width"]), int(row["height"])]})
            self._message = "正在连接游戏窗口…"
        except Exception as error:
            self._bound = ""
            self._message = f"连接失败：{error}"
        self.changed.emit()

    @Slot(bool)
    def setInputEnabled(self, enabled):
        if enabled:
            if not self._bound:
                self._message = "请先选择并连接游戏窗口"
            elif self.session.busy:
                self._message = "请等待窗口连接或当前任务完成"
            elif not self._input_enable_allowed():
                pass
            elif self.input.configureSettings(self.settings.persistedValues) and self.input.enable():
                self._message = "快捷键已启用；结束测试时可在此关闭"
            else:
                self._message = self.input.message
        else:
            self.input.disable()
            self._message = "快捷键已关闭"
        self.changed.emit()

    @Slot()
    def startRound(self):
        self._start_round(show_controls=True)

    def _start_round(self, *, show_controls=True):
        if self.session.busy or self.settings.busy or self._pending_context:
            self._message = "请等待当前操作和模式设置完成"
            self.changed.emit(); return
        problem = self._map_resource_problem()
        if problem is not None:
            self._show_map_resource_problem(problem)
            return
        self._map_resource_notified.clear()
        # Preparation is permitted before a game exists and does not grant
        # capture/input authority. A later G activates this prepared round.
        # Reconfiguring an already enabled observer calls disable(), which
        # would erase map edges that have already passed through to the game.
        if self._bound and not self.input.enabled:
            self.setInputEnabled(True)
        if show_controls:
            self._apply_controls_visibility(self.settings.values.get("qtControlsVisible", True))
        self.session.dispatch("start_round")

    @Slot(bool)
    def setTextEntryActive(self, active):
        self._text_entry = bool(active)
        self.input.setTextEntryActive(self._text_entry or self._shortcut_recording)
        self.changed.emit()

    @Slot(bool)
    def _set_shortcut_recording(self, active):
        self._shortcut_recording = bool(active)
        self.input.setEditingBindings(self._shortcut_recording)
        self.input.setTextEntryActive(self._text_entry or self._shortcut_recording)
        self.changed.emit()

    @Slot()
    def toggleControls(self):
        self._toggle_controls("mouse")

    @Slot()
    def toggleControlsKeyboard(self):
        self._toggle_controls("keyboard")

    @Slot()
    def showControls(self):
        self._set_controls_visible(True, "mouse")

    @Slot()
    def hideControls(self):
        self._set_controls_visible(False, "mouse")

    def _apply_controls_visibility(self, visible):
        # WindowController retains its normal before-show protection. Showing
        # controls grants no capture, session, or live-render authorization.
        (self.windows.show if visible else self.windows.hide)("controls")

    def _toggle_controls(self, source):
        self._set_controls_visible(not bool(self.windows.snapshot.get("controls", {}).get("visible")), source)

    def _set_controls_visible(self, visible, source):
        if self._closing or self._closed or self._shortcut_recording:
            return
        before = bool(self.windows.snapshot.get("controls", {}).get("visible"))
        self._apply_controls_visibility(visible)
        after = bool(self.windows.snapshot.get("controls", {}).get("visible"))
        if before != after:
            self.controlVisibilityChanged.emit(after, source)
        self.settings.persistControlsVisibility(visible)
        self.changed.emit()

    def _controls_save_failed(self, reason):
        self._message = "控件显示选择仅在本次生效，未保存；下次启动可能恢复默认。" + reason
        self.notificationRequested.emit("控件偏好未保存", self._message, "warning")
        self.changed.emit()

    def _game_context_locked(self):
        state = self.session.snapshot
        # The round worker can have started before its UI-thread receipt lands.
        # Include both the queued start intent and the current runtime authority.
        if state.get("pendingAction") in {"start_round", "toggle_round"}:
            return True
        actual = self.runtime.snapshot() if self.runtime is not None else {}
        return any(source.get(key) for source in (state, actual)
                   for key in ("roundActive", "roundPreparing", "roundWorkActive"))

    @staticmethod
    def _settings_context(values):
        season = normalize_season(values.get("gameSeason", "s0"))
        mode = values.get("gameMode", "nightmare")
        profile = selected_profile(values, mode, season)
        return mode, profile, season

    @Slot(str)
    def setMode(self, mode):
        self.requestGameMode(mode)

    @Slot(str)
    def requestGameMode(self, mode):
        self.requestGameContext(self.settings.persistedValues.get("gameSeason", "s0"), mode)

    @Slot(str)
    def requestGameSeason(self, season):
        self.requestGameContext(season, self.settings.persistedValues.get("gameMode", "nightmare"))

    @Slot(str, str)
    def requestGameContext(self, season, mode):
        from season_context import modes_for_season
        if season not in SEASONS or mode not in modes_for_season(season) or self.settings.busy or self.resources.busy:
            return
        available = getattr(self.resources, 'contextAvailable', None)
        if callable(available) and not available(season, mode):
            self._message = '请先导入此模式的基础结构包。'
            self.notificationRequested.emit('基础资源未就绪', self._message, 'warning')
            self.changed.emit()
            return
        current = self._settings_context(self.settings.persistedValues)
        if (mode, season) == (current[0], current[2]):
            # Saved defaults are intent, not evidence that the runtime applied
            # them. An explicit selection retries a failed saved target once.
            if (current == self._applied_context or self._pending_context
                    or self._game_context_locked()):
                return
            self._pending_context = current
            self._context_timer.start()
            self._try_apply_context()
            return
        if self._game_context_locked():
            self._message = "请先结束本局，再切换赛季或难度"
            self.notificationRequested.emit("暂不能切换", self._message, "warning")
            self.changed.emit()
            return
        self._clear_reference()
        self._revoke_runtime("game-context-preference-changed")
        if self.settings.setGameContext(season, mode):
            self.settings.saveFields(["gameSeason", "gameMode"])

    @Slot(str, str, str)
    def useGalleryAuthor(self, season, mode, profile):
        """Apply an installed display choice, never the gallery's browsing context."""
        current = (season, mode) == (self.session.currentSeason, self.session.currentMode)
        if (self.backend.busy or (current and self.session.busy)
                or self.settings.busy or self.resources.busy
                or (season, mode, profile) != (self.backend.season, self.backend.mode, self.backend.profileId)):
            return
        row = next((row for row in self.backend.profiles if row.get("id") == profile), None)
        if not row or row.get("runtimeSelectable") is not True or row.get("available", 0) <= 0:
            return
        target = row.get("runtimeProfileId") or profile
        if current:
            if target != self.session.currentProfile:
                self.setRouteProfile(target)
        else:
            self.settings.saveRouteProfile(season, mode, target, current=False)

    @Slot(str)
    def setRouteProfile(self, profile):
        if self.settings.busy or self.resources.busy:
            return
        self.settings.saveRouteProfile(self.session.currentSeason, self.session.currentMode, profile, current=True)

    def _sync_reference_payload(self, payload):
        if self._edit is not None and self._reference.get("previewOnly"):
            self._show_reference_current()
            return  # Explicit position preview never becomes a runtime grant.
        if not payload or not payload.get("referenceAuthorized"):
            self._clear_reference()
            return
        context = (payload.get("season", "s0"), payload.get("mode"), payload.get("roundId"), payload.get("mapId"),
            payload.get("floor"), payload.get("profileId"), payload.get("variantId"),
            payload.get("displayGeneration"), repr(payload.get("resourceIdentity")))
        if tuple(self._reference.get("context", ())) != context:
            self.cancelReferenceEdit()
            key = "reference:" + str(payload["token"])
            if payload.get("pixels") is None:
                self._clear_reference()
                return
            url = self.images.publish(key, payload["pixels"])
            self._reference = dict(imageUrl=url, context=context, key=key,
                heightToWidth=payload["pixels"].shape[0] / payload["pixels"].shape[1],
                mapId=payload.get("mapId"), floor=payload.get("floor"), profileId=payload.get("profileId"))
        for key in ("season", "mode", "identityPhase", "identityLocked", "provisional", "groupId", "durableMapId", "roundId", "cycleId", "frameId", "generation", "s1CandidateReference"):
            self._reference[key] = payload.get(key)
        label = ("定点地图（已锁定）" if self._is_package_season(payload) and payload.get("identityLocked") else
                 "定点地图" if self._is_package_season(payload) else
                 "暂用地图" if payload.get("provisional") else "定点地图")
        floor_token = user_floor_layer(payload.get("floor"))
        floor_label = (f"上次 {floor_token}层 · 当前楼层待核对"
            if payload.get("referenceFloorCurrent") is False else f"{floor_token}层")
        from map_display_names import format_map_display_name
        applied_mode, _applied_profile, applied_season = self._applied_context
        display_map = format_map_display_name(
            str(payload.get("mapId") or ""),
            str(payload.get("mapName") or payload.get("mapId") or ""),
            season=str(payload.get("season") or applied_season or "s0"),
            mode=str(payload.get("mode") or applied_mode or ""),
        )
        self._reference["title"] = f"{label} · {display_map} · {floor_label}"
        self._trace("reference-publish", payload=self._reference)
        self._show_reference_current()

    def _reference_focus_allowed(self):
        """Use the old game/own-editor focus rule for every presentation path."""
        try:
            foreground = self._native_windows.foreground_window()
            if self._bound and foreground == int(self._bound):
                return True
            if self._edit is not None and foreground:
                return self._native_windows.window_process_id(foreground) == os.getpid()
        except (OSError, ValueError, AttributeError):
            pass
        return False

    def _restore_reference_placement(self, preferred_size=None):
        window = self.windows._windows.get("reference")
        if window is None or (self._edit is not None and
                              (preferred_size is None or self._edit.offset is not None)):
            return
        from client_reference_presentation import restore_reference_geometry, UNKNOWN
        screens = QGuiApplication.screens() if isinstance(QGuiApplication.instance(), QGuiApplication) else []
        if not screens:
            return
        values = self.settings.values
        size = preferred_size or [window.property("preferredWidth") or window.width(),
                                  window.property("preferredHeight") or window.height()]
        position = [window.x(), window.y()] if self._edit else values.get("sheetPosition")
        space = "qt-logical-v1" if self._edit else values.get("sheetPositionSpace", UNKNOWN)
        signature = (repr(position), space,
            tuple(size), tuple((s.name(), s.geometry().getRect(), s.availableGeometry().getRect(),
                                s.devicePixelRatio()) for s in screens))
        if signature == self._reference_placement_signature:
            return
        try:
            placement = restore_reference_geometry(position, size, screens, position_space=space)
            window.setScreen(placement.screen)
            window.setProperty("restoredGeometry", dict(x=placement.x, y=placement.y,
                width=placement.width, height=placement.height))
            self._reference_placement_signature = signature
            if self._edit is not None:
                self._edit.place((placement.x, placement.y))
                self._edit.size = (placement.width, placement.height)
            self._trace("reference-placement", payload=self._reference, diag=placement.diagnostics)
        except (ValueError, RuntimeError, TypeError) as error:
            self._trace("reference-placement-rejected", payload=self._reference, reason=str(error))

    def referenceScreensChanged(self):
        self._reference_placement_signature = None
        window = self.windows._windows.get("reference")
        size = [window.property("preferredWidth") or window.width(),
                window.property("preferredHeight") or window.height()] if window else None
        self._restore_reference_placement(size)

    def _show_reference_current(self):
        allowed = self._reference_focus_allowed()
        if self._reference and (self._edit is not None or self.settings.values.get("referenceSheetVisible", True)) and allowed:
            self._restore_reference_placement()
            if self._edit is None:
                self.windows.setClickThrough("reference", True)
            if not self.windows.snapshot.get("reference", {}).get("visible"):
                self.windows.show("reference")
        else:
            self.windows.hide("reference")

    @Slot()
    def showReference(self):
        self._sync_reference_payload(self.runtime.reference_payload())
        if not self._reference:
            self._message = "请先识别并确认本局地图和楼层，再显示定点地图"
            self.changed.emit()

    def _set_visibility(self, field, value):
        if self.settings.setValue(field, value):
            self.settings.saveFields([field])

    @Slot()
    def toggleAlignedVisibility(self):
        enabled = not bool(self.settings.values.get("sheetVisibilityEnabled", True))
        self._set_visibility("sheetVisibilityEnabled", enabled)
        if not enabled:
            self.windows.hide("aligned")
        else:
            self._session_changed()
            if self._aligned:
                self.windows.show("aligned")

    @Slot()
    def toggleReferenceVisibility(self):
        enabled = not bool(self.settings.values.get("referenceSheetVisible", True))
        self._set_visibility("referenceSheetVisible", enabled)
        if not enabled:
            self.hideReference()
        elif self._reference:
            self.showReference()

    @Slot()
    def hideReference(self):
        self.cancelReferenceEdit()
        self.windows.hide("reference")

    @Slot()
    def beginReferenceEdit(self):
        if self.resources.busy or self.session.snapshot.get("resourceLocked") or self._closing or self._closed:
            return
        if not self._reference:
            provider = self._reference_preview_provider
            if provider is None:
                self._message = "尚无可预览的地图资源，请先导入图包"
                self.changed.emit()
                return
            if self._reference_preview_context is None:
                self._edit_generation += 1
                context = (*self._applied_context, self._edit_generation)
                self._reference_preview_context = context
                provider.request(*self._applied_context[:2], season=self._applied_context[2], context=context,
                    variant_id=self.settings.values.get("zhan10CoffinVariantId", "variant-01"))
                self._message = "正在准备位置预览，不参与本局识别"
                self.changed.emit()
            return
        window = self.windows._windows.get("reference")
        if window is None or self._edit:
            return
        self._restore_reference_placement()
        self._edit_generation += 1
        self._before_edit = (window.x(), window.y())
        self._reference_clickthrough = bool(self.windows.snapshot["reference"]["clickThrough"])
        self._edit = ReferencePositionEdit(self._edit_generation, (self._reference["key"],),
                                          self._before_edit, (window.width(), window.height()))
        self.windows.setClickThrough("reference", False)
        self._show_reference_current()
        self._message = "正在编辑定点位置；松开鼠标后仍可继续移动，点击完成保存"
        self.changed.emit()

    def setReferencePreviewProvider(self, provider):
        self._reference_preview_provider = provider
        provider.ready.connect(self._reference_preview_ready)
        provider.failed.connect(self._reference_preview_failed)

    def _reference_preview_ready(self, payload):
        context = self._reference_preview_context
        if (self._closed or self._closing or context is None
                or tuple(payload.get("context", ())) != context
                or tuple(context[:3]) != self._applied_context
                or payload.get("previewOnly") is not True
                or payload.get("referenceAuthorized") or payload.get("liveAuthorization")):
            return
        self._reference_preview_context = None
        if self.resources.busy or self.session.snapshot.get("resourceLocked"):
            self._message = "资源操作尚未完成，请稍后重试位置预览"
            self.changed.emit()
            return
        key = "reference:preview:" + str(payload["requestId"])
        self._reference = {k: v for k, v in payload.items() if k != "pixels"}
        self._reference.update(key=key, imageUrl=self.images.publish(key, payload["pixels"]),
                               heightToWidth=payload["pixels"].shape[0] / payload["pixels"].shape[1])
        self.beginReferenceEdit()

    def _reference_preview_failed(self, raw):
        if self._reference_preview_context is None or self._closing or self._closed:
            return
        self._reference_preview_context = None
        self._message = "位置预览读取失败，请检查已安装地图资源"
        self.errorReported.emit(dict(title="位置预览未完成", summary=self._message,
            raw=str(raw), phase="presentation", action="reference-preview", kind="error"))
        self.notificationRequested.emit("位置预览未完成", self._message, "error")
        self.changed.emit()

    @Slot(str, float, float)
    def referencePointer(self, phase, x, y):
        if not self._edit:
            return
        point = self._edit.pointer({"press": "down", "release": "up"}.get(phase, phase), x, y)
        if point:
            self._edit.place(point)
            window = self.windows._windows.get("reference")
            if window is not None:
                window.setX(point[0]); window.setY(point[1])

    def _end_reference_edit(self, restore):
        if self._reference_preview_context is not None:
            self._reference_preview_context = None
            if self._reference_preview_provider is not None:
                self._reference_preview_provider.cancel()
        if not self._edit:
            return
        self._edit.cancel()
        self._edit = None
        window = self.windows._windows.get("reference")
        if restore and window is not None and self._before_edit:
            window.setX(self._before_edit[0]); window.setY(self._before_edit[1])
        self._before_edit = None
        self.windows.setClickThrough("reference", self._reference_clickthrough)
        if self._reference.get("previewOnly"):
            self._reference = {}
            self.images.clear_reference()
            self.windows.hide("reference")
        self.changed.emit()

    @Slot()
    def finishReferenceEdit(self):
        if not self._edit or self.settings.busy:
            return
        window = self.windows._windows.get("reference")
        position = list(self._edit.position)
        if window is not None and window.screen():
            area = window.screen().availableGeometry()
            position = [max(area.left(), min(position[0], area.right()-window.width()+1)),
                        max(area.top(), min(position[1], area.bottom()-window.height()+1))]
            window.setX(position[0]); window.setY(position[1])
        self.settings.setValue("sheetPosition", position)
        from client_reference_presentation import QT_LOGICAL
        self.settings.setValue("sheetPositionSpace", QT_LOGICAL)
        self._saving_position = self.settings.saveFields(["sheetPosition", "sheetPositionSpace"])
        # Applying position is separate from persistence; error remains in settings.
        self._end_reference_edit(False)
        self._message = "位置已应用，正在保存" if self._saving_position else self.settings.message
        self.changed.emit()

    @Slot()
    def cancelReferenceEdit(self):
        self._end_reference_edit(True)

    def _draft_changed(self):
        if self._closing or self._closed:
            return
        values = self.settings.values
        if not values.get("referenceSheetVisible", True):
            self.hideReference()
        if not values.get("sheetVisibilityEnabled", True):
            self.windows.hide("aligned")
        if not values.get("qtControlsVisible", True):
            self._apply_controls_visibility(False)
        self.changed.emit()

    @staticmethod
    def _landmark_signature(values):
        """S1 room-name/minecart toggles; display only, like routePointNumbers."""
        return (values.get("mapLandmarkRooms", True) is not False,
                values.get("mapLandmarkMinecarts", True) is not False)

    def _settings_saved(self):
        if self._closing or self._closed:
            return
        values = self.settings.persistedValues
        numbers_changed = values.get("routePointNumbers", False) != self._route_point_numbers
        self._route_point_numbers = values.get("routePointNumbers", False)
        landmarks_changed = self._landmark_signature(values) != self._map_landmarks
        self._map_landmarks = self._landmark_signature(values)
        signature = (values.get("hotkey"), tuple(values.get("actionHotkeys", ())))
        if signature != self._binding_signature:
            was_enabled = self.input.enabled
            if self.input.configureSettings(values):
                self._binding_signature = signature
                if was_enabled and self._input_enable_allowed():
                    self.input.enable()
                if self._automatic_live and self._input_enable_allowed():
                    self.input.enableManagement()
        self.runtime.configure_settings(values)
        mode, profile, season = self._settings_context(values)
        if (numbers_changed and str(profile).startswith("custom:")) or (landmarks_changed and season == "s1"):
            self.cancelReferenceEdit()
            self._cancel_pending_material("route-point-numbers-changed")
            self._clear_reference(preserve_player=True)
            self._pending_display_refresh = True
        # Context includes season; a display-only refresh must not erase it.
        if (mode, profile, season) != self._applied_context or self._pending_display_refresh:
            self._cancel_pointer_drag("preferences-committed")
            if (mode, season) != (self._applied_context[0], self._applied_context[2]):
                self._clear_reference()
                self._revoke_runtime("preferences-committed")
            else:
                # Author selection changes pixels/bridge, never recognition
                # identity or the already verified canonical pose.
                self.cancelReferenceEdit()
                self._cancel_pending_material("route-preference-changed")
            self._pending_context = (mode, profile, season)
            self._context_timer.start()
            self._try_apply_context()
        if self._saving_position:
            self._saving_position = False
            self._message = "定点位置已保存，已恢复鼠标穿透"
        self.changed.emit()

    def _player_settings_saved(self):
        if self._closed or self._closing:
            return
        if self._player_tracker.configure(self.settings.persistedValues) and self._automatic_live:
            self._sync_player(*self.runtime.player_reference_state())

    def _context_finished(self, target):
        if self._pending_context != tuple(target):
            return
        # Completion (including rejection/cancellation) ends this attempt.
        # Keep the persisted default intact, but never retry it on a timer.
        self._pending_context = None
        self._context_timer.stop()
        self._applied_context = (self.session.appliedMode, self.session.appliedProfile,
                                 self.session.appliedSeason)
        self.changed.emit()

    def _try_apply_context(self):
        if not self._pending_context or self._closing or self._closed:
            self._context_timer.stop()
            return
        if self.resources.busy or self.resources.pendingKind or self.session.snapshot.get("resourceLocked"):
            return
        mode, profile, season = self._pending_context
        if (self._game_context_locked()
                and (mode, season) != (self._applied_context[0], self._applied_context[2])):
            self._message = "请先结束本局，再切换游戏模式"
            return
        if self._pending_display_refresh and (mode, profile, season) == self._applied_context:
            if self.session.busy:
                return
            self._pending_display_refresh = False
            self.session.dispatchWithPayload("set_context", dict(season=season, mode=mode, profileId=profile, refreshDisplay=True))
            self._context_timer.stop()
            return
        if self.session.reconfigure(mode, profile, season):
            self._pending_display_refresh = False
            self._context_timer.stop()
            if not self.session.busy:
                self._session_changed()
        else:
            self._message = self.session.message
            self._pending_context = None
            self._context_timer.stop()
            self.changed.emit()

    def _resources_changed(self):
        if self._closing or self._closed:
            return
        self._reset_map_input("resources-changed")
        self._invalidate_display()
        self._clear_reference()
        self.runtime.invalidate("resources-changed")
        self.session.refreshRuntime()
        self.backend.invalidateResources()
        self.changed.emit()

    def _invalidate_display(self, reason="display-invalidated"):
        self._cancel_pending_material(reason)
        self._trace("clear", payload=self._aligned, reason=reason,
                    window=dict(name="aligned", visible=False))
        self._aligned = {}
        self._last_render_token = None
        self.windows.hide("aligned")
        self.images.clear_aligned()

    def _revoke_runtime(self, reason):
        if reason in ("map-key-open", "map-closed"):
            self._player_tracker.map_open = reason == "map-key-open"
        elif reason == "foreground-lost":
            self._player_tracker.pause(lost=True)
        else:
            self._player_tracker.clear()
        self.runtime.invalidate(reason)
        self._invalidate_display(reason)

    def _withdraw_expired_source(self, reason):
        """Withdraw an expired source without rejecting a current target grant.

        A manual target may fit the new frame even when the old member cannot.
        Only its runtime-validated pending grant can survive this presentation
        update. Explicit map/floor/resource/end invalidation still cancels both.
        """
        token = self._pending_aligned.get("token")
        current = self.runtime.pending_sibling_payload(token) if token else None
        if current and current.get("token") == token and current.get("liveAuthorization"):
            self._trace("clear", payload=self._aligned, reason=reason,
                        window=dict(name="aligned", visible=False))
            self._aligned, self._last_render_token = {}, None
            self.windows.hide("aligned")
            # Keep the bounded staged image and its original acceptance timer.
            # The source Image is cleared by alignedData, never painted stale.
            return
        self._invalidate_display(reason)

    def _session_changed(self):
        if self._closing or self._closed:
            return
        if self._map_resource_problem() is None:
            self._map_resource_notified.clear()
        if self.session.busy:
            pending = self.session.snapshot.get("pendingAction")
            reprojecting = (pending == "set_context" and self._pending_context
                            and self._pending_context[0] == self._applied_context[0]
                            and self._pending_context[2] == self._applied_context[2])
            if pending == "capture_now":
                # Recapture owns a new observation, not the completed material.
                # Only the runtime can retain or revoke that material's grant.
                self._present_runtime_state(self.session.snapshot, trigger="capture-requested")
            elif not reprojecting and pending not in {
                    "refresh_map", "observe_manual_floor", "observe_candidate_floor", "recover_map_open", "probe_map_after_drag", "reselect_map", "previous_candidate", "next_candidate",
                    "select_candidate", "confirm_route", "set_floor", "cycle_floor",
                    "select_group_member"}:
                self._invalidate_display()
            self.changed.emit(); return
        state = self.session.snapshot
        self._notify_session_transitions(state)
        actual_context = self.runtime.snapshot()
        if (self._pending_context and not self._pending_display_refresh
                and (actual_context.get("mode"), actual_context.get("profileId"), actual_context.get("season", "s0")) == self._pending_context):
            self._applied_context = self._pending_context
            self._pending_context = None
            self._context_timer.stop()
            # Readiness at callback entry still included the pending context.
            # Rearm now that the applied, ready mode is actually observable,
            # even if no map key or later runtime refresh occurs in this mode.
            if self._map_resource_problem(state) is None:
                self._map_resource_notified.clear()
        receipt = state.get("lastReceipt", {})
        observation = receipt.get("mapInputObservation")
        if (isinstance(observation, dict)
                and self.runtime.map_input_observation_is_current(observation)):
            # A bounded return can observe only transition/black frames. That
            # current unknown observation releases the input pause, preserving
            # physical intent; it grants neither close nor display authority.
            reconciled = (observation["inputSequence"] == self._map_input_sequence
                if observation["mapOpen"] is None else
                self.input.observeMapState(observation["mapOpen"], observation["inputSequence"]))
            if reconciled and self._binding_suspended and self._binding_resume_pending:
                self._binding_suspended = self._binding_resume_pending = False
                self.input.resumeGameBinding()
                self._trace("binding-resumed", reason="same-window-current-map-observation")
        if receipt.get("action") in {"capture_now", "fit_manual_frame"} and self._binding_suspended:
            self._binding_resume_pending = False
        if receipt.get("action") == "bind_capture":
            if receipt.get("success") and self._bound:
                self._message = ("窗口已连接；本局已准备，切回游戏打开地图后识别"
                    if state.get("roundPreparing") or state.get("roundActive") else
                    "窗口已连接；请先点击“开始本局”，再回到游戏打开地图")
                if self._automatic_live and not self.input.enabled and self._input_enable_allowed():
                    self.input.enable()
            else:
                self._bound = ""
                self.input.disable()
                self._message = "连接失败，请刷新游戏窗口后重试"
        self._present_runtime_state(state, trigger="session-completed")

    def _present_runtime_state(self, state, *, trigger):
        """Present only a current runtime grant; never alter Session job context.

        A group-review worker can publish before its command completes. Copying
        its new frameId into Session's transaction state here would stale that
        very command, so presentation consumes immutable payloads separately.
        """
        if self._automatic_live:
            sheet, tracking_state = self.runtime.player_reference_state()
        else:
            sheet, tracking_state = self.runtime.reference_payload(), state
        self._sync_reference_payload(sheet)
        self._sync_player(sheet, tracking_state)
        render = state.get("render") or {}
        token = render.get("token") or state.get("renderToken")
        if not token or not render.get("liveAuthorization"):
            # A pending identity review may retain a separately verified frame.
            # The runtime getter, not the old view, decides if it is still valid.
            retained = self.runtime.render_payload(self._last_render_token) if self._last_render_token else None
            if retained and retained.get("liveAuthorization"):
                token, render = retained["token"], retained
                self._trace("retain-current", payload=retained, reason="current-grant-during-review")
            else:
                self._trace("drop", state=state, reason="no-current-live-grant", diag=dict(trigger=trigger))
                self._withdraw_expired_source("runtime-grant-unavailable")
                self.changed.emit(); return
        if token == self._last_render_token:
            current = self.runtime.render_payload(token)
            if not current or not current.get("liveAuthorization"):
                self._withdraw_expired_source("current-grant-lost")
                self.changed.emit()
                return
            scope = ("epoch", "season", "mode", "profileId", "mapId", "floor", "roundId", "cycleId",
                     "captureGeneration", "displayGeneration", "variantId",
                     "resourceIdentity", "routeWidth", "routeHeight", "clientWidth", "clientHeight")
            if any(current.get(key) != self._aligned.get(key) for key in scope):
                self._invalidate_display("render-transform-scope-changed")
                self.changed.emit()
                return
            changed = False
            # A verified unchanged-pose refresh retains the material token,
            # but renews frame authority. Consume that current grant before
            # a subsequent pointer transform; never reload its pixels.
            frame_metadata = {key: current.get(key) for key in
                              ("authorizationId", "frameId", "generation", "observedFloor", "floorSource")}
            if any(self._aligned.get(key) != value for key, value in frame_metadata.items()):
                self._aligned.update(frame_metadata)
                changed = True
            revision = current.get("transformRevision", 0)
            if (type(revision) is int and revision > self._aligned.get("transformRevision", 0)):
                # The runtime owns this current-frame transient transform.
                # Keep material/URL and capture-to-DIP projection unchanged.
                for key in ("matrix", "transformRevision", "transient", "transientOffset", "persistentPoseUpdated"):
                    if key in current:
                        self._aligned[key] = deepcopy(current[key])
                self._trace("publish-transform", payload=self._aligned, reason=trigger)
                changed = True
            metadata = {key: current.get(key) for key in
                        ("identityPhase", "identityLocked", "provisional", "groupId", "durableMapId")}
            if any(self._aligned.get(key) != value for key, value in metadata.items()):
                self._aligned.update(metadata)
                self._trace("publish-metadata", payload=self._aligned, reason=trigger)
                changed = True
            if changed:
                self.changed.emit()
            self._notify_first_valid_output(self._aligned)
            if not self.settings.values.get("sheetVisibilityEnabled", True):
                self.windows.hide("aligned")
                self._trace("hide", payload=self._aligned, reason="preference-disabled",
                            window=dict(name="aligned", visible=False))
            else:
                self.windows.show("aligned")
            return
        payload = self.runtime.render_payload(token)
        if not payload or not payload.get("liveAuthorization"):
            # A cancelled worker's Session view can name the older token after
            # a newer refresh/drag has already reached the consumer. Validate
            # that displayed owner directly before withdrawing its pixels.
            retained = self.runtime.render_payload(self._last_render_token) if self._last_render_token else None
            if retained and retained.get("liveAuthorization"):
                self._present_runtime_state(dict(render=retained), trigger=trigger)
                return
            self._trace("drop", state=state, reason="payload-expired", diag=dict(trigger=trigger))
            self._withdraw_expired_source("runtime-payload-expired")
            self.changed.emit(); return
        public = {key: value for key, value in payload.items() if key != "pixels"}
        try:
            self._convert_client_geometry(public)
        except (OSError, ValueError) as error:
            self._message = f"暂不显示贴合层：{error}"
            self._trace("drop", payload=payload, reason="window-geometry-unverified", diag=dict(error=str(error)))
            self._report_display_failure(payload, "window-geometry-unverified", _presentation_error_details(error))
            self._invalidate_display("window-geometry-unverified")
            self.changed.emit(); return
        path = public.pop("routePath", None)
        if self._accepted_material.get("token") == token:
            public["routeUrl"] = self._accepted_material["routeUrl"]
        elif path:
            public["routeUrl"] = QUrl.fromLocalFile(str(path)).toString()
        elif payload.get("pixels") is not None:
            public["routeUrl"] = self.images.publish(str(token), payload["pixels"],
                                                    material_scope=_aligned_material_scope(payload))
        else:
            self._trace("drop", payload=payload, reason="route-material-unavailable")
            self._report_display_failure(payload, "route-material-unavailable", "Runtime returned no route path or pixels")
            self._invalidate_display("route-material-unavailable"); return
        self._aligned, self._last_render_token = public, token
        self._accepted_material = {}
        self._trace("publish", payload=public, reason=trigger,
                    window=dict(name="aligned", visible=bool(self.settings.values.get("sheetVisibilityEnabled", True)),
                                opacity=self.settings.values.get("sheetOpacity")))
        self._notify_first_valid_output(public)
        self.changed.emit()
        if self.settings.values.get("sheetVisibilityEnabled", True):
            self.windows.setClickThrough("aligned", True)
            self.windows.show("aligned")
        else:
            self.windows.hide("aligned")
            self._trace("hide", payload=public, reason="preference-disabled",
                        window=dict(name="aligned", visible=False))

    def _retry_candidate_floor_probe(self):
        if self._closed or self._closing or self._pending_context or self.session.busy:
            return
        state = self.runtime.snapshot()
        if (state.get("s1FormalRoundLock") and not state.get("identityLocked")
                and state.get("mapOpen") and self._bound and self._pointer_drag is None
                and not self.resources.busy and not self.resources.pendingKind
                and not state.get("resourceLocked")
                and self._native_candidate_preview_ready(state)
                and "observe_candidate_floor" in state.get("availableCommands", ())):
            remaining = int(state.get("s1RemainingCandidateCount", 0))
            if remaining == 1 or (remaining > 1 and not state.get("displayAuthorized")):
                try:
                    if self._native_windows.foreground_window() == int(self._bound):
                        self._last_manual_floor_observation_at = time.monotonic()
                        self.session.dispatch("observe_candidate_floor")
                except OSError:
                    pass

    def _sync_player(self, sheet, state):
        tracker = self._player_tracker
        if not tracker.enabled:
            return
        if (not self._automatic_live or not self._bound or not state.get("roundActive")
                or self._binding_suspended or self._closing or self._closed):
            tracker.clear()
            return
        if (self._pending_context or self._waiting_foreground or self.resources.busy
                or self.resources.pendingKind or self._edit is not None):
            tracker.pause()
            return
        if (not sheet or self._reference.get("previewOnly") or not sheet.get("identityLocked")
                or (state.get("mapOpen") and sheet.get("referenceFloorCurrent") is False)):
            tracker.clear()
            return
        source = self.runtime.player_anchor_source(sheet["token"], tracker.frame)
        tracker.map_open = bool(state.get("mapOpen"))
        tracker.sync(sheet, int(self._bound), True, source)

    def _notify_first_valid_output(self, public):
        if public.get("provisional") or public.get("identityPhase") in {"UNLOCKED", "GROUP_LOCKED"}:
            if (public.get("candidateDisplayOnly") and public.get("s1FormalRoundLock")
                    and not public.get("identityLocked")):
                provisional_key = ("provisional-preview", public.get("roundId"), public.get("mapId"))
                if provisional_key not in self._notified:
                    self._notified.add(provisional_key)
                    remaining = int(public.get("s1RemainingCandidateCount") or 0)
                    detail = (f"暂按 {public.get('mapId')} 贴合（剩余 {remaining} 个候选，继续探索将自动确认）"
                              if remaining > 1 else
                              f"暂按 {public.get('mapId')} 贴合，正在确认唯一地图")
                    self.notificationRequested.emit("暂用候选贴合", detail, "info")
            return
        success_key = ("success", public.get("roundId"), public.get("mapId"))
        if success_key not in self._notified:
            self._notified.add(success_key)
            self.notificationRequested.emit("地图已识别", f"{public.get('mapId')} · {user_floor_layer(public.get('floor'))}层", "success")

    def _report_display_failure(self, payload, reason, raw):
        key = ("display-failure", payload.get("roundId"), payload.get("cycleId"),
               payload.get("mapId"), payload.get("floor"), reason)
        if key in self._notified:
            return
        self._notified.add(key)
        summary = "贴合结果暂时无法显示，窗口或图像信息未能核对；详情已保存在帮助页的“最近问题”。"
        self.errorReported.emit(dict(title="贴合显示未完成", summary=summary, raw=raw,
            phase="presentation", action="publish", kind="error", mapId=payload.get("mapId"), floor=payload.get("floor")))
        self.notificationRequested.emit("贴合显示未完成", summary, "error")

    def _input_changed(self):
        if self._closed or self._closing:
            return
        state = self.input.snapshot
        pointer_error = state.get("floorClickObserverError")
        pointer_key = ("floor-click-observer", pointer_error)
        if pointer_error and pointer_key not in self._notified:
            self._notified.add(pointer_key)
            summary = "游戏内楼层按钮的点击监听暂不可用，自动楼层检测和快捷键仍独立运行；详情可在最近问题查看。"
            self.errorReported.emit(dict(title="楼层点击监听暂不可用", summary=summary,
                raw=pointer_error, action="game-floor-control", phase="input", kind="warning"))
            self.notificationRequested.emit("楼层点击监听暂不可用", summary, "warning")
        if state.get("status") in {"failed", "conflict", "unknown"}:
            raw = state.get("rawMessage") or state.get("message", "")
            key = ("input-failure", raw)
            if key not in self._notified:
                self._notified.add(key)
                summary = state.get("message") or "全局快捷键暂不可用，原始原因已保存在帮助页的“最近问题”。"
                self.errorReported.emit(dict(title="快捷键暂不可用", summary=summary,
                    raw=raw, action="native-input", phase="input", kind="warning"))
                self.notificationRequested.emit("快捷键暂不可用", summary, "warning")

    def _notify_session_transitions(self, state):
        self._input_diagnostics.action(state.get("lastReceipt", {}), state, self._aligned)
        current = self.runtime.snapshot()
        active = bool(current.get("roundActive", state.get("roundActive")))
        receipt = state.get("lastReceipt", {})
        prepared = (current.get("season", "s0"), current.get("mode", state.get("mode")), current.get("roundId", state.get("roundId")))
        preparing = bool(current.get("roundPreparing", state.get("roundPreparing")))
        if (preparing and not active
                and prepared == (state.get("season", "s0"), state.get("mode"), state.get("roundId"))
                and receipt.get("action") == "start_round" and receipt.get("success")
                and prepared != self._last_prepared_round):
            self._last_prepared_round = prepared
            self.notificationRequested.emit("本局已准备", "打开游戏地图后开始识别", "info")
        if (self._last_round_preparing and not preparing and not active
                and receipt.get("action") in {"end_round", "stop_round"} and receipt.get("success")):
            self.notificationRequested.emit("已取消准备", "本局识别尚未启动", "info")
        self._last_round_preparing = preparing
        if active != self._last_round_active:
            self._last_round_active = active
            if active:
                self._notified.clear()
                self.notificationRequested.emit("开始本局", "已开始本局，打开游戏地图后自动识别", "info")
            else:
                self._fallback_notices.end_round()
                self._clear_reference()
                terminal_key = ("round-end-incomplete", current.get("season", "s0"), current.get("mode"), current.get("roundId"))
                if terminal_key not in self._notified:
                    self.notificationRequested.emit("本局已结束", "本局显示与识别已停止", "info")
        receipt = state.get("lastReceipt", {})
        reason = receipt.get("reason", "")
        expected_candidate_close = (receipt.get("action") == "observe_candidate_floor"
                                    and reason == "candidate-map-closed" and not receipt.get("error"))
        if (receipt.get("success") is False
                and (receipt.get("action") != "observe_manual_floor" or receipt.get("error"))
                and not expected_candidate_close
                and (receipt.get("error") or reportable_opening_reason(reason))
                and not (reason == "private-contradiction-recovery" and not receipt.get("error"))
                and not (receipt.get("fitReportingDeferred") and reason not in RETRY_REASONS)
                and self._operation_feedback_is_current(state, current, receipt)
                and not (receipt.get("action") == "recover_map_open" and receipt.get("recoveryPending"))):
            deferred = bool(receipt.get("fitReportingDeferred"))
            opening = (receipt.get("openingId") or current.get("openingId")) if active else None
            # Ordinary observations may recover while this map remains open.
            # Its terminal report owns the single reason notice. Worker errors
            # remain immediate and consume that same one-notice slot.
            if not receipt.get("error") and (deferred or opening):
                return
            notice_state = dict(state, **{key: current[key] for key in ("openingId", "resourceIdentity") if key in current})
            key = (("opening-failure-notice", self._failure_notice_scope(notice_state, receipt)) if opening else
                   ("failure", self._failure_notice_scope(state, receipt), reason))
            if key not in self._notified:
                self._notified.add(key)
                problem = operation_problem(receipt, state)
                self.errorReported.emit(problem)
                self.notificationRequested.emit(problem["title"], problem["summary"], problem["kind"])

    @staticmethod
    def _failure_notice_scope(state, receipt=None):
        receipt = receipt or {}
        opening = receipt.get("openingId") or (receipt.get("mapAttempt") or {}).get("openingId") or state.get("openingId")
        resource = receipt.get("resourceIdentity", state.get("resourceIdentity"))
        return (state.get("season", "s0"), state.get("mode"), state.get("profileId"), state.get("roundId"),
                opening or ("cycle", state.get("cycleId")), json.dumps(resource, sort_keys=True, default=str))

    def _operation_feedback_is_current(self, state, current, receipt):
        if receipt.get("stale") or receipt.get("cancelled"):
            return False
        grid_worker_failure = False
        if (receipt.get("error") and receipt.get("exceptionType") in {"GridFailure", "InterruptedError"}
                and receipt.get("exceptionOrigin") in {"session-worker:runtime-dispatch", "session-worker:runtime-snapshot"}
                and current.get("message") == "grid-computation-failed" and "generation" in state):
            accepted = self.session.snapshot
            grid_worker_failure = (state["generation"] == accepted.get("generation")
                                   and receipt == accepted.get("lastReceipt"))
        # Session admits worker receipts. Recheck the live snapshot as queued
        # UI work may run after another close, frame, resource or round change.
        fields = ("season", "mode", "profileId", "roundId", "openingId", "resourceIdentity")
        if not grid_worker_failure:
            fields += ("cycleId", "epoch", "frameId")
        # A failed native scope revokes its own runtime epoch, sometimes after
        # this job advanced the frame/cycle. Session retains its request-time
        # state on errors; only its exact still-current worker receipt may use
        # this exception. Opening/resource/round changes remain hard boundaries.
        for key in fields:
            if key in state and key in current and state[key] != current[key]:
                return False
        result = receipt.get("resultContext") or {}
        if any(key in receipt and key in current and receipt[key] != current[key]
               for key in ("openingId", "resourceIdentity")):
            return False
        return all(key not in current or value == current[key] for key, value in result.items())

    def _failure_event_is_current(self, event):
        return bool(self.runtime.failure_event_is_current(event))

    def _native_action(self, action):
        if self._closing or self._closed:
            return
        if action == "toggle-panel":
            self.toggleControlsKeyboard()
            return
        if action == "toggle-sheet-visibility":
            self.toggleAlignedVisibility()
            return
        if action == MANUAL_PICKER_ACTION:
            state = self.runtime.snapshot()
            if self._is_package_season(state) and not state.get("manualAlignmentSession"):
                return
            if self._manual_map_picker is not None:
                self._manual_map_picker.toggle(source="hotkey")
            return
        aliases = {"map": "map", "escape": "close_map", "candidate-prev": "previous_candidate",
                   "candidate-next": "next_candidate", "confirm-round": "confirm_route",
                   "cycle-floor": "cycle_floor", "end-round": "end_round", "start-round": "start_round",
                   "toggle-round": "toggle_round", "toggle-sheet-visibility": "toggle_sheet_visibility"}
        command = aliases.get(action)
        if command:
            if command in {"map", "close_map"} and not self._map_round_ready(opening=command == "map"):
                return
            if command == "close_map":
                self._close_map_from_input(dict(inputSequence=self._map_input_sequence, inputSource="escape"))
                return
            if command == "toggle_round":
                if not (self.session.snapshot.get("roundActive") or self.session.snapshot.get("roundPreparing")):
                    self._start_round(show_controls=False)
                    return
                command = "end_round"
            # G's visual map settles on the producer's existing prepare loop,
            # not by reading a frozen frame on the UI thread.
            if command == "map":
                self._invalidate_display()
            elif command in {"capture_now", "close_map", "end_round", "toggle_round"}:
                self._revoke_runtime("input-" + command)
            if command == "start_round":
                self._start_round(show_controls=False)
            else:
                self.session.dispatch(command)

    def _convert_client_geometry(self, payload):
        """Keep H in capture pixels; convert only HWND origin/window DIP size."""
        x, y = int(payload.get("originX", 0)), int(payload.get("originY", 0))
        width, height = int(payload["clientWidth"]), int(payload["clientHeight"])
        if os.name != "nt":
            payload["deviceScale"] = 1.0
            return
        class Rect(ctypes.Structure):
            _fields_ = [(name, ctypes.c_long) for name in ("left", "top", "right", "bottom")]
        class Monitor(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", Rect), ("rcWork", Rect),
                        ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.MonitorFromRect.argtypes = [ctypes.POINTER(Rect), wintypes.DWORD]
        user.MonitorFromRect.restype = wintypes.HANDLE
        user.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Monitor)]
        user.GetMonitorInfoW.restype = wintypes.BOOL
        rectangle = Rect(x, y, x+width, y+height)
        handle = user.MonitorFromRect(ctypes.byref(rectangle), 2)
        info = Monitor(); info.cbSize = ctypes.sizeof(info)
        if not handle or not user.GetMonitorInfoW(handle, ctypes.byref(info)):
            raise OSError("无法读取目标显示器")
        from client_screen_geometry import project_client_geometry
        projection = project_client_geometry((x, y), (width, height), info.szDevice,
            (info.rcMonitor.left, info.rcMonitor.top, info.rcMonitor.right, info.rcMonitor.bottom),
            QGuiApplication.screens())
        payload["deviceScale"] = projection.device_scale
        payload["originX"], payload["originY"] = projection.origin_x, projection.origin_y
        self._trace("geometry-verified", payload=payload, window=dict(name="aligned",
            origin=[projection.origin_x, projection.origin_y], deviceScale=projection.device_scale,
            screen=projection.diagnostics["selectedQtScreen"]), diag=projection.diagnostics)
        window = self.windows._windows.get("aligned")
        if window is not None:
            window.setScreen(projection.screen)

    def _watch_foreground(self):
        if self._closed or self._closing or self._binding_suspended:
            return
        if self._reference.get("s1CandidateReference") and self._edit is None:
            # Historical private evidence can withdraw a candidate without a
            # new capture/session completion. Recheck the static owner too.
            if self.runtime.reference_payload() is None:
                self._clear_reference()
                self.changed.emit()
        if self._edit is not None:
            self._show_reference_current()
        state = self.session.snapshot
        pending = state.get("pendingAction") if self.session.busy else ""
        if pending in {"end_round", "stop_round", "reset_round", "bind_capture", "close_map", "toggle_round"}:
            # Session's applied snapshot can still describe the previous round
            # while this terminal/rebinding job drains. It cannot re-arm an
            # obsolete return plan, even across repeated background ticks.
            self._clear_focus_return_plan()
            return
        actual = self.runtime.snapshot()
        active = actual.get("roundActive", state.get("roundActive"))
        if not self._bound or not active:
            self._clear_focus_return_plan()
            return
        try:
            foreground = self._native_windows.foreground_window()
            if foreground != int(self._bound or 0):
                first_loss = not self._waiting_foreground
                self._waiting_foreground = True
                self._map_was_open = self._map_was_open or actual.get("mapOpen", state.get("mapOpen")) or (self.session.busy and self._requested_action in {"map", "capture_now", "fit_manual_frame"})
                if first_loss:
                    self._trace("foreground-change", state=actual, reason="game-lost-foreground",
                                window=self._foreground_details(foreground))
                    # Revoke before the worker can finish; returning to the same
                    # HWND/size does not make a pre-focus-loss frame current.
                    self._revoke_runtime("foreground-lost")
                    self._focus_loss_map_sequence = self._map_input_sequence
                    self._reset_map_input("foreground-lost")
                    self.session.cancelPending("foreground-lost")
                if not self._reference_focus_allowed():
                    self.windows.hide("reference")
                    self._trace("hide", payload=self._reference, reason="game-not-foreground",
                                window=dict(name="reference", visible=False))
            elif self._waiting_foreground:
                if self.session.busy:
                    return
                manual_floor = self._manual_floor_observation_ready(actual)
                if (self._is_package_season(actual) and self._map_was_open
                        and not manual_floor and not self._native_candidate_preview_ready(actual)):
                    return
                self._waiting_foreground = False
                self._trace("foreground-change", state=actual, reason="game-regained-foreground",
                            window=self._foreground_details(foreground))
                if self._focus_loss_map_sequence == self._map_input_sequence:
                    # Restore intent only at this synchronous return boundary,
                    # never from a later snapshot/receipt after another press.
                    self.input.resetMapInput(bool(self._map_was_open))
                self._focus_loss_map_sequence = None
                if self._map_was_open:
                    self._map_was_open = False
                    self._invalidate_display("foreground-return-recapture")
                    self.session.dispatchWithPayload("fit_manual_frame" if manual_floor else "capture_now",
                                                     dict(foregroundReturn=True))
                else:
                    self.showReference()
                    self._sync_player(self.runtime.reference_payload(), actual)
            elif self._aligned:
                if self.session.busy:
                    return
                if self.runtime.render_payload(self._last_render_token) is None:
                    self._revoke_runtime("capture-context-changed")
                    self._message = "窗口或显示环境已变化，请重新连接游戏窗口"
                    self.session.refreshRuntime()
                elif (self.settings.values.get("sheetVisibilityEnabled", True)
                      and not self.windows.snapshot.get("aligned", {}).get("visible")):
                    self.windows.show("aligned")
        except OSError:
            self.windows.hide("aligned")

    def _foreground_details(self, foreground):
        """Read identifiers only; never titles, foreign paths or activation."""
        details = dict(name="foreground", expectedHwnd=str(self._bound), observedHwnd=str(foreground),
                       ownerRole="bound-game" if foreground == int(self._bound or 0) else "other")
        process_id = getattr(self._native_windows, "window_process_id", None)
        if callable(process_id) and foreground:
            try:
                details["observedPid"] = process_id(foreground)
            except OSError:
                details["observedPid"] = None
        for name, window in self.windows._windows.items():
            try:
                if window.isVisible() and int(window.winId()) == foreground:
                    details["ownerRole"] = "assistant:" + name
                    break
            except (AttributeError, RuntimeError, TypeError, ValueError):
                pass
        return details

    def _private_experiment_notice(self, name, event):
        """Report only a current runtime experimental transition, never a grant."""
        if not self.runtime.private_experiment_event_is_current(event):
            return
        state = self.runtime.snapshot()
        if (self._pending_context or not state.get("roundActive")
                or any(event.get(key) != state.get(key) for key in ("epoch", "season", "mode", "roundId"))):
            return
        experiment = state.get("privateExperiment") or {}
        locked = name == "private-experimental-locked"
        if (not locked and (event.get("reason") != "private-contradiction-recovery"
                or not event.get("privatePreviousLockMapId"))):
            return  # UNKNOWN/unconfirmed singleton recovery is not a contradiction.
        if (not event.get("privatePoolId") or any(event.get(key) != experiment.get(key) for key in
                ("privatePoolId", "privatePoolRevision", "privateResourceDigest"))):
            return
        if (not (experiment.get("privateExperimental") is True or state.get("s1FormalRoundLock"))
                or experiment.get("privateExperimentalLocked") is not locked):
            return
        map_id = experiment.get("privateLockMapId") if locked else ""
        if locked and (not isinstance(map_id, str) or not map_id):
            return
        key = (state.get("season"), state.get("mode"), state.get("roundId"),
            event["privatePoolId"], event["privatePoolRevision"], locked, map_id)
        if key == self._private_experiment_notice_state:
            return
        self._private_experiment_notice_state = key
        if locked and state.get("s1FormalRoundLock"):
            # Lock may commit after the first current-frame material paint.
            # Synchronize identity text without changing image/pose authority.
            token = self._aligned.get("token")
            material = self.runtime.render_payload(token) if token else None
            if material is not None and material.get("mapId") == map_id:
                self._aligned.update({key: material.get(key) for key in
                    ("identityPhase", "identityLocked", "provisional", "durableMapId")})
            self._message = "地图已锁定 · " + map_id
            self.notificationRequested.emit("地图已锁定", "已确认地图 " + map_id + "，后续开图将只核对该图当前位置。", "info")
        elif locked:
            self._message = "实验锁定（未正式校准） · " + map_id
            self.notificationRequested.emit("实验锁定（未正式校准）", "实验地图 " + map_id + "，请以实机效果为准。", "info")
        else:
            self._message = "结构矛盾 · 已恢复候选识别"
            self.notificationRequested.emit("结构矛盾，恢复识别",
                "新结构与锁定地图矛盾，已解除锁定并恢复候选识别，下次开图继续核对。", "info")
        # Informational only. Never refresh Session or mutate/cancel its worker.
        self._sync_reference_payload(self.runtime.reference_payload())
        self.changed.emit()

    @Slot(object)
    def _on_runtime_event(self, event):
        if self._closed or self._closing or not isinstance(event, dict):
            return
        name = event.get("event", "unknown")
        if name in ('automatic-failure-sample', 'failure-sample'):
            self._trace(name, payload=event, role='diagnostics', reason=event.get('reason', ''),
                failureSample=event.get('failureSample', {}),
                **({'mapAttempt': event['mapAttempt']} if 'mapAttempt' in event else {}))
            return  # Evidence delivery has no presentation or recognition authority.
        if name == "map-capture-diagnostic":
            self._trace("map-capture", payload=event, role="runtime", reason=event.get("reason", ""),
                phase=event.get("phase"), mapAttempt=map_attempt(event.get("mapAttempt")),
                diag={key: event[key] for key in ("capture", "observation", "exception") if key in event})
            return  # Observational metadata has no display or input authority.
        if name == "map-preparation":
            details = event.get("preparation") or {}
            request = details.get("requestScope") or {}
            correlation = map_attempt(dict(details, requestGeneration=request.get("generation")))
            self._trace(name, payload=event, role="runtime", reason=event.get("reason", ""),
                phase=details.get("phase"), diag=details, mapAttempt=correlation,
                decision=dict(openingId=details.get("openingId"), attemptId=details.get("attemptId"),
                    ordinal=details.get("ordinal")))
            return
        if name == 'recognition-diagnostic':
            self._trace(name, payload=event, role='recognition', reason=event.get('reason', ''),
                recognitionDiagnostics=event.get('recognitionDiagnostics', {}))
            return  # Diagnostics never enter presentation transitions.
        if self._diagnostics is not None:
            produced = event.get("producedAt")
            self._diagnostics.record("runtime-event-received", eventName=name, reason=event.get("reason"),
                token=event.get("token"), frameId=event.get("frameId"), floor=event.get("floor"),
                producedAt=produced,
                deliveryMs=(time.monotonic()-produced)*1000 if type(produced) in (int, float) else None)
        payload, decision = event, {}
        if name == "group-state":
            identity = event.get("identity") or {}
            payload = dict(event, **identity)
            decision = dict(decision=dict(rankVerdict=event.get("rankVerdict", {}),
                                          groupEvidence=event.get("groupEvidence", {})))
        self._trace(name, payload=payload, reason=event.get("reason", ""),
                    role="runtime", status=event.get("status"),
                    diag={key: event.get(key) for key in ("poseResult", "poseAttempt", "groupMemberIds", "invalidationOrigin",
                        *self.runtime._private_diagnostic_fields()) if key in event},
                    **({'fitReport': event['fitReport']} if 'fitReport' in event else {}),
                    **({'mapAttempt': event['mapAttempt']} if 'mapAttempt' in event else {}),
                    **decision)
        if name == "map-fit-incomplete":
            # A finalized historical segment is independent of the current open.
            # It cannot mutate current runtime/input/display state.
            key = ("map-fit-incomplete", event.get("reportId") or (self._failure_notice_scope(event), event.get("epoch")))
            if key not in self._notified:
                from client_fit_reporting import incomplete_problem
                self._notified.add(key)
                problem = incomplete_problem(event)
                if problem is None:
                    return
                self.errorReported.emit(problem)
                notice_key = ("opening-failure-notice", self._failure_notice_scope(event))
                if self._failure_event_is_current(event) and notice_key not in self._notified:
                    self._notified.add(notice_key)
                    if event.get("terminationReason") in {"end_round", "stop_round", "reset_round", "end-round", "stop-round", "input-end_round"}:
                        self._notified.add(("round-end-incomplete", event.get("season", "s0"), event.get("mode"), event.get("roundId")))
                    self.notificationRequested.emit(problem["title"], problem["summary"], problem["kind"])
        elif name == "map-fit-waiting":
            state = self.runtime.snapshot()
            if all(event.get(k) == state.get(k) for k in
                   ("epoch", "season", "mode", "roundId", "cycleId", "generation")) and state.get("mapOpen"):
                self._message = "正在继续核对地图位置，请保持地图打开"
                self.changed.emit()
        elif name == "round-started":
            # This event is emitted only after capture activation succeeds,
            # before the first recognition/fit worker can finish.
            self._notify_session_transitions(self.runtime.snapshot())
        elif name in {"private-experimental-locked", "private-experimental-unlocked"}:
            self._private_experiment_notice(name, event)
        elif name == "s1-candidate-pool-changed":
            state = self.runtime.snapshot()
            if (not self._pending_context and self.runtime.private_experiment_event_is_current(event)
                    and state.get("s1FormalRoundLock") and not state.get("identityLocked")):
                remaining = int(state.get("s1RemainingCandidateCount", 0))
                self._message = "正在核对地图 · 剩余 " + str(remaining) + " 个候选"
                self.changed.emit()
                should_probe = remaining == 1 or (remaining > 1 and not state.get("displayAuthorized"))
                if (should_probe and state.get("mapOpen") and self._bound
                        and self._pointer_drag is None
                        and not self.resources.busy and not self.resources.pendingKind
                        and not state.get("resourceLocked")
                        and self._native_candidate_preview_ready(state)
                        and "observe_candidate_floor" in state.get("availableCommands", ())):
                    if self.session.busy:
                        # Don't drop the final 1-candidate or provisional display probe if
                        # an earlier worker just finished; retry once after 150ms.
                        QTimer.singleShot(150, self._retry_candidate_floor_probe)
                    else:
                        try:
                            if self._native_windows.foreground_window() == int(self._bound):
                                self._last_manual_floor_observation_at = time.monotonic()
                                self.session.dispatch("observe_candidate_floor")
                        except OSError:
                            pass
        elif name == "private-pool-observed":
            return  # Runtime/trace diagnostics only; no notification or refresh.
        elif name == "sibling-material-pending":
            if self._pending_context:
                self._trace("drop-event", payload=event, reason="presentation-context-pending")
                return
            self._prepare_sibling_material(event)
        elif name == "render-material-accepted":
            self.session.dispatchMaintenance("remember_render_material", {"renderToken": event.get("token")})
        elif name in {"sibling-rolled-back", "sibling-committed"}:
            if self._pending_aligned and event.get("token") == self._pending_aligned.get("token"):
                self.images.finish_staging(event["token"], name == "sibling-committed")
                self._pending_aligned = {}
                self._material_timer.stop()
                self.changed.emit()
        elif name in {"render-ready", "reference-ready", "group-state", "pose-result", "identity-committed"}:
            state = self.runtime.snapshot()
            context = (state.get("mode", self._applied_context[0]), state.get("profileId", self._applied_context[1]), state.get("season", "s0"))
            if self._pending_context or context != self._applied_context:
                self._trace("drop-event", payload=event, reason="presentation-context-pending")
                return
            # The worker can have a valid group pose while its identity review
            # continues. Present it without changing Session's request/frame ID.
            self._present_runtime_state(state, trigger=name)
        elif name == "render-revoked":
            if event.get("mapClosed") and self._automatic_live:
                self._sync_player(*self.runtime.player_reference_state())
            if self._reference.get("s1CandidateReference"):
                # Read the current owner, never replay a queued event's sheet.
                # A normal close retains it; switching/failed work clears it
                # before that worker can block or complete.
                self._sync_reference_payload(self.runtime.reference_payload())
            # Runtime may close after preparation/probe failure without a key
            # edge. Reconcile only that exact input and still-current lifetime;
            # a queued old close must never flip a newer open back to closed.
            if (event.get("mapClosed") is True
                    and type(event.get("inputSequence")) is int
                    and event["inputSequence"] == self._map_input_sequence
                    and self._bound and event.get("inputWindow") == str(self._bound)):
                state = self.runtime.snapshot()
                fields = ("epoch", "season", "mode", "profileId", "roundId", "frameId", "generation", "cycleId")
                if (state.get("mapOpen") is False
                        and all(key in event and event[key] == state.get(key) for key in fields)
                        and str(state.get("capture", {}).get("hwnd", "")) == str(self._bound)):
                    self._reset_map_input("runtime-map-closed")
            if not self._last_render_token or self.runtime.render_payload(self._last_render_token) is None:
                self._withdraw_expired_source(event.get("reason") or "render-revoked")
                self.changed.emit()
        elif name == "aligned-visibility-changed":
            if self.runtime.snapshot().get("alignedVisible") is False:
                self.windows.hide("aligned")
                self._trace("hide", payload=self._aligned, reason="preference-disabled",
                            window=dict(name="aligned", visible=False))
                self.changed.emit()

    def _track_map(self):
        if (self._closed or self._closing or self._binding_suspended or not self._bound or self.session.busy
                or self.resources.busy or self.resources.pendingKind or self._pointer_drag is not None):
            return
        state = self.session.snapshot
        if not state.get("roundActive") or state.get("resourceLocked"):
            return
        if self._pending_context or state.get("contextPending"):
            return
        if self._native_candidate_preview_ready(state) and not state.get("mapRecoveryPending"):
            if (not state.get("mapOpen")
                    or "observe_candidate_floor" not in state.get("availableCommands", ())):
                return
            pending_floor = bool(
                state.get("floorRequired")
                or getattr(self.runtime, "has_pending_floor_intent", lambda: False)()
            )
            if not pending_floor and state.get("displayAuthorized"):
                # Event-driven once displayed: keyboard hotkeys and mouse clicks
                # drive close/floor/drag transitions; no idle 0.5s background polling.
                return
            now = time.monotonic()
            interval = .15 if pending_floor else .25
            if now - self._last_manual_floor_observation_at < interval:
                return
            try:
                if self._native_windows.foreground_window() == int(self._bound):
                    self._last_manual_floor_observation_at = now
                    self.session.dispatch("observe_candidate_floor")
            except OSError:
                self._revoke_runtime("foreground-query-failed")
            return
        if self._is_package_season(state) and not self._native_candidate_preview_ready(state):
            # Only an existing open cycle or its explicit bounded recovery is
            # eligible. Unknown canvas frames may preserve that cycle; this
            # timer cannot invent a new opening after close/end.
            if (not (state.get("mapOpen") or state.get("mapRecoveryPending"))
                    or not self._manual_floor_observation_ready(state)
                    or "observe_manual_floor" not in state.get("availableCommands", ())):
                return
            recovery = None
            if state.get("mapRecoveryPending"):
                recovery = self.runtime.map_open_recovery_status()
                if not recovery.get("pending"):
                    self.runtime.cancel_map_open_recovery(recovery.get("reason", "recovery-expired"))
                    self.session.refreshRuntime()
                    return
                if not recovery.get("due"):
                    return
            now = time.monotonic()
            interval = (.15 if (state.get("floorRequired") or getattr(self.runtime, "has_pending_floor_intent", lambda: False)())
                        else .25 if not state.get("displayAuthorized") else .5)
            if now - self._last_manual_floor_observation_at < interval:
                return
            try:
                if self._native_windows.foreground_window() == int(self._bound):
                    self._last_manual_floor_observation_at = now
                    if recovery is not None:
                        self.session.dispatchWithPayload("observe_manual_floor", dict(recoveryId=recovery["id"]))
                    else:
                        self.session.dispatch("observe_manual_floor")
            except OSError:
                self._revoke_runtime("foreground-query-failed")
            return
        if state.get("mapRecoveryPending"):
            recovery = self.runtime.map_open_recovery_status()
            if not recovery.get("pending"):
                self.runtime.cancel_map_open_recovery(recovery.get("reason", "recovery-expired"))
                self.session.refreshRuntime()
                return
            if not recovery.get("due"):
                return
            try:
                if self._native_windows.foreground_window() == int(self._bound):
                    self.session.dispatchWithPayload("recover_map_open", dict(recoveryId=recovery["id"]))
            except OSError:
                self._revoke_runtime("foreground-query-failed")
            return
        if not state.get("mapOpen"):
            return
        if "refresh_map" not in state.get("availableCommands", ()):
            return
        try:
            if self._native_windows.foreground_window() == int(self._bound):
                self.session.dispatch("refresh_map")
        except OSError:
            self._revoke_runtime("foreground-query-failed")

    @Slot()
    def requestClose(self):
        if self._closing:
            return
        self._closing = True
        self._reset_map_input("client-close-requested")
        self.lifecycleEvent.emit(dict(stage="close-requested", closing=True, closeReady=False))
        self._discovery_timer.stop()
        self._startup_timer.stop()
        self._foreground_timer.stop()
        self._tracking_timer.stop()
        self._context_timer.stop()
        self.runtime.stop_private_evidence()
        self._material_timer.stop()
        self.input.shutdown()
        self.capture.disable()
        self._revoke_runtime("client-close-requested")
        self.session.stop()
        if self.resources.pendingKind:
            self.resources.confirmOperation(False)
        if self.resources.canCancel:
            self.resources.cancel()
        for writer in self.close_writers:
            cancel = getattr(writer, "cancel", None)
            if callable(cancel):
                cancel()
            state = getattr(writer, "snapshot", {})
            if isinstance(state, dict) and state.get("pendingKind") and hasattr(writer, "confirmOperation"):
                writer.confirmOperation(False)
        self.changed.emit()
        self._close_timer.start()
        self._finish_close()

    def _finish_close(self):
        if self._close_ready or self._closed:
            return
        pools = dict(session=self.session._pool.activeThreadCount(),
                     resources=self.resources.pool.activeThreadCount(), settings=self.settings.pool.activeThreadCount(),
                     privateEvidence=int(bool(self.runtime.private_evidence_busy)))
        for index, writer in enumerate(self.close_writers):
            pool = getattr(writer, "pool", getattr(writer, "_pool", None))
            if pool is not None:
                pools[type(writer).__name__ + str(index)] = pool.activeThreadCount()
        hook_running = bool(self.input.snapshot.get("hookRunning", False))
        writes = (bool(self.settings.pendingWrites)
                  or any(bool(getattr(writer, "pendingWrites", False)) for writer in self.close_writers))
        wait_state = (tuple(pools.values()), hook_running, writes)
        if wait_state != self._last_close_wait:
            self._last_close_wait = wait_state
            self.lifecycleEvent.emit(dict(stage="close-draining", pools=pools,
                                         hookRunning=hook_running, pendingWrites=writes))
        if hook_running or writes or any(pools.values()):
            return
        self._close_timer.stop()
        self._close_ready = True
        self.changed.emit()
        # Close vetoes belong to normal window interaction, not a completed
        # application shutdown. Hide all owned surfaces before requesting quit.
        self.windows.shutdown()
        self.lifecycleEvent.emit(dict(stage="close-ready", closing=True, closeReady=True, hookRunning=False))
        self.quitRequested.emit()

    def shutdown(self):
        self._closed = True
        self._player_tracker.shutdown()
        self._discovery_timer.stop()
        self._startup_timer.stop()
        self._close_timer.stop()
        self._foreground_timer.stop()
        self._context_timer.stop()
        self._tracking_timer.stop()
        self.runtime.set_event_callback(None)
        self.input.shutdown()
        self.capture.shutdown()
        self._game_focus.shutdown()
        self.cancelReferenceEdit()
        self._invalidate_display()
