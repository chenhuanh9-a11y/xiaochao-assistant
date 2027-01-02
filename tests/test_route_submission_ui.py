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
        choices = [dict(id="one", name="A", generation=8), dict(id="two", name="B", generation=8, sharingNote="B4 分享提示")]
        service.state.update(editorOpen=True, submissionChoices=choices)
        service.changed.emit()
        app.processEvents()
        assert window.findChild(QObject, "submissionIncludeFourth") is None
        gallery = window.findChild(QQuickItem, "submissionGallery")
        submit = window.findChild(QQuickItem, "submissionSubmit")
        note = window.findChild(QQuickItem, "submissionSharingNote")
        assert note.property("text") == ""
        gallery.setProperty("currentIndex", 1)
        assert note.property("text") == "B4 分享提示"
        updated = [dict(choices[1], generation=9), dict(choices[0], generation=9)]
        service.state.update(submissionChoices=updated)
        service.changed.emit()
        app.processEvents()
        assert gallery.property("currentValue") == "two" and not service.actions
        assert note.property("text") == "B4 分享提示"
        assert QMetaObject.invokeMethod(submit, "click")
        assert service.actions == [("two", "本机路线", 9)]
        service.state.update(submissionChoices=updated[1:])
        service.changed.emit()
        app.processEvents()
        assert not submit.isEnabled() and len(service.actions) == 1
        assert note.property("text") == ""
        service.state.update(submissionChoices=[])
        service.changed.emit()
        app.processEvents()
        assert not submit.isEnabled() and gallery.property("count") == 0
        hint = window.findChild(QQuickItem, "submissionEmptyHint").property("text")
        assert "自绘路线" in hint and "下载作品及其副本" in hint and "不能投稿" in hint
        assert "复制或新建" not in hint and len(service.actions) == 1
    finally:
        window.close()
        engine.deleteLater()
        app.processEvents()


def test_share_note_only_mentions_features_in_current_gallery():
    from copy import deepcopy
    from client_custom_gallery import _sharing_note
    standard = {"first": {"points": [dict(floor="-1", color="#FF4D4F", start=True)]}}
    assert _sharing_note(standard) == _sharing_note({}) == ""
    style = {"second": {"points": [dict(floor="-2", width="thin")]}}
    assert "线宽" in _sharing_note(style) and "B4" not in _sharing_note(style)
    assert "高亮" in _sharing_note({"id": {"points": [dict(highlight="#FFD54F")]}})
    assert "B4" in _sharing_note({"id": {"b4Drawing": {"strokes": [[[1, 1], [2, 2]]]}}})
    mixed = {**standard, **style, "third": {"points": [dict(floor="-4")]}}
    original = deepcopy(mixed)
    note = _sharing_note(mixed)
    assert "矿车" in note and "跨层" in note and "线宽" in note
    assert mixed == original
