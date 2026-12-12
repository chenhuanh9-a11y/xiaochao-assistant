import os
from pathlib import Path
import sys
from threading import RLock
from time import monotonic, sleep
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QObject, Property, QUrl
from PySide6.QtGui import QGuiApplication, QImage
from PySide6.QtQml import QQmlApplicationEngine

ROOT = Path(__file__).resolve().parents[1]
QT_ROOT = ROOT / "experiments/qt_quick"
sys.path[:0] = [str(QT_ROOT), str(ROOT / "app")]
from client_live_runtime import LiveRuntime
from client_coordinator import ClientCoordinator
from alignment_core_v2 import AlignmentCandidate
from player_live_tracker import NativeSampler, PlayerLiveTracker, TrackingSession, resolve_anchor
from player_dead_reckoning import PlayerContext
from player_motion_sensors import StaminaObservation, StaminaState
from shared_structure_reference import SharedStructureReference


@pytest.fixture(scope="module")
def gui():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QGuiApplication.instance() or QGuiApplication([])


def wait(gui, condition):
    limit = monotonic() + 3
    while not condition() and monotonic() < limit:
        gui.processEvents()
        sleep(0.002)
    assert condition()


def sheet():
    return dict(mode="nightmare", mapId="map", durableMapId="map", floor="1", season="s0",
                roundId=3, engineIdentity=4, captureGeneration=2, token="sheet", displayGeneration=1,
                resourceIdentity="author", identityLocked=True, referenceAuthorized=True,
                playerDisplayBridge=np.eye(3).tolist(), pixels=np.zeros((60,100,4), np.uint8))


def opening_source(x, y, ref=None):
    frame = np.zeros((750, 1334, 3), np.uint8)
    render = np.array([[1, 0, 754.5-x], [0, 1, 374.5-y], [0, 0, 1]])
    return np.eye(3), frame, render, ref, None


def reference():
    occupied = np.ones((100,100), np.uint8)
    return SharedStructureReference(occupied, occupied, {}, Path("fixture"), unknown_mask=occupied*0)


class Sampler:
    focused = True
    held = {"W"}
    sprint = None
    def foreground(self, hwnd):
        return self.focused
    def keys(self):
        return self.held
    def capture(self, hwnd, cancelled):
        return (0, (False,0,1), (StaminaObservation(StaminaState.NORMAL), None),
                np.zeros((40,40), np.uint8), self.sprint)


@pytest.mark.parametrize("mode", ["nightmare", "difficult"])
def test_committed_frame_to_structure_anchor(mode):
    _, capture, render, _, _ = opening_source(10, 15)
    row = dict(sheet(), frameId="frame", generation=9, cycleId=8, liveAuthorization=True,
               poseFinalVerified=True, matrix=render, mode=mode)
    current = dict(row, playerDisplayBridge=[[2,0,4],[0,2,6],[0,0,1]])
    ref = reference()
    runtime = SimpleNamespace(_render=row, _reference_sheet=current, _lock=RLock(),
        _render_capture_context=None, _display_current=lambda r: True,
        _capture_is_current=lambda *a: True, _identity_fields=lambda: dict(identityLocked=True, durableMapId="map"),
        _verify_resource_read_scope=lambda e: None,
        _engine=SimpleNamespace(qt_shared_provider=lambda *a:ref),
        _player_opening_frame=(3,8,9),
        _remember_proposals={"sheet":dict(frame=capture,fit={},playerStructure=ref)})
    frame, args = LiveRuntime.player_anchor_source(runtime,"sheet",None)
    xy, structure, _ = resolve_anchor(args,lambda:False)
    assert xy == (24,36) and structure is ref
    assert LiveRuntime.player_anchor_source(runtime,"sheet",frame) is None
    row.update(frameId="dragged", generation=10)
    assert LiveRuntime.player_anchor_source(runtime,"sheet",None) is None
    row.update(frameId="frame", generation=9)
    row["transient"] = True
    assert LiveRuntime.player_anchor_source(runtime,"sheet",None) is None


