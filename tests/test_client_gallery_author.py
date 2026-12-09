import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject
from PySide6.QtGui import QGuiApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "experiments/qt_quick"), str(ROOT / "app")]
import client_paths
from client_coordinator import ClientCoordinator
from client_live_runtime import LiveRuntime
from client_settings import SettingsService


@pytest.mark.parametrize("season", ["s1", "s0"])
def test_save_browsed_author_preserves_live_home(tmp_path, monkeypatch, season):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])
    monkeypatch.setattr(client_paths, "WORK_ROOT", tmp_path.parent)
    (tmp_path / ".qt-lab-owner").write_text("qt-quick-isolated-v1")
    settings = SettingsService(tmp_path)
    runtime = LiveRuntime(engine_factories={}, evidence_kind="synthetic")
    # Omit the windows and capture devices. Use the actual gallery slot, settings
    # writer, saved-signal consumer and live request generation.
    owner = ClientCoordinator.__new__(ClientCoordinator)
    QObject.__init__(owner)
    owner.settings, owner.runtime = settings, runtime
    owner.resources = SimpleNamespace(busy=False)
    values = settings.persistedValues
    owner._applied_context = owner._settings_context(values)
    mode, profile, home_season = owner._applied_context
    owner.session = SimpleNamespace(currentSeason=home_season, currentMode=mode, currentProfile=profile, busy=True)
    row = dict(id="gallery-id", runtimeProfileId="author-example", available=1, runtimeSelectable=False)
    owner.backend = SimpleNamespace(mode="difficult", season=season, profileId=row["id"], profiles=[row], busy=False)
    owner._closing = owner._closed = owner._pending_display_refresh = owner._saving_position = False
    owner._binding_signature = values["hotkey"], tuple(values["actionHotkeys"])
    owner._map_landmarks = owner._landmark_signature(values)
    owner._route_point_numbers = values["routePointNumbers"]
    owner._pending_context = None
    runtime.configure_settings(values)
    runtime._active = runtime._map_open = True
    runtime._round = 8
    ticket = runtime._epoch, runtime._request_lifetime_generation, runtime._settings_generation
    settings.saved.connect(owner._settings_saved)
    try:
        settings.setValue("contextRouteProfiles", {**values["contextRouteProfiles"], "s0:nightmare": "author-draft"})
        owner.useGalleryAuthor(season, "difficult", row["id"])
        assert not settings.busy
        row.update(runtimeSelectable=True, available=0)
        owner.useGalleryAuthor(season, "difficult", row["id"])
        assert not settings.busy
        row.update(available=1)
        owner.useGalleryAuthor(season, "nightmare", row["id"])
        assert not settings.busy
        owner.useGalleryAuthor(season, "difficult", row["id"])
        deadline = time.monotonic() + 5
        while settings.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.002)
        saved = settings.persistedValues
        assert settings.values["contextRouteProfiles"]["s0:nightmare"] == "author-draft"
        assert owner._settings_context(saved) == owner._applied_context
        assert saved["contextRouteProfiles"][season + ":difficult"] == "author-example"
        if season == "s0":
            assert saved["modeRouteProfiles"]["difficult"] == "author-example"
        assert saved["routeProfileId"] == values["routeProfileId"]
        assert (saved["gameSeason"], saved["gameMode"]) == ("s0", "nightmare")
        assert owner._pending_context is None
        assert runtime._settings["contextRouteProfiles"] == saved["contextRouteProfiles"]
        assert (runtime._epoch, runtime._request_lifetime_generation, runtime._settings_generation) == ticket
        assert runtime._active and runtime._map_open and runtime._round == 8
    finally:
        settings.shutdown()
        runtime.shutdown()
