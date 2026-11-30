"""Enable buttons, import status color, and gallery floor filtering.

Synthetic rows stand in for a saved package. They are not production members.
"""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Property, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtQuick import QQuickWindow
from PySide6.QtTest import QTest

APP = QGuiApplication.instance() or QGuiApplication([])

from backend import Backend
from client_imported_resources import (
    ImportedResourceService, _activatable_context_keys,
)
from client_paths import WORK_ROOT


def _slug(context):
    return context.replace(":", "-")


def _component(component_id, role, context):
    return dict(componentId=component_id, type=role, contexts=[context])


def _pair(context, *, extra_controls=False):
    slug = _slug(context)
    rows = [
        _component("base-" + slug, "recognition-base", context),
        _component("controls-" + slug, "controls-profile", context),
    ]
    if extra_controls:
        rows.append(_component("controls-extra-" + slug, "controls-profile", context))
    return rows


def _row(*contexts, status="saved", display_only=False, extra_controls=False):
    components = []
    for context in contexts:
        if display_only:
            components.append(_component("display-" + _slug(context), "display", context))
        else:
            components.extend(_pair(context, extra_controls=extra_controls))
    return dict(key="pkg/1.0.0", packageId="pkg", resourceVersion="1.0.0",
                manifestSha256="ab" * 32, status=status, components=components)


class ActivatableContextTests(unittest.TestCase):
    def test_known_contexts_keep_their_order_and_later_seasons_follow(self):
        self.assertEqual(_activatable_context_keys(_row("s0:difficult")), ["s0:difficult"])
        self.assertEqual(_activatable_context_keys(_row("s2:nightmare")), ["s2:nightmare"])
        self.assertEqual(
            _activatable_context_keys(_row("s2:difficult", "s0:nightmare")),
            ["s0:nightmare", "s2:difficult"])
        self.assertEqual(
            _activatable_context_keys(_row("s2:nightmare", "s2:difficult")),
            ["s2:difficult", "s2:nightmare"])

    def test_incomplete_or_invalid_pairs_stay_hidden(self):
        self.assertEqual(_activatable_context_keys(_row("s2:nightmare", status="damaged")), [])
        self.assertEqual(_activatable_context_keys(_row("s2:nightmare", display_only=True)), [])
        base_only = _row()
        base_only["components"] = [_component("base-s2-nightmare", "recognition-base", "s2:nightmare")]
        self.assertEqual(_activatable_context_keys(base_only), [])
        self.assertEqual(_activatable_context_keys(_row("s2:nightmare", extra_controls=True)), [])
        self.assertEqual(_activatable_context_keys(_row("s2:difficulty2")), [])

    def test_saved_row_exposes_the_later_season_enable_option(self):
        service = ImportedResourceService(SimpleNamespace(root=Path(".")))
        self.addCleanup(service.shutdown)
        service._set_rows([_row("s2:nightmare")])
        row = service.packageRows[0]
        self.assertEqual(row["activatableContexts"], ["s2:nightmare"])
        self.assertTrue(row["canActivate"])
        options = {item["context"]: item["label"] for item in service.activationOptions}
        self.assertEqual(options["s2:nightmare"], "启用 S2 噩梦")


class ImportStatusTests(unittest.TestCase):
    def setUp(self):
        self.service = ImportedResourceService(SimpleNamespace(root=Path(".")))
        self.addCleanup(self.service.shutdown)

    def test_validation_failure_is_an_error_and_the_next_step_clears_it(self):
        self.service._problem("resource-package-extension-unsupported")
        self.assertTrue(self.service.hasError)
        self.assertIn("结构包", self.service.message)
        self.service._set_status("正在校验并导入资源包…")
        self.assertFalse(self.service.hasError)

    def test_failed_automatic_enable_keeps_the_error(self):
        self.service._automatic_import = True
        self.service._set_status("请选择星图结构包。", error=True)
        self.service._finish_automatic_import(False)
        self.assertTrue(self.service.hasError)
        self.assertTrue(self.service.message.startswith("新导入版本已保存，但未启用。"))

    def test_import_report_color_survives_the_follow_up_list(self):
        inventory = SimpleNamespace(catalog_issue="", rows=(), generation=1)
        self.service._token = 7
        self.service._kind = "list"
        self.service._busy = True
        self.service._import_report = (
            "未导入",
            "请选择星图结构包（.xingtu-map / .xingtu-base）或作者路线包（.xingtu-route）。",
            True)
        self.service._complete(7, {"inventory": inventory}, None)
        self.assertTrue(self.service.hasError)
        self.assertIn("请选择星图结构包", self.service.message)
        self.assertNotIn("列表暂时无法读取", self.service.message)

        inventory = SimpleNamespace(catalog_issue="resource-catalog-unreadable", rows=(), generation=2)
        self.service._token = 8
        self.service._kind = "list"
        self.service._busy = True
        self.service._import_report = ("版本已保存", "资源版本已保存，尚未启用。", False)
        self.service._complete(8, {"inventory": inventory}, None)
        self.assertTrue(self.service.hasError)
        self.assertIn("列表暂时无法读取", self.service.message)