@pytest.mark.parametrize("icon,shift,expected", [
    (True, False, .52423), (None, True, .52423), (False, True, .29894),
    (None, False, .29894),
])
@pytest.mark.parametrize("keys,direction", [
    ("W", (0,-1)), ("A", (-1,0)), ("D", (1,0)), ("S", (0,1)),
    ("WA", (-1,-1)), ("WD", (1,-1)), ("SA", (-1,1)), ("SD", (1,1)),
])
def test_gait_distance_in_eight_directions(keys, direction, icon, shift, expected):
    from player_dead_reckoning import ReckoningConfig
    sampler = Sampler()
    sampler.sprint = icon
    sampler.held = set(keys)
    if shift:
        sampler.held.add("SHIFT")
    session = TrackingSession(PlayerContext("difficult","map","1","res",3), sampler, ReckoningConfig(50))
    session.anchor((50,50), reference(), 0)
    for tick in range(61):
        position, _ = session.tick(12, tick/60, lambda:False)
    unit = direction / np.linalg.norm(direction)
    assert position == pytest.approx(50 + unit*50*expected, abs=.001)


def test_worker_integrates_calibrates_and_releases_keys_on_focus_loss():
    sampler = Sampler()
    session = TrackingSession(PlayerContext("difficult","map","1","res",3), sampler)
    ref = reference()
    session.anchor((50,50),ref,0)
    session.tick(12,0,lambda:False)
    for tick in range(1, 21):
        session.tick(12, tick / 20, lambda:False)
    session.anchor((50,40),ref,1)
    assert session.engine.structure_units_per_hall_width == pytest.approx(33.45, abs=.1)
    session.tick(12,1,lambda:False)
    for tick in range(21, 41):
        pose = session.tick(12, tick / 20, lambda:False)
    assert pose[0] == pytest.approx((50,30))
    sampler.focused = False
    assert session.tick(12,3,lambda:False) is None
    sampler.focused, sampler.held = True, set()
    assert session.tick(12,10,lambda:False)[0] == pytest.approx((50,30))
    sampler.held, sampler.sprint = {"W"}, True
    session.tick(12,11,lambda:False)
    for tick in range(221, 241):
        pose = session.tick(12, tick / 20, lambda:False)
    assert pose[0][1] == pytest.approx(30-33.45*.52423, abs=.01)


@pytest.fixture
def aligned_runtime():
    # Seed the alignment result at the core's normal commit boundary. Only
    # window capture, input and the absent wall resource are stand-ins.
    rt = LiveRuntime(engine_factories={}, evidence_kind="live-client-capture",
        capture_provider=SimpleNamespace(generation=2, is_current=lambda ctx, generation: generation == 2))
    rt._engine = SimpleNamespace(qt_shared_provider=lambda *args: None)
    rt._active = True
    rt._observe_map_open("map", {"openIntent": True})
    rt._map_id = rt._durable_map_id = "map"
    rt._gate = SimpleNamespace(confirmed_id="map")
    rt._floor = rt._observed_floor = "1"
    rt._floor_required = False
    data = dict(sheet(), engineIdentity=id(rt._engine), profileId=rt._profile,
                roundId=rt._round, displayGeneration=rt._display_generation)
    rt._reference_sheet = data
    rt._core.begin_observation(cycle_id=rt._cycle, map_id="map", floor="1", frame_generation=1)
    fit = AlignmentCandidate("map", "1", np.eye(3), "initial-structure-v2", 1,
        confidence=1, anchor_count=1, current_frame_verified=True, residual_verified=True,
        global_residual_verified=True)
    grant = rt._core.authorize(rt._core.adjudicate(fit))
    assert rt._core.commit(grant)
    _, capture, render, _, _ = opening_source(30, 40)
    rt._render = dict(data, token="render", authorizationId=grant.authorization_id,
        epoch=rt._epoch, cycleId=rt._cycle, generation=1, frameId="frame", matrix=render,
        poseFinalVerified=True, liveAuthorization=True, requiresMaterialAck=True)
    rt._group = SimpleNamespace(tracking_by_floor={"1":{}})
    rt._register_material_proposal(rt._render, capture, {}, None, rt._group)
    return rt


