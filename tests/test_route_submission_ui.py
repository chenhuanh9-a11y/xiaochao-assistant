"""Exercise the actual Qt submission dialog without credentials or transport."""
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, QMetaObject, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickItem


class Plaza(QObject):
    changed = Signal()
    snapshot = Property("QVariantMap", lambda self: self.state, notify=changed)

    def __init__(self):
        super().__init__()
        self.actions = []
        self.state = dict(editorOpen=False, editorGeneration=2, editorTitle="本机路线",
                          editorDescription="", editorVersion="", scopeOptions=[], busy=False,
                          submissionLocked=False, operation="", message="", error=False, progress={})

    @Slot(str, str, str, int)
    def submitGallery(self, gid, title, description, version):
        self.actions.append((gid, title, version))

    @Slot()
    def closeSubmission(self):
        self.state["editorOpen"] = False


def test_only_explicit_submission_uses_the_selected_gallery_and_its_version():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])
    service = Plaza()
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("routePlazaService", service)
    path = Path(__file__).resolve().parents[1] / "experiments/qt_quick/ProbeSubmission.qml"
    engine.loadData(b"""import QtQuick
import QtQuick.Controls.Basic
ApplicationWindow { width: 720; height: 700; visible: false; ClientRouteSubmission {} }
""", QUrl.fromLocalFile(str(path)))
    window, = engine.rootObjects()
    try:
        choices = [dict(id="one", name="A", generation=8), dict(id="two", name="B", generation=8)]
        service.state.update(editorOpen=True, submissionChoices=choices)
        service.changed.emit()
        app.processEvents()
        assert window.findChild(QObject, "submissionIncludeFourth") is None
        gallery = window.findChild(QQuickItem, "submissionGallery")
        submit = window.findChild(QQuickItem, "submissionSubmit")
        gallery.setProperty("currentIndex", 1)
        updated = [dict(choices[1], generation=9), dict(choices[0], generation=9)]
        service.state.update(submissionChoices=updated)
        service.changed.emit()
        app.processEvents()
        assert gallery.property("currentValue") == "two" and not service.actions
        assert QMetaObject.invokeMethod(submit, "click")
        assert service.actions == [("two", "本机路线", 9)]
        service.state.update(submissionChoices=updated[1:])
        service.changed.emit()
        app.processEvents()
        assert not submit.isEnabled() and len(service.actions) == 1
    finally:
        window.close()
        engine.deleteLater()
        app.processEvents()