def _layer(name):
    return SimpleNamespace(id=name, name=name, variants=[
        SimpleNamespace(id="route", name="路线", layers={"1": Path("one.png"), "2": Path("two.png")})])


class FloorFilterTests(unittest.TestCase):
    def setUp(self):
        WORK_ROOT.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="qt-floor-filter-", dir=WORK_ROOT)
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / ".qt-lab-owner").write_text("qt-quick-isolated-v1", encoding="utf-8")
        self.backend = Backend(root, resource_resolver=object(), defer_loading=True)
        self.addCleanup(self.backend.shutdown)

    def _context(self, floors):
        return SimpleNamespace(
            profiles=[SimpleNamespace(profile_id="author", maps=[_layer("alpha")])],
            pack=SimpleNamespace(floors=floors),
            path_stamps={},
            floor_metadata={})

    def test_removed_floor_stops_filtering_only_after_the_pack_loads(self):
        self.backend._profile = "author"
        self.backend._floor = "9"
        self.backend._context_floors[("s0", "nightmare")] = "9"
        self.backend.context = None
        self.backend._apply_rows()
        self.assertEqual(self.backend._floor, "9")

        self.backend.context = self._context(("1", "2"))
        self.backend.context.pack = None
        self.backend._apply_rows()
        self.assertEqual(self.backend._floor, "9")

        self.backend.resource_resolver = None
        self.backend.context = self._context(("1", "2"))
        self.backend._apply_rows()
        self.assertEqual(self.backend._floor, "9")

        self.backend.resource_resolver = object()
        self.backend._apply_rows()
        self.assertEqual(self.backend._floor, "")
        self.assertEqual(self.backend._context_floors[("s0", "nightmare")], "")
        self.assertEqual(sorted(row["floor"] for row in self.backend.model.rows), ["1", "2"])

        self.backend._floor = "1"
        self.backend._apply_rows()
        self.assertEqual(self.backend._floor, "1")
        self.assertEqual([row["floor"] for row in self.backend.model.rows], ["1"])


class _Actions(QObject):
    changed = Signal()
    importSelectionCancelled = Signal()

    def __init__(self):
        super().__init__()
        self._pending = False
        self._recovery = False

    operationPending = Property(bool, lambda self: self._pending, notify=changed)
    recoveryPending = Property(bool, lambda self: self._recovery, notify=changed)