@pytest.mark.parametrize("close_before_sync", [False, True])
def test_material_ack_first_move_reopen_and_clear(gui, aligned_runtime, close_before_sync):
    rt = aligned_runtime
    tracker = PlayerLiveTracker(sampler=Sampler())
    coord = SimpleNamespace(runtime=rt, _player_tracker=tracker, _automatic_live=True,
        _bound=12, _closing=False, _closed=False, _binding_suspended=False, _pending_context=None,
        _waiting_foreground=False, resources=SimpleNamespace(busy=False, pendingKind=None),
        _reference={}, _edit=None, _last_material_ack=None)
    coord._sync_player = lambda *args: ClientCoordinator._sync_player(coord, *args)
    try:
        coord._sync_player(*rt.player_reference_state())
        assert not tracker.marker and tracker.frame is None
        if close_before_sync:
            assert rt.acknowledge_render_material("render")["success"]
            rt.invalidate("map-closed")
            rt.invalidate("map-closed")  # urgent close followed by queued close_map
            assert rt._render is None
            coord._sync_player(*rt.player_reference_state())
        else:
            # Use the actual Image.Ready receipt path, including its geometry checks.
            from route_display_notice import FallbackNoticeTracker
            coord._fallback_notices = FallbackNoticeTracker()
            data = dict(rt._render, originX=0, originY=0, clientWidth=100, clientHeight=60, deviceScale=1)
            ClientCoordinator._accept_current_material(coord, data, dict(token="render", visible=True,
                validPayload=True, materialReady=True, sourceMatchesPayload=True, geometry=[0,0,100,60]))
            wait(gui, lambda: tracker.ready)
            assert tracker.marker == pytest.approx(dict(u=.3, v=2/3))
            assert tracker.timer.isActive()
            wait(gui, lambda: tracker.marker.get("v", 1) < 2/3)
            rt.invalidate("map-closed")
            coord._sync_player(*rt.player_reference_state())
        wait(gui, lambda: tracker.marker.get("v", 1) < 2/3)
        assert tracker.statusReason == "tracking-wall-unknown"
        tracker.sync(rt.reference_payload(), 12, False)
        last = tracker.marker.copy()
        assert last and not tracker.timer.isActive()
        tracker.sync(rt.reference_payload(), 12, False, ("next-frame", opening_source(40,30)))
        assert tracker.marker == last
        wait(gui, lambda: tracker.marker.get("u") == .4)
        assert tracker.marker["v"] == .5
        old = tracker.anchor_cancel
        tracker.clear()
        tracker._receive(("anchor", old, ((40,30),None), "anchored"))
        assert not tracker.marker
    finally:
        tracker.shutdown()


@pytest.mark.parametrize("action", ["map", "fit_manual_frame"])
def test_reopen_without_new_fit_keeps_tracking_until_focus_loss(gui, aligned_runtime, action):
    rt = aligned_runtime
    tracker = PlayerLiveTracker(sampler=Sampler())
    coord = SimpleNamespace(runtime=rt, _player_tracker=tracker,
        session=SimpleNamespace(snapshot={}), changed=SimpleNamespace(emit=lambda: None),
        _invalidate_display=lambda reason: None)
    try:
        assert rt.acknowledge_render_material("render")["success"]
        rt.invalidate("map-closed")
        tracker.sync(rt.reference_payload(), 12, True, rt.player_anchor_source("sheet", None))
        wait(gui, lambda: tracker.marker.get("v", 1) < 2/3)
        initial = tracker.marker["v"]
        ClientCoordinator._revoke_runtime(coord, "map-key-open")
        ClientCoordinator._action_requested(coord, action, {"openIntent": True})
        assert tracker.map_open and tracker.timer.isActive()
        wait(gui, lambda: tracker.marker["v"] < initial)
        ClientCoordinator._revoke_runtime(coord, "map-closed")
        assert not tracker.map_open and tracker.timer.isActive()
        ClientCoordinator._revoke_runtime(coord, "foreground-lost")
        assert not tracker.marker and not tracker.timer.isActive()
    finally:
        tracker.shutdown()


def test_close_anchor_revoked_on_floor_change(aligned_runtime):
    rt = aligned_runtime
    assert rt.acknowledge_render_material("render")["success"]
    rt.invalidate("map-closed")
    rt.invalidate("floor-changed")
    assert rt.player_anchor_source("sheet", None) is None


