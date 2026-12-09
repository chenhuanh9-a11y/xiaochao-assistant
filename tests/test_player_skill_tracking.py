"""Real tracker ticks with local HUD tiles and timestamped, read-only input samples."""
import os
from pathlib import Path
import sys
import time

import numpy as np
import pytest
from PySide6.QtGui import QGuiApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/"experiments/qt_quick"), str(ROOT/"app")]
import client_paths
import player_hud_sensors as hud
from client_settings import SettingsService
from player_dead_reckoning import PlayerContext, ReckoningConfig
from player_live_tracker import NativeSampler, PlayerLiveTracker, TrackingSession
from player_motion_sensors import StaminaObservation, StaminaState
from player_skill_inputs import TrackingOptions


class Inputs:
    def __init__(self):
        self.held = set()
        self.active = False
        self.icon = np.full((32,32,3), 90, np.uint8)
        self.icon[8:24,8:24] = (30,150,225)
        self.icon[14:18,8:24] = (0,40,50)
        self.edge = np.full((12,12,3), 60, np.uint8)

    def foreground(self, hwnd):
        return True

    def keys(self):
        return self.held.copy()

    def capture(self, hwnd, cancelled, *, extra_rois=()):
        result = (0., (self.active,0,1), (StaminaObservation(StaminaState.NORMAL), None), None, False)
        if extra_rois == (hud.SKILL_ICON_ROI,):
            return (*result, [self.icon])
        if extra_rois == hud.DAMAGE_EDGE_ROIS:
            return (*result, [self.edge, self.edge])
        assert not extra_rois
        return result


def track(options):
    inputs = Inputs()
    session = TrackingSession(PlayerContext("difficult","map","1","res",1), inputs,
                              ReckoningConfig(cell_px=60), options)
    session.anchor((200,200),None,0)
    def tick(t):
        return session.tick(1,t,lambda:False)[0]
    tick(0)
    return inputs, session, tick


@pytest.mark.parametrize("role,cast", [("hero",True),("hero",False),("protagonist",True)])
def test_e_requires_local_cooldown_change(role,cast):
    inputs,s,tick = track(TrackingOptions(role=role,dash_seconds=1))
    inputs.held = {"E","F"}
    tick(.02)
    if cast:
        inputs.icon[6:26,6:26] = 15
    tick(.10)
    assert tick(.145) == (200,200)
    if role == "hero":
        assert tick(.55)[1] == pytest.approx(128 if cast else 200)
    else:
        assert s.engine.ground_speed() == 88
        assert s.engine._pickup_until == pytest.approx(8.02)


def test_hero_multi_charge_counter_change_triggers_without_full_grey():
    inputs, _, tick = track(TrackingOptions(role="hero"))
    # Simulate a multi-charge badge (e.g. 2/3 -> 1/3) in the lower-right of the disc
    # while the main icon stays bright and the surround stays stable.
    inputs.icon[19:26, 17:25] = (240, 240, 240)
    tick(.02)
    inputs.held = {"E"}
    tick(.04)
    inputs.icon[19:26, 17:25] = (30, 150, 225)
    inputs.icon[20:25, 20:22] = (240, 240, 240)
    tick(.12)
    assert tick(.165) == (200, 200)
    assert tick(.57)[1] == pytest.approx(128)


@pytest.mark.parametrize("button,seconds,toggle,expected", [
    ("LMB",.50,False,41.25), ("RMB",1.,False,70.5), ("LMB",.1,False,0),
    ("RMB",.1,False,0), ("LMB",.5,True,0),
])
def test_release_clock_and_aroma_guard(button,seconds,toggle,expected):
    inputs,_,tick = track(TrackingOptions(weapon_enabled=True,charge_button=button))
    inputs.held = {button}
    start = .2
    tick(start)
    release = start+seconds
    for t in np.arange(start+.05, release, .05):
        tick(t)
    inputs.held = set()
    tick(release)
    inputs.active = toggle
    assert tick(release+.105) == (200,200)
    assert tick(release+.13) == (200,200)
    assert tick(release+.43)[1] == pytest.approx(200-expected)


def test_sage_requires_red_onset_and_respects_cooldown():
    inputs,s,tick = track(TrackingOptions(role="sage",treasure_route=True))
    inputs.edge[:,:,2] = 220
    tick(.101)
    assert s.engine.ground_speed() == pytest.approx(25*1.1*1.15)
    tick(4.2)
    assert s.engine.ground_speed() == pytest.approx(25*1.1)
    inputs.edge[:,:,2] = 60
    tick(4.4)
    inputs.edge[:,:,2] = 220
    tick(4.51)
    assert s.engine.ground_speed() == pytest.approx(25*1.1)


def test_real_e_icon_idle_and_global_fade_rejected():
    import cv2
    path = ROOT/"experiments/dead_reckoning_calibration/base_0.jpg"
    if not path.is_file():
        pytest.skip("optional HUD capture unavailable")
    patch = hud.crop_roi(cv2.imread(str(path)),hud.SKILL_ICON_ROI)
    before = hud.skill_icon_sample(patch)
    assert before is not None and not hud.skill_entered_cooldown(before,before)
    assert not hud.skill_entered_cooldown(before,hud.skill_icon_sample(patch//2))


def test_saved_settings_reconfigure_worker_and_survive_restart(tmp_path,monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])
    monkeypatch.setattr(client_paths,"WORK_ROOT",tmp_path.parent)
    (tmp_path/".qt-lab-owner").write_text("qt-quick-isolated-v1")
    settings = SettingsService(tmp_path)
    tracker = PlayerLiveTracker(sampler=Inputs())
    tracker.session = track(TrackingOptions())[1]
    settings.saved.connect(lambda: tracker.configure(settings.persistedValues))
    try:
        assert settings.values["playerLoadLevel"] == 3
        for k,v in dict(playerRole="sage",playerWeaponEnabled=True,playerChargeButton="LMB",
                        playerLoadLevel=2,playerTreasureRoute=True).items():
            assert settings.setValue(k,v)
        assert settings.save()
        deadline = time.monotonic()+3
        while settings.busy and time.monotonic() < deadline:
            app.processEvents()
        options = tracker.pool.submit(lambda: tracker.session.options).result()
        assert options == TrackingOptions("sage",True,"LMB",2,treasure_route=True)
        reopened = SettingsService(tmp_path)
        assert TrackingOptions.from_settings(reopened.persistedValues) == options
        reopened.shutdown()
    finally:
        tracker.shutdown()
        settings.shutdown()


def test_native_skill_keys(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    api = SimpleNamespace(GetAsyncKeyState=lambda vk: 0x8000 if vk in (1,2,69,70) else 0)
    monkeypatch.setattr(ctypes,"windll",SimpleNamespace(user32=api),raising=False)
    assert NativeSampler().keys() == {"E","F","LMB","RMB"}
