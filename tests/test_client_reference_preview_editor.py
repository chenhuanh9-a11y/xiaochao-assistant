import os
from pathlib import Path
import sys
import time

import pytest
from PySide6.QtCore import QObject, QPointF, QRectF, QMetaObject, Qt, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest

ROOT = Path(__file__).resolve().parents[1]
QML = ROOT / "experiments/qt_quick"
sys.path[:0] = [str(QML), str(ROOT / "app")]
import client_paths
from client_settings import SettingsService


@pytest.mark.parametrize("width,height,left,dpr", [(1920, 1080, 0, 1), (2560, 1440, -2560, 1),
                                                    (2048, 1152, 0, 1.25)])
def test_settings_preview_drag_and_sliders(tmp_path, monkeypatch, width, height, left, dpr):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])
    monkeypatch.setattr(client_paths, "WORK_ROOT", tmp_path.parent)
    (tmp_path / ".qt-lab-owner").write_text("qt-quick-isolated-v1")
    settings = SettingsService(tmp_path)
    view = QQuickView()
    view.rootContext().setContextProperty("settingsService", settings)
    view.setResizeMode(QQuickView.SizeRootObjectToView)
    view.resize(1240, 2300)
    view.setSource(QUrl.fromLocalFile(str(QML / "ClientSettings.qml")))
    try:
        page = view.rootObject()
        assert page, [e.toString() for e in view.errors()]
        editor = page.findChild(QObject, "referencePreviewEditor")
        tile = editor.findChild(QObject, "referencePreviewMap")
        desktop = editor.findChild(QObject, "referencePreviewDesktop")
        editor.setProperty("desktop", QRectF(left, 0, width, height))
        editor.setProperty("workArea", QRectF(left, 0, width, height-40))
        editor.setProperty("pixelRatio", dpr)
        editor.setProperty("heightToWidth", .75)
        assert editor.findChild(QObject, "referenceScreenResolution").property("text") == (
            f"{round(width*dpr)} × {round(height*dpr)}")
        view.show()
        QTest.qWait(40)
        for key, value in (("sheetScale", 125), ("referenceOpacity", 38)):
            slider = page.findChild(QObject, "setting_" + key)
            slider.setProperty("value", value)
            assert QMetaObject.invokeMethod(slider, "moved")
        settings.setValue("sheetPosition", [left+250, 160])
        factor = desktop.width()/width
        assert factor > 0
        assert (tile.x(), tile.y()) == pytest.approx((250*factor, 160*factor))
        assert (tile.width(), tile.height()) == pytest.approx((650*factor, 488*factor))
        assert tile.findChild(QObject, "referencePreviewArtwork").opacity() == pytest.approx(.38)
        def drag(destination):
            start = tile.mapToScene(QPointF(tile.width()/2, tile.height()/2)).toPoint()
            QTest.mousePress(view, Qt.LeftButton, Qt.NoModifier, start)
            assert editor.findChild(QObject, "referencePreviewDragArea").property("pressed"), (start, view.size())
            QTest.mouseMove(view, desktop.mapToScene(destination).toPoint(), 10)
            QTest.qWait(20)
            QTest.mouseRelease(view, Qt.LeftButton, Qt.NoModifier, desktop.mapToScene(destination).toPoint())
        drag(QPointF(desktop.width()+20, desktop.height()+20))
        assert settings.values["sheetPosition"] == [left+width-650-5, height-40-488-5], settings.message
        drag(QPointF(-10, -10))
        assert settings.values["sheetPosition"] == [left+5, 5]
        center = editor.findChild(QObject, "centerReferencePreview")
        assert QMetaObject.invokeMethod(center, "clicked")
        assert settings.values["sheetPosition"] == [left+(width-650)//2, 5]
        assert settings.values["sheetPositionSpace"] == "qt-logical-v1"
        settings.save()
        deadline = time.monotonic()+3
        while settings.busy and time.monotonic() < deadline:
            app.processEvents()
        assert settings.persistedValues["sheetPosition"] == settings.values["sheetPosition"]
    finally:
        view.close()
        settings.shutdown()


def test_reference_settings_labels():
    labels = (QML / "ClientSettings.qml").read_text(encoding="utf8")
    assert all(label in labels for label in ("定点地图大小", "定点地图透明度", "定点地图位置"))
    assert "小抄大小" not in labels


def test_tracking_controls_save_independently_and_restore(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])
    monkeypatch.setattr(client_paths, "WORK_ROOT", tmp_path.parent)
    (tmp_path / ".qt-lab-owner").write_text("qt-quick-isolated-v1")
    settings = SettingsService(tmp_path)
    view = QQuickView()
    view.rootContext().setContextProperty("settingsService", settings)
    view.setResizeMode(QQuickView.SizeRootObjectToView)
    view.resize(1000, 1700)
    view.setSource(QUrl.fromLocalFile(str(QML / "ClientSettings.qml")))

    def press(control, key):
        control.forceActiveFocus()
        QTest.keyClick(view, key)
        deadline = time.monotonic() + 3
        while settings.busy and time.monotonic() < deadline:
            app.processEvents()
        assert not settings.busy

    try:
        page = view.rootObject()
        assert page, [error.toString() for error in view.errors()]
        toggle = page.findChild(QObject, "setting_playerTrackingEnabled")
        faction = page.findChild(QObject, "setting_playerTrackingFaction")
        view.show()
        QTest.qWait(40)
        assert toggle.property("checked") and faction.property("currentIndex") == 0
        assert settings.setValue("referenceOpacity", .4)
        press(faction, Qt.Key_Down)
        assert settings.persistedValues["playerTrackingFaction"] == "hunter"
        press(toggle, Qt.Key_Space)
        assert settings.persistedValues["playerTrackingEnabled"] is False
        assert not toggle.property("checked") and not faction.property("enabled")
        assert settings.dirty and settings.persistedValues["referenceOpacity"] == .55
        reopened = SettingsService(tmp_path)
        try:
            assert reopened.persistedValues["playerTrackingFaction"] == "hunter"
            assert reopened.persistedValues["playerTrackingEnabled"] is False
        finally:
            reopened.shutdown()
        press(toggle, Qt.Key_Space)
        assert toggle.property("checked") and faction.property("currentIndex") == 1
    finally:
        view.close()
        settings.shutdown()