def test_live_tracking_faction_and_disable_retire_player_work_only(gui, aligned_runtime):
    from client_settings import DEFAULTS

    runtime = aligned_runtime
    runtime.configure_settings(DEFAULTS)
    generation = runtime._settings_generation
    tracker = PlayerLiveTracker(sampler=Sampler())
    data = sheet()
    source = ("frame", opening_source(30, 20, reference()))
    try:
        tracker.sync(data, 12, False, source)
        wait(gui, lambda: tracker.ready)
        assert tracker.session.engine.ground_speed() == pytest.approx(25)
        old_anchor = tracker.anchor_cancel

        hunter = {**DEFAULTS, "playerTrackingFaction": "hunter"}
        runtime.configure_settings(hunter)
        assert tracker.configure(hunter)
        assert old_anchor.is_set() and not tracker.marker
        tracker.sync(data, 12, False, source)
        wait(gui, lambda: tracker.ready)
        assert tracker.session.engine.ground_speed() == pytest.approx(27.5)

        tracker.sync(data, 12, True)
        tracker._tick()
        old_tick = tracker.pending
        assert old_tick is not None
        disabled = {**hunter, "playerTrackingEnabled": False}
        runtime.configure_settings(disabled)
        assert not tracker.configure(disabled)
        assert old_tick.is_set()
        tracker.sync(data, 12, True, source)
        wait(gui, lambda: tracker.pending is None)
        assert not tracker.timer.isActive() and tracker.session is None and not tracker.marker
        assert tracker.statusReason == "disabled"
        assert runtime._settings_generation == generation

        assert tracker.configure(hunter)
        tracker.sync(data, 12, True)
        assert not tracker.ready and not tracker.timer.isActive()
        tracker.sync(data, 12, True, ("next-frame", source[1]))
        wait(gui, lambda: tracker.ready and tracker.timer.isActive())
    finally:
        tracker.shutdown()


def test_open_map_anchor_reuses_fit_reference_without_worker_resource_reads(aligned_runtime, gui):
    from contextlib import contextmanager
    rt = aligned_runtime
    ref = reference()
    ref.metadata["binding"] = dict(mapId="map", floor="1")
    reads = []
    @contextmanager
    def read_scope():
        reads.append("enter")
        yield
        reads.append("exit")
    def provider(*args):
        reads.append("reference")
        return ref
    rt._engine.qt_resource_read_scope = read_scope
    rt._engine.qt_shared_provider = provider
    layer = rt._display_layer(rt._engine, "map", "1", "shared-structure")
    rt._register_material_proposal(rt._render, rt._remember_proposals["render"]["frame"],
        {}, None, rt._group, player_structure=layer["playerStructure"])
    assert rt.acknowledge_render_material("render")["success"]
    tracker = PlayerLiveTracker(sampler=Sampler())
    try:
        tracker.sync(rt.reference_payload(), 12, False, rt.player_anchor_source("sheet", None))
        wait(gui, lambda:tracker.ready)
        tracker._tick()
        assert tracker.pending is None and not tracker.timer.isActive()
        assert reads == ["enter","reference","exit"]
        assert tracker.session.engine._reference is ref
    finally:
        tracker.shutdown()


@pytest.mark.parametrize("color", [None, (0, 195, 240), (240, 150, 40), (15, 230, 15), (220, 20, 210)])
def test_only_opening_focus_matters_even_without_a_disc(color):
    import cv2
    frame = np.zeros((1417, 2560, 3), np.uint8)
    args = (np.eye(3), frame, np.eye(3), None, None)
    cv2.rectangle(frame, (1634, 596), (1638, 601), (0, 195, 240), -1)
    cv2.circle(frame, (1700, 650), 8, (0, 195, 240), -1)
    if color:
        cv2.circle(frame, (170, 225), 20, color, -1)
        cv2.circle(frame, (1400, 705), 15, color, -1)
    assert resolve_anchor(args, lambda: False)[0] == pytest.approx((1465, 708), abs=1)


def test_map_refresh_cannot_reset_motion_to_opening_center(aligned_runtime):
    rt = aligned_runtime
    assert rt.acknowledge_render_material("render")["success"]
    assert rt.player_anchor_source("sheet", None)
    rt._render.update(frameId="panned", generation=2)
    assert rt.player_anchor_source("sheet", "frame") is None
    rt.invalidate("map-closed")
    assert rt.player_anchor_source("sheet", "frame") is None


