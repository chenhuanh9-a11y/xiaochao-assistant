"""The package-season manual session must be reachable from the home page."""
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, QMetaObject, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtQuick import QQuickItem


class Controls(QObject):
    changed = Signal()
    busy = Property(bool, lambda self: False, constant=True)
    snapshot = Property("QVariantMap", lambda self: self.state, notify=changed)

    def __init__(self):
        super().__init__()
        self.actions = []
        self.state = dict(season="s1", commands={"prepare_manual_alignment": dict(available=True)})

    @Slot(str)
    def dispatch(self, action):
        self.actions.append(action)

    @Slot()
    def requestManualMapSelection(self):
        self.actions.append("picker")


def test_prepare_and_select_use_one_button_and_preserve_automatic_sessions():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])
    engine = QQmlEngine()
    controls = Controls()
    engine.rootContext().setContextProperty("session", controls)
    engine.rootContext().setContextProperty("clientCoordinator", controls)
    path = Path(__file__).resolve().parents[1] / "experiments/qt_quick/HomeMapActions.qml"
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(path)))
    assert component.isReady(), component.errorString()
    actions = component.create()
    button = actions.findChild(QQuickItem, "homeSelectMap")

    def update(**values):
        controls.state.update(values)
        controls.changed.emit()
        app.processEvents()
        assert actions.findChild(QQuickItem, "homeSelectMap") is button

    assert button.isVisible() and button.isEnabled()
    update(resourceLocked=True)
    assert not button.isEnabled()
    update(resourceLocked=False, contextPending=True)
    assert not button.isEnabled()
    update(contextPending=False)
    assert QMetaObject.invokeMethod(button, "click")
    assert controls.actions == ["prepare_manual_alignment"]
    update(manualAlignmentSession=True, commands={"reselect_map": dict(available=True)})
    assert button.isVisible() and button.isEnabled()
    assert QMetaObject.invokeMethod(button, "click")
    assert controls.actions == ["prepare_manual_alignment", "picker"]
    update(manualAlignmentSession=False, roundActive=True)
    assert not button.isVisible()
    update(season="s0", usesCandidatePoolLock=False)
    assert button.isVisible() and button.isEnabled()
    actions.deleteLater()