class _Status(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self._message = "请选择星图结构包。"
        self._error = True

    message = Property(str, lambda self: self._message, notify=changed)
    hasError = Property(bool, lambda self: self._error, notify=changed)


class _GalleryState(QObject):
    changed = Signal()
    seasonOptions = Property("QVariantList", lambda self: [
        {"id": "s0", "label": "S0"}, {"id": "s1", "label": "S1"}], constant=True)
    currentSeason = Property(str, lambda self: "s0", notify=changed)
    currentMode = Property(str, lambda self: "nightmare", notify=changed)
    currentProfile = Property(str, lambda self: "shared-structure", notify=changed)
    busy = Property(bool, lambda self: False, notify=changed)
    operationStage = Property(str, lambda self: "", notify=changed)
    message = Property(str, lambda self: "", notify=changed)


class _Coordinator(QObject):
    @Slot(str)
    def navigate(self, _value):
        return None


class GalleryStatusTests(unittest.TestCase):
    def setUp(self):
        from backend import GalleryProfiles, ResourceRows

        class BackendStandIn(QObject):
            changed = Signal()
            viewChanging = Signal(str)
            viewChanged = Signal(str)

            def __init__(self):
                super().__init__()
                self.model = ResourceRows()
                self.gallery_profiles = GalleryProfiles()
                self.gallery_profiles.reconcile_profiles([
                    dict(id="author-a", name="作者甲", availableMaps=1, mapCount=1, previewUrl="")])
                self._busy = False

            season = Property(str, lambda self: "s0", notify=changed)
            mode = Property(str, lambda self: "nightmare", notify=changed)
            profiles = Property("QVariantList", lambda self: [], notify=changed)
            galleryProfileModel = Property(QObject, lambda self: self.gallery_profiles, constant=True)
            profileId = Property(str, lambda self: "author-a", notify=changed)
            floor = Property(str, lambda self: "", notify=changed)
            floorOptions = Property("QVariantList", lambda self: [dict(name="全部楼层", value="")], notify=changed)
            busy = Property(bool, lambda self: self._busy, notify=changed)
            hasError = Property(bool, lambda self: False, notify=changed)
            message = Property(str, lambda self: "隔离测试资源", notify=changed)
            mapCount = Property(int, lambda self: 1, notify=changed)
            selectedKey = Property(str, lambda self: "", notify=changed)
            selectedRow = Property(int, lambda self: -1, notify=changed)
            selectedImage = Property(str, lambda self: "", notify=changed)
            selectedFloor = Property(str, lambda self: "", notify=changed)
            viewKey = Property(str, lambda self: "s0/nightmare/author-a//", notify=changed)

            @Slot(bool)
            def setActive(self, _active):
                return None

            @Slot()
            def clearGallerySearch(self):
                return None

            @Slot()
            def selectFirstLayer(self):
                return None

            @Slot(str, str)
            def setContext(self, _season, _mode):
                return None

            @Slot()
            def refresh(self):
                return None

        self.backend = BackendStandIn()
        self.state = _GalleryState()
        self.actions = _Actions()
        self.status = _Status()
        self.engine = QQmlEngine()
        self.warnings = []
        self.engine.warnings.connect(lambda rows: self.warnings.extend(row.toString() for row in rows))
        for name, value in dict(backend=self.backend, resourceModel=self.backend.model,
                                session=self.state, settingsService=self.state,
                                resourceService=self.state, clientCoordinator=_Coordinator()).items():
            self.engine.rootContext().setContextProperty(name, value)
        self.component = QQmlComponent(self.engine, QUrl.fromLocalFile(
            str(Path(__file__).with_name("ClientGallery.qml"))))
        self.assertFalse(self.component.isError(), "\n".join(row.toString() for row in self.component.errors()))
        self.page = self.component.create()
        self.assertIsNotNone(self.page)
        self.page.setProperty("packageActions", self.actions)
        self.page.setProperty("packageStatusOwner", self.status)
        self.window = QQuickWindow()
        self.page.setParentItem(self.window.contentItem())
        self.window.resize(1000, 900)
        self.page.setWidth(1000)
        self.page.setHeight(900)
        self.window.show()
        QTest.qWait(30)
        self.addCleanup(self._close)

    def _close(self):
        import shiboken6
        self.window.hide()
        if shiboken6.isValid(self.page):
            self.page.setParentItem(None)
            self.page.deleteLater()
        self.window.deleteLater()
        self.component.deleteLater()
        self.engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        APP.processEvents()

    def _item(self, name):
        def find(item):
            if item.objectName() == name:
                return item
            for child in item.childItems():
                found = find(child)
                if found is not None:
                    return found
            return None
        found = find(self.window.contentItem())
        self.assertIsNotNone(found, name)
        return found

    def test_disabled_import_card_explains_the_block_and_errors_are_red(self):
        hint = self._item("galleryImportCardHint")
        self.assertEqual(hint.property("text"), "点一下，选择本机上的资源包")
        message = self._item("galleryOperationMessage")
        self.assertEqual(message.property("color").name(), "#b8364a")

        self.status._error = False
        self.status.changed.emit()
        APP.processEvents()
        self.assertEqual(message.property("color").name(), "#526785")

        self.actions._pending = True
        self.actions.changed.emit()
        APP.processEvents()
        self.assertEqual(hint.property("text"), "请先完成当前的资源操作")
        self.assertFalse(self._item("galleryImportCard").property("enabled"))

        self.actions._pending = False
        self.actions._recovery = True
        self.actions.changed.emit()
        APP.processEvents()
        self.assertEqual(hint.property("text"), "请先在图库管理中完成上次操作")
        self.assertFalse(self.warnings, "\n".join(self.warnings))

    def test_resource_page_status_uses_the_same_error_color(self):
        service = ImportedResourceService(SimpleNamespace(root=Path(".")))
        self.addCleanup(service.shutdown)
        service._problem("resource-package-extension-unsupported")
        engine = QQmlEngine()
        warnings = []
        engine.warnings.connect(lambda rows: warnings.extend(row.toString() for row in rows))
        coordinator = _Coordinator()
        engine.rootContext().setContextProperty("resourceService", service)
        engine.rootContext().setContextProperty("clientCoordinator", coordinator)
        component = QQmlComponent(engine, QUrl.fromLocalFile(
            str(Path(__file__).with_name("ClientImportedResources.qml"))))
        self.assertFalse(component.isError(), "\n".join(row.toString() for row in component.errors()))
        page = component.create()
        self.assertIsNotNone(page)
        window = QQuickWindow()
        page.setParentItem(window.contentItem())
        window.resize(900, 640)
        page.setWidth(900)
        page.setHeight(640)
        window.show()
        QTest.qWait(30)
        try:
            label = None

            def find(item):
                nonlocal label
                if item.objectName() == "resourceStatusMessage":
                    label = item
                for child in item.childItems():
                    find(child)

            find(window.contentItem())
            self.assertIsNotNone(label)
            self.assertEqual(label.property("color").name(), "#b8364a")
            self.assertIn("结构包", label.property("text"))
            self.assertFalse(warnings, "\n".join(warnings))
        finally:
            window.hide()
            page.setParentItem(None)
            page.deleteLater()
            window.deleteLater()
            component.deleteLater()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            APP.processEvents()


if __name__ == "__main__":
    unittest.main()