def test_open_map_keeps_gait_and_motion_since_delayed_capture():
    from player_dead_reckoning import ReckoningConfig
    sampler = Sampler()
    sampler.sprint = True
    session = TrackingSession(PlayerContext("nightmare", "map", "1", "res", 3), sampler,
                              ReckoningConfig(cell_px=60))
    session.anchor((200, 200), None, 0)
    session.tick(12, 0, lambda: False)
    sampler.sprint = False  # dimmed map HUD
    for n in range(1, 11):
        pose = session.tick(12, n / 20, lambda: False, map_open=True)
    assert pose[0] == pytest.approx((200, 177))
    # An old heading in the fit must not override more recent live readings.
    corrected = session.anchor((195, 190), None, .5, (90, .2))
    assert corrected[0] == pytest.approx((195, 176.2))
    assert corrected[1] == 0
    assert session.tick(12, .6, lambda: False, map_open=True)[0] == pytest.approx((195, 171.6))
    assert session.tick(12, .7, lambda: False)[0] == pytest.approx((195, 167))
    assert session.tick(12, .8, lambda: False)[0] == pytest.approx((195, 164.5))


def test_opening_during_one_unreadable_sprint_sample_keeps_run():
    from player_dead_reckoning import ReckoningConfig
    sampler = Sampler()
    sampler.sprint = True
    session = TrackingSession(PlayerContext("difficult", "map", "1", "res", 3), sampler,
                              ReckoningConfig(cell_px=60))
    session.anchor((200, 200), None, 0)
    session.tick(12, 0, lambda: False)
    sampler.sprint = None
    session.tick(12, .11, lambda: False)
    for n in range(3, 11):
        session.tick(12, n / 20, lambda: False, map_open=True)
    assert session.pose()[0] == pytest.approx((200, 177))
    # An alignment with a fresh heading must not wipe the known sprint state.
    session.anchor((180, 180), None, .5, (90, .5))
    assert session.tick(12, .6, lambda: False, map_open=True)[0] == pytest.approx((184.6, 180))


def test_delayed_center_replays_input_not_previous_corridor_correction():
    mask = np.zeros((400, 400), np.uint8)
    mask[40:300, 100:160] = 1
    mask[240:300, 160:350] = 1
    ref = SharedStructureReference(mask, mask, {"sourceKind": "game-rendered-shared-structure",
        "roles": {"clean": "shared_mask", "validation": "shared_mask"},
        "canvas": {"cellPixels": 60}}, Path("rendered"))
    sampler = Sampler()
    sampler.held = {"D"}
    session = TrackingSession(PlayerContext("nightmare", "map", "1", "res", 3), sampler)
    session.anchor((158, 196), ref, 0)
    for n in range(11):
        session.tick(12, n/20, lambda: False, map_open=True)
    assert session.pose()[0][1] >= 240
    xy, _ = session.anchor((158, 260), ref, .5, (0, 0))
    assert xy == pytest.approx((170.5, 260))


def test_recorded_map_anchor_without_precomputed_component():
    import cv2
    path = ROOT / "experiments/dead_reckoning_calibration/formal/hall_off/00_map0.jpg"
    if not path.is_file():
        pytest.skip("phase-one map capture unavailable")
    frame = cv2.imread(str(path))
    point, _, _ = resolve_anchor((np.eye(3), frame, np.eye(3), None, None), lambda:False)
    # Independent phase-one hall_analysis.player measurement of the yellow disc.
    assert point == pytest.approx((754.23,374.65), abs=1)


def test_initial_heading_from_timestamped_map_hud():
    import cv2
    path = ROOT / "experiments/dead_reckoning_calibration/formal/heading/map00.jpg"
    if not path.is_file():
        pytest.skip("phase-one map capture unavailable")
    frame = cv2.imread(str(path))
    point, ref, sample = resolve_anchor((np.eye(3), frame, np.eye(3), None, 5), lambda:False)
    s = TrackingSession(PlayerContext("difficult","map","1","res",3), Sampler())
    assert s.anchor(point, ref, 5.1, sample)[1] == pytest.approx(115, abs=3)
    assert s.anchor(point, ref, 5.5, sample)[1] is None


