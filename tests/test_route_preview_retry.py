"""Exercise the shipping gallery QML with a stalled thumbnail and two local preview files."""
from pathlib import Path
import threading
import time

from PySide6.QtCore import QObject, Property, QUrl, Signal, Qt
from PySide6.QtGui import QGuiApplication, QImage
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickImageProvider, QQuickItem
from PySide6.QtTest import QTest


class _Provider(QQuickImageProvider):
    def __init__(self):
        super().__init__(self.ImageType.Image, self.Flag.ForceAsynchronousImageLoading)
        self.started = threading.Event()
        self.release = threading.Event()
        self.done = threading.Event()

    def requestImage(self, name, size, requested):
        self.started.set()
        self.release.wait(timeout=18)
        image = QImage(32, 32, QImage.Format.Format_ARGB32)
        image.fill(Qt.blue)
        size.setWidth(32)
        size.setHeight(32)
        self.done.set()
        return image


class _Host(QObject):
    changed = Signal()
    snapshot = Property("QVariantMap", lambda self: self.state, notify=changed)
    persistedValues = Property("QVariantMap", lambda self: {}, constant=True)
    message = Property(str, lambda self: "", constant=True)
    exportDirectoryUrl = Property(QUrl, lambda self: QUrl(), constant=True)
    loadFailed = Property(bool, lambda self: False, constant=True)
    busy = Property(bool, lambda self: False, constant=True)

    def __init__(self):
        super().__init__()
        self.state = dict(editing=True, maps=[], galleries=[], colors=[], lineWidths=[], themes=[],
            markers=[], highlights=[], landmarks=[], points=[], lines=[], floors=[], scopeOptions=[],
            routeLength={}, mapComparisons=[], selectedMap="sample", selectedFloor="1",
            scopeId="legacy-nightmare", selectedGallery="test", imageUrl="", style={}, available=True,
            busy=False, readonly=False, canUndo=False, canRedo=False, canUse=False,
            mapName="测试图", galleryName="草稿", message="", pendingKind="", planError="",
            imageWidth=72, imageHeight=54)

    def preview(self, path):
        self.state["imageUrl"] = QUrl.fromLocalFile(str(path)).toString()
        self.changed.emit()


def _wait(check, timeout=6):
    end = time.monotonic() + timeout
    while not check() and time.monotonic() < end:
        # Give Python image-provider callbacks a timeslice even on a busy Qt loop.
        QGuiApplication.processEvents()
        time.sleep(0.01)
    assert check()


def test_blocked_thumbnail_does_not_leave_the_latest_local_map_blank(tmp_path):
    app = QGuiApplication.instance() or QGuiApplication([])
    first, last = tmp_path / "first.png", tmp_path / "last.png"
    for color, path in ((Qt.red, first), (Qt.green, last)):
        image = QImage(72, 54, QImage.Format.Format_ARGB32)
        image.fill(color)
        assert image.save(str(path))
    host = _Host()
    slow = _Provider()
    engine = QQmlApplicationEngine()
    engine.addImageProvider("held", slow)
    for name in ("settingsService", "customGalleryService", "clientCoordinator"):
        engine.rootContext().setContextProperty(name, host)
    base = Path(__file__).resolve().parents[1] / "experiments/qt_quick/PreviewTest.qml"
    engine.loadData(b"""import QtQuick
import QtQuick.Controls.Basic
ApplicationWindow {
    visible: false; width: 1200; height: 800
    ClientCustomGallery { anchors.fill: parent }
    Image { source: "image://held/thumbnail"; asynchronous: true; cache: false }
}""", QUrl.fromLocalFile(str(base)))
    window, = engine.rootObjects()
    try:
        art = window.findChild(QQuickItem, "customMapImage")
        _wait(slow.started.is_set)
        host.preview(first)
        QTest.qWait(60)
        host.preview(last)
        _wait(lambda: art.property("progress") == 1 and art.property("paintedWidth") > 0)
        assert not slow.done.is_set()
        assert Path(art.property("source").toLocalFile()) == last
        assert art.property("immediate")
        slow.release.set()
        _wait(slow.done.is_set)
        QTest.qWait(60)
        assert Path(art.property("source").toLocalFile()) == last
        host.state["editing"] = False
        host.changed.emit()
        app.processEvents()
        assert art.property("source").isEmpty()
    finally:
        slow.release.set()
        if slow.started.is_set():
            slow.done.wait(timeout=3)
        window.close()
        engine.deleteLater()
        app.processEvents()
