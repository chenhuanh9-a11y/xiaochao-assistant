"""Focused UX tests for chest auto-tap game-restart auto-resume and direct key capture."""
from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QObject, QUrl, Qt, Signal
from PySide6.QtQml import QQmlComponent, QQmlEngine

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "app", ROOT / "experiments" / "qt_quick"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from client_chest_auto_tap import ChestAutoTapService


class _FakeCoordinator(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.closing = False
        self.textEntryActive = False
        self.boundWindow = ""
        self.gameWindows = []
        self.session = None


class _FakeNativeInput(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.snapshot = {"enabled": True, "closed": False, "hwnd": "", "bindings": {"toggle": "G"}}


class _FakeSettings(QObject):
    saved = Signal()


class _FakeUser32:
    def __init__(self):
        self.valid_hwnds: set[int] = set()
        self.foreground: int = 0

    def IsWindow(self, handle: int) -> bool:
        return int(handle) in self.valid_hwnds

    def GetForegroundWindow(self) -> int:
        return int(self.foreground)


class _FakeNativeFocus:
    def __init__(self):
        self.user32 = _FakeUser32()
        self.pids: dict[int, int] = {}

    def get_user32(self):
        return self.user32

    def window_process_id(self, handle: int) -> int:
        return self.pids.get(int(handle), 0)

    def window_text(self, handle: int) -> str:
        return "IdentityV"

    def process_image_path(self, pid: int) -> str:
        return r"E:\game\dwrg\dwrg.exe"

    def identity_is_allowed(self, title: str, exe: str) -> bool:
        return True


class _FakeBackend:
    def __init__(self, path, *, target_window, reserved):
        self.path = path
        self._target_window = target_window
        self._reserved = reserved
        self.settings = {"enabled": False, "holdKey": "F8", "tapKey": "F", "intervalMs": 90}
        self._thread = None

    def snapshot(self):
        return {
            **self.settings,
            "status": "连点运行中" if self.settings["enabled"] else "未开启",
            "error": "",
            "runtimeError": "",
            "pendingReleaseVks": [],
        }

    def stop(self):
        self.settings["enabled"] = False

    def resume(self):
        self.settings["enabled"] = True
        return {"success": True, "message": "连点已恢复"}

    def update(self, patch):
        from chest_auto_tap import validate
        merged = {**self.settings, **patch}
        try:
            validated = validate(merged, self._reserved())
        except ValueError as err:
            return {"success": False, "message": str(err)}
        self.settings = validated
        return {"success": True, "message": "已保存"}

    def reconcile_reserved(self):
        return {"success": True, "message": ""}


@pytest.fixture(scope="module")
def qt_app():
    app = QCoreApplication.instance()
    if app is None:
        app = QCoreApplication([])
    return app


def _make_service(tmp_path: Path):
    paths = SimpleNamespace(settings_path=tmp_path / "settings.json")
    coord = _FakeCoordinator()
    inp = _FakeNativeInput()
    settings = _FakeSettings()
    native = _FakeNativeFocus()
    svc = ChestAutoTapService(
        paths, coord, inp, settings,
        service_factory=_FakeBackend, native=native, key_is_down=lambda vk: False,
    )
    return svc, coord, inp, native


def test_auto_resumes_after_game_close_and_reopen(qt_app, tmp_path):
    svc, coord, inp, native = _make_service(tmp_path)
    try:
        # 1. Connect game window #1 (hwnd=1001, pid=5001) and enable chest auto-tap.
        coord.boundWindow = "1001"
        coord.gameWindows = [{"hwnd": "1001", "pid": 5001, "processCreateTime": 100, "executable": "dwrg.exe"}]
        inp.snapshot["hwnd"] = "1001"
        native.user32.valid_hwnds = {1001}
        native.user32.foreground = 1001
        native.pids = {1001: 5001}

        res = svc.update(True, "F8", "F", "90")
        assert res["success"] is True
        snap = svc.snapshot
        assert snap["savedEnabled"] is True
        assert snap["enabled"] is True
        assert snap["running"] is True
        assert snap["needsManualResume"] is False

        # 2. Game closes: boundWindow cleared, old hwnd invalid.
        coord.boundWindow = ""
        coord.gameWindows = []
        inp.snapshot["hwnd"] = ""
        native.user32.valid_hwnds = set()
        native.user32.foreground = 0
        svc.pollOnce()

        snap = svc.snapshot
        assert snap["running"] is False
        assert snap["savedEnabled"] is True
        assert snap["enabled"] is True
        assert snap["needsManualResume"] is False

        # 3. Game reopens with brand-new HWND=2002, PID=6002.
        coord.boundWindow = "2002"
        coord.gameWindows = [{"hwnd": "2002", "pid": 6002, "processCreateTime": 200, "executable": "dwrg.exe"}]
        inp.snapshot["hwnd"] = "2002"
        native.user32.valid_hwnds = {2002}
        native.user32.foreground = 2002
        native.pids = {2002: 6002}
        svc.pollOnce()

        snap = svc.snapshot
        assert snap["running"] is True
        assert snap["enabled"] is True
        assert snap["needsManualResume"] is False
    finally:
        svc.shutdown()


def test_enable_before_game_launch_arms_and_auto_starts(qt_app, tmp_path):
    svc, coord, inp, native = _make_service(tmp_path)
    try:
        res = svc.update(True, "F8", "F", "90")
        assert res["success"] is True
        snap = svc.snapshot
        assert snap["savedEnabled"] is True
        assert snap["enabled"] is True
        assert snap["running"] is False
        assert snap["needsManualResume"] is False

        coord.boundWindow = "3003"
        coord.gameWindows = [{"hwnd": "3003", "pid": 7003, "processCreateTime": 300, "executable": "dwrg.exe"}]
        inp.snapshot["hwnd"] = "3003"
        native.user32.valid_hwnds = {3003}
        native.user32.foreground = 3003
        native.pids = {3003: 7003}
        svc.pollOnce()
        assert svc.snapshot["running"] is True
    finally:
        svc.shutdown()


def test_direct_key_and_mouse_capture_and_pause_guard(qt_app, tmp_path):
    svc, coord, inp, native = _make_service(tmp_path)
    try:
        coord.boundWindow = "1001"
        coord.gameWindows = [{"hwnd": "1001", "pid": 5001, "processCreateTime": 100, "executable": "dwrg.exe"}]
        inp.snapshot["hwnd"] = "1001"
        native.user32.valid_hwnds = {1001}
        native.user32.foreground = 1001
        native.pids = {1001: 5001}
        svc.update(True, "F8", "F", "90")
        assert svc.snapshot["running"] is True

        # Entering key capture pauses running output safely.
        svc.setCapturing(True)
        assert svc.snapshot["running"] is False

        # Capture hold key via keyboard F7.
        r1 = svc.captureKey("hold", int(Qt.Key_F7), "")
        assert r1["success"] is True
        assert svc.snapshot["holdKey"] == "F7"

        # Capture hold key via mouse side button 1.
        r2 = svc.captureMouse("hold", Qt.BackButton.value)
        assert r2["success"] is True
        assert svc.snapshot["holdKey"] == "鼠标侧键 1"

        # Capture tap key via keyboard E.
        r3 = svc.captureKey("tap", int(Qt.Key_E), "e")
        assert r3["success"] is True
        assert svc.snapshot["tapKey"] == "E"

        # Reject F-key for tap key, preserving E.
        r4 = svc.captureKey("tap", int(Qt.Key_F7), "")
        assert r4["success"] is False
        assert svc.snapshot["tapKey"] == "E"

        # Reject duplicate hold == tap (E), preserving 鼠标侧键 1.
        r5 = svc.captureKey("hold", int(Qt.Key_E), "e")
        assert r5["success"] is False
        assert svc.snapshot["holdKey"] == "鼠标侧键 1"

        # Reject reserved shortcut key G.
        r6 = svc.captureKey("tap", int(Qt.Key_G), "g")
        assert r6["success"] is False
        assert svc.snapshot["tapKey"] == "E"

        # Exiting capture resumes automatically.
        svc.setCapturing(False)
        assert svc.snapshot["running"] is True
    finally:
        svc.shutdown()


def test_chest_qml_loads_without_errors(qt_app):
    engine = QQmlEngine()
    qml_path = ROOT / "experiments" / "qt_quick" / "ClientChestAutoTap.qml"
    comp = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_path)))
    assert comp.isReady(), f"QML errors: {[e.toString() for e in comp.errors()]}"