def test_view_loss_expires_direction_and_reacquires_after_turn():
    class TurningSampler(Sampler):
        heading = 0

        def capture(self, hwnd, cancelled):
            return (self.heading, *super().capture(hwnd, cancelled)[1:])

    sampler = TurningSampler()
    session = TrackingSession(PlayerContext("difficult", "map", "1", "res", 3), sampler)
    session.anchor((50, 50), reference(), 0)
    assert session.tick(12, 0, lambda: False)[1] == 0
    sampler.heading = None
    assert session.tick(12, .11, lambda: False)[1] == 0
    stopped, heading = session.tick(12, .23, lambda: False)
    assert heading is None
    assert session.tick(12, .34, lambda: False) == (stopped, None)
    sampler.heading = 90
    assert session.tick(12, .45, lambda: False)[1] == 90


@pytest.mark.parametrize("mode", ["difficult", "nightmare"])
def test_running_quarter_turn_uses_intermediate_headings_across_north(mode):
    from player_dead_reckoning import ReckoningConfig

    class TurningSampler(Sampler):
        sprint = True
        full = narrow = 0

        def capture_heading(self, hwnd, cancelled):
            self.narrow += 1
            return self.angle

        def capture(self, hwnd, cancelled):
            self.full += 1
            return self.angle, *super().capture(hwnd, cancelled)[1:]

    sampler = TurningSampler()
    session = TrackingSession(PlayerContext(mode, "map", "1", "res", 3), sampler,
                              ReckoningConfig(cell_px=60))
    session.anchor((200, 200), None, 0)
    for i in range(61):
        sampler.angle = (-45 + 90 * i / 60) % 360
        xy, heading = session.tick(12, i / 60, lambda: False)
    # Exact integral of a unit-speed circular arc, scaled by sprint speed.
    target = (200, 200 - 46 * 2 * np.sqrt(2) / np.pi)
    assert np.linalg.norm(np.subtract(xy, target)) < 1.25
    assert abs(heading - 45) <= 1.5
    assert sampler.full <= 11 and sampler.narrow > 10
    sampler.held = set()
    count = sampler.narrow
    for i in range(61, 75):
        session.tick(12, i / 60, lambda: False)
    assert sampler.narrow == count


def test_poll_turn_with_shift_uses_new_gait_once_confirmed():
    from player_dead_reckoning import ReckoningConfig

    sampler = Sampler()
    sampler.sprint = False
    session = TrackingSession(PlayerContext("difficult", "map", "1", "res", 3), sampler,
                              ReckoningConfig(cell_px=60))
    session.anchor((200, 200), None, 0)
    session.tick(12, 0, lambda: False)
    sampler.held = {"D", "SHIFT"}
    session.tick(12, .08, lambda: False)
    sampler.sprint = True
    xy, _ = session.tick(12, .12, lambda: False)
    assert xy == pytest.approx((200 + 46*.04, 200 - 25*.08))
    sampler.held = set()
    session.tick(12, .18, lambda: False)
    sampler.focused = False
    assert session.tick(12, .2, lambda: False) is None
    sampler.focused = True
    assert session.tick(12, .4, lambda: False)[0] == pytest.approx((200 + 46*.1, 200 - 25*.08))


def test_space_native_poll_and_simultaneous_takeoff(monkeypatch):
    import ctypes
    native = SimpleNamespace(GetAsyncKeyState=lambda vk: 0x8000 if vk in (32,87) else 0)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=native), raising=False)
    keys = NativeSampler().keys()
    assert keys == {"W","SPACE"}
    sampler = Sampler()
    sampler.held, sampler.sprint = keys, True
    from player_dead_reckoning import ReckoningConfig
    session = TrackingSession(PlayerContext("difficult","map","1","res",3),sampler,
                              ReckoningConfig(25/.2730705767))
    session.anchor((50,50),reference(),0)
    session.tick(12,0,lambda:False)
    assert session.tick(12,.1,lambda:False)[0] == pytest.approx((50,43.9))
    sampler.focused = False
    session.tick(12,.2,lambda:False)
    assert not session.keys and session.engine.air_time is None
    sampler.focused = True
    session.tick(12,.3,lambda:False)
    assert session.engine.air_time is None
    sampler.held = {"W"}
    session.tick(12,.4,lambda:False)
    sampler.held = keys
    session.tick(12,.5,lambda:False)
    assert session.engine.vertical_speed == 75


def test_owner_reprojection_lifetime_and_qml_image_geometry(gui, tmp_path):
    tracker = PlayerLiveTracker(sampler=Sampler())
    tracker.sampler.held = set()
    data = sheet()
    source = ("frame", opening_source(30, 20, reference()))
    try:
        tracker.sync(data,12,False,source)
        wait(gui,lambda:tracker.ready)
        tracker.sync(data,12,True)
        wait(gui,lambda:tracker.marker.get("heading") == 0)
        owner = tracker.session
        assert tracker.marker["u"] == pytest.approx(.3)
        tracker.sync(dict(data,resourceIdentity="new author",
            playerDisplayBridge=[[1,0,10],[0,1,0],[0,0,1]]),12,True)
        assert tracker.session is owner and tracker.marker["u"] == pytest.approx(.2)

        path = tmp_path / "reference.png"
        pixels = QImage(100,60,QImage.Format_RGBA8888)
        pixels.fill(0xff776655)
        assert pixels.save(str(path))
        class Coordinator(QObject):
            playerTracker = Property(QObject,lambda s:tracker,constant=True)
            referenceData = Property("QVariantMap",lambda s:dict(imageUrl=QUrl.fromLocalFile(str(path)).toString()),constant=True)
            referenceEditing = Property(bool,lambda s:False,constant=True)
        class Settings(QObject):
            values = Property("QVariantMap",lambda s:dict(sheetScale=1,referenceOpacity=1),constant=True)
        engine, coord, settings = QQmlApplicationEngine(), Coordinator(), Settings()
        engine.rootContext().setContextProperty("clientCoordinator",coord)
        engine.rootContext().setContextProperty("settingsService",settings)
        engine.load(QUrl.fromLocalFile(str(QT_ROOT/"ClientReference.qml")))
        window, = engine.rootObjects()
        image = window.findChild(QObject,"clientReferenceImage")
        dot = window.findChild(QObject,"livePlayerMarker")
        window.show()
        for w,h,ox in [(200,200,10),(400,120,100)]:
            window.setProperty("restoredGeometry",dict(x=ox,y=20,width=w,height=h))
            wait(gui,lambda:dot.property("visible") and image.property("width")==w
                 and image.property("height")==h)
            gui.processEvents()
            pw,ph = image.property("paintedWidth"),image.property("paintedHeight")
            assert dot.property("x") == pytest.approx((w-pw)/2+.2*pw)
            assert dot.property("y") == pytest.approx((h-ph)/2+ph/3)
            def marker_painted():
                captured = window.grabWindow()
                if captured.isNull():
                    return False
                ratio = captured.devicePixelRatio()
                x, y = (round(dot.property(axis)*ratio) for axis in ("x", "y"))
                return (captured.pixelColor(x, y).name() == "#43f5ff" and
                        captured.pixelColor(x, y-round(13*ratio)).name() == "#ffda55")
            wait(gui, marker_painted)
        window.hide()
        for update in (dict(floor="2"),dict(mapId="next",durableMapId="next"),dict(engineIdentity=5)):
            old = tracker.cancel
            data.update(update)
            tracker.sync(data,12,True)
            tracker._receive(("tick",old,((25,30),0),"tracking"))
            assert not tracker.marker and tracker.session is not owner
        tracker.clear()
        tracker._receive(("anchor",tracker.anchor_cancel,((30,20),None),"anchored"))
        assert not tracker.ready and not tracker.marker
        engine.deleteLater()
        gui.processEvents()
    finally:
        tracker.shutdown()


def test_native_sampler_requests_four_context_bound_client_rectangles(monkeypatch):
    import client_region_capture as capture
    ctx = capture.ClientCaptureContext((2560,1417),(0,0,2560,1417),96)
    boxes = []
    def grab(hwnd, box, *, expected_context):
        assert hwnd == 41 and expected_context is ctx
        boxes.append(box)
        l,t,r,b = box
        return SimpleNamespace(frame_bgr=np.full((b-t,r-l,3),8,np.uint8))
    monkeypatch.setattr(capture,"client_capture_context",lambda hwnd:ctx)
    monkeypatch.setattr(capture,"capture_client_region",grab)
    monkeypatch.setattr(NativeSampler,"foreground",lambda self,hwnd: True)
    heading, aroma, _, flow, sprint = NativeSampler().capture(41)
    assert heading is None and aroma[0] is None and flow.shape == (221,230,3)
    assert sprint is None and len(boxes) == 4
    assert boxes[-1] == (157, 1289, 242, 1364)
    assert all((r-l)*(b-t)<60000 for l,t,r,b in boxes)


def test_black_client_falls_back_to_screen_then_bridges_short_hud_gap(monkeypatch):
    import cv2
    import client_region_capture as capture
    import player_hud_sensors as hud
    from player_motion_sensors import WallContactDetector
    ctx = capture.ClientCaptureContext((2560,1417),(-2800,40,-240,1457),144)
    client_calls, screen_calls = [], []
    dark = False
    def client(hwnd, rect, *, expected_context):
        assert expected_context == ctx
        client_calls.append(rect)
        l,t,r,b = rect
        return SimpleNamespace(frame_bgr=np.zeros((b-t,r-l,3), np.uint8))
    def desktop(dc, rectangles, *, cancelled):
        assert dc == 0
        assert not cancelled()
        screen_calls.append(rectangles)
        regions = [np.zeros((b-t,r-l,3), np.uint8) for l,t,r,b in rectangles]
        if not dark:
            l,t,r,b = (round(n*s) for n,s in zip(hud.HEADING_ROI, (2560,1417)*2))
            x, y = rectangles[0][:2]
            x -= ctx.client_screen_bounds[0]
            y -= ctx.client_screen_bounds[1]
            cone = regions[0][t-y:b-y, l-x:r-x]
            cv2.ellipse(cone, (70,69), (60,60), 0,236,304, (90,90,90), -1)
            cv2.circle(cone, (70,42), 4, (0,210,245), -1)
        return regions
    monkeypatch.setattr(capture, "client_capture_context", lambda hwnd:ctx)
    monkeypatch.setattr(capture, "capture_client_region", client)
    monkeypatch.setattr(capture, "_NATIVE", SimpleNamespace(capture_regions=desktop))
    sampler = NativeSampler()
    monkeypatch.setattr(sampler, "foreground", lambda hwnd:True)
    monkeypatch.setattr(sampler, "keys", lambda:{"W"})
    session = TrackingSession(PlayerContext("difficult","map","1","res",3), sampler)
    session.anchor((300,300), None, 0)
    xy, angle = session.tick(12,0,lambda:False)
    assert xy == (300,300) and abs((angle+180)%360-180) <= 3
    assert screen_calls[0][0] == (-2745,155,-2515,376)
    assert len(screen_calls[0]) == 4 and sampler.prefer_screen_dc
    dark = True
    monkeypatch.setattr(WallContactDetector, "update", lambda *a,**k:pytest.fail("black frame passed to flow"))
    _, held_angle = session.tick(12, .11, lambda:False)
    assert held_angle == angle and session.previous is None
    xy, expired = session.tick(12, .22, lambda:False)
    assert expired is None and xy[1] < 300
    for i in range(3,14):
        assert session.tick(12, i*.11, lambda:False) == (xy, None)
        assert session.previous is None
    assert len(client_calls) == 1
    dark = False
    session.tick(12,2,lambda:False)
    assert session.tick(12,2.05,lambda:False)[0][1] < xy[1]


@pytest.mark.parametrize("change", ["focus","geometry"])
def test_discard_desktop_capture_on_context_change(monkeypatch, change):
    import client_region_capture as capture
    ctx = capture.ClientCaptureContext((1000,600),(10,20,1010,620),96)
    sampled = []
    def screen(*args, **kwargs):
        sampled.append(True)
        return []
    sampler = NativeSampler()
    monkeypatch.setattr(sampler, "foreground", lambda hwnd:not (sampled and change == "focus"))
    monkeypatch.setattr(capture, "client_capture_context", lambda hwnd:
        capture.ClientCaptureContext((1000,600),(20,20,1020,620),96) if sampled and change == "geometry" else ctx)
    monkeypatch.setattr(capture, "capture_client_region", lambda *a, **k:
        SimpleNamespace(frame_bgr=np.zeros((20,20,3),np.uint8)))
    monkeypatch.setattr(capture, "capture_screen_regions", screen)
    with pytest.raises(capture.CaptureContextChanged):
        sampler.capture(12)
