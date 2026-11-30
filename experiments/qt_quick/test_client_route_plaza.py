"""Offscreen Qt events + real shared services against the existing local HTTP fixture."""
import json
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")
from PySide6.QtCore import QObject, QUrl, QPoint, QPointF, Qt, Slot, QCoreApplication, QEvent
from PySide6.QtGui import QAccessible, QGuiApplication, QKeyEvent
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickItem
from PySide6.QtTest import QTest
from client_paths import WORK_ROOT
from client_custom_gallery import CustomGalleryService
from client_route_plaza import RoutePlazaService
from custom_maps import CustomMapLibrary, GalleryStore
from test_custom_maps import write_package
from test_route_plaza import FakeServer, package_bytes, synthetic_navigation_catalog
import route_plaza

APP = QGuiApplication.instance() or QGuiApplication([])
HERE = Path(__file__).resolve().parent


def until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        APP.processEvents()
        if predicate():
            return
        time.sleep(.002)
    raise AssertionError("Qt plaza operation did not complete")


def item(root, name):
    pending, visited = [root], set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        if current.objectName() == name:
            return current
        pending.extend(current.children())
        if isinstance(current, QQuickItem):
            pending.extend(current.childItems())
    return None


class Router(QObject):
    def __init__(self):
        super().__init__()
        self.pages = []
    @Slot(str)
    def navigate(self, page):
        self.pages.append(page)


class PlazaTests(unittest.TestCase):
    def setUp(self):
        navigation = patch.object(route_plaza, "NAVIGATION_TEMPLATES", synthetic_navigation_catalog())
        navigation.start()
        self.addCleanup(navigation.stop)
        WORK_ROOT.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="qt-plaza-test-", dir=WORK_ROOT)
        self.root = Path(self.temp.name)
        (self.root / ".qt-lab-owner").write_text("qt-quick-isolated-v1")
        self.server = FakeServer()
        self.env = patch.dict(os.environ, XINGTU_ACCOUNT_API_URL=self.server.url)
        self.env.start()
        write_package(self.root / "maps")
        manifest = self.root / "maps/manifest.json"
        data = json.loads(manifest.read_text())
        data["maps"][0]["templateId"] = "nightmare-layout-01"
        manifest.write_text(json.dumps(data))
        self.galleries = CustomGalleryService(self.root, library=CustomMapLibrary(self.root / "maps"),
                                               default_path=self.root / "none.json")
        until(lambda: not self.galleries.busy and bool(self.galleries.snapshot["galleries"]))
        self.service = RoutePlazaService(self.root, self.galleries)
        from client_settings import SettingsService
        self.settings = SettingsService(self.root)
        self.threads = []
        self.service.changed.connect(lambda: self.threads.append(threading.get_ident()))
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.settings.shutdown()
        self.service.shutdown()
        self.galleries.shutdown()
        APP.processEvents()
        self.env.stop()
        self.server.close()
        self.temp.cleanup()

    def load(self):
        self.service.setActive(True)
        until(lambda: not self.service.snapshot["busy"])
        self.assertEqual(self.service.snapshot["count"], 1)

    def sign_in(self):
        self.service.openAccount()
        self.service.submitAccount("alice", "", "", "", "secret1", "")
        until(lambda: not self.service.snapshot["busy"])
        self.assertEqual(self.service.snapshot["username"], "alice")

    def download(self):
        self.service.downloadRoute("ver-2")
        until(lambda: not self.service.snapshot["busy"] and not self.galleries.busy)
        self.assertFalse(self.service.snapshot["error"], self.service.snapshot)
        return next(g for g in self.galleries.snapshot["galleries"] if g.get("source"))

    def test_lazy_public_search_stable_model_and_error_retry(self):
        self.assertEqual(self.server.calls, [])
        self.load()
        mutations = self.service.model.mutations
        self.service.search("速通")
        until(lambda: not self.service.snapshot["busy"])
        self.assertIn("query=", self.server.calls[-1][1])
        self.assertEqual(self.service.model.mutations, mutations)
        self.assertEqual(set(self.threads), {threading.get_ident()})
        with patch.object(self.service, "listing", side_effect=route_plaza.AccountError("网络连接失败")):
            self.service.search("offline")
            until(lambda: not self.service.snapshot["busy"])
        self.assertTrue(self.service.snapshot["error"])
        self.assertEqual(self.service.model.rowCount(), 1)
        self.service.search("")
        until(lambda: not self.service.snapshot["busy"])
        self.assertFalse(self.service.snapshot["error"])

    def test_login_resumes_download_and_gallery_consumers_preserve_source(self):
        self.load()
        notifications = []
        self.galleries.galleriesChanged.connect(lambda: notifications.append(True))
        self.service.downloadRoute("ver-2")
        self.assertTrue(self.service.snapshot["accountOpen"])
        self.service.submitAccount("alice", "", "", "", "secret1", "")
        until(lambda: not self.service.snapshot["busy"] and not self.galleries.busy)
        self.assertFalse(self.service.snapshot["accountOpen"])
        row = self.service.model.rows[0]
        self.assertTrue(row["installed"])
        gid = next(g["id"] for g in self.galleries.snapshot["galleries"] if g.get("source"))
        self.assertTrue(self.galleries.display_snapshot(gid, "m")["points"])
        self.assertEqual(len(notifications), 1)
        self.galleries.selectGallery(gid)
        until(lambda: not self.galleries.busy)
        self.assertTrue(self.galleries.snapshot["readonly"])
        self.assertTrue(self.galleries.snapshot["canDelete"])
        self.galleries.setUseHandler(lambda target: dict(success=True, applied=True))
        self.galleries.useGallery()
        self.assertEqual(self.galleries.snapshot["inUse"], gid)
        self.service.downloadRoute("ver-2")
        until(lambda: not self.service.snapshot["busy"] and not self.galleries.busy)
        self.assertEqual(self.galleries.snapshot["inUse"], gid)
        self.assertEqual(len(self.galleries.snapshot["galleries"]), 2)
        self.galleries.copyGallery("我的副本")
        until(lambda: not self.galleries.busy)
        self.assertFalse(self.galleries.snapshot["readonly"])
        self.assertIsNone(self.galleries.snapshot["source"])
        reloaded = GalleryStore(self.galleries.path, self.root / "none.json")
        self.assertTrue(reloaded.readonly(gid))
        self.assertNotIn("source", reloaded.export(gid))
        # Mutating another gallery must keep the read-only downloaded row in the write receipt.
        self.assertEqual(len(reloaded.galleries()), 3)
        self.galleries.setActiveGallery("")
        self.galleries.selectGallery(gid)
        until(lambda: not self.galleries.busy)
        self.galleries.requestDeleteGallery()
        self.galleries.confirmOperation(True)
        until(lambda: not self.galleries.busy)
        self.assertFalse(self.service.model.rows[0]["installed"])

    def test_bad_password_register_code_and_recover_logout(self):
        self.service.openAccount()
        self.service.submitAccount("alice", "", "", "", "wrong-1", "")
        until(lambda: not self.service.snapshot["busy"])
        self.assertIn("密码错误", self.service.snapshot["accountMessage"])
        self.service.setAccountMode("注册")
        self.service.submitAccount("", "bob_1", "bob@example.com", "", "secret1", "different")
        self.assertIn("不一致", self.service.snapshot["accountMessage"])
        self.service.submitAccount("", "bob_1", "bob@example.com", "", "secret1", "secret1")
        until(lambda: not self.service.snapshot["busy"])
        self.assertTrue(self.service.snapshot["hasRecoveryCode"])
        self.assertEqual(self.service.snapshot["accountMessage"],
                         "注册成功。请保存恢复码；确认保存后，本机不再显示。")
        self.assertNotIn(self.service.recoveryCode, json.dumps(self.service.snapshot))
        self.service.closeAccount()
        self.service.openAccount()
        self.assertEqual(self.service.snapshot["accountMessage"],
                         "请保存账号恢复码；确认保存后，本机不再显示。退出软件后，本机不再保留。")
        self.service.finishSignIn()
        self.assertEqual(self.service.recoveryCode, "")
        self.service.logout()
        until(lambda: not self.service.snapshot["busy"])
        self.assertEqual(self.service.snapshot["username"], "")
        self.service.openAccount()
        self.service.setAccountMode("找回密码")
        self.service.submitAccount("bob_1", "", "", "ABCD-EFGH-JKMP-QRST", "secret2", "secret2")
        until(lambda: not self.service.snapshot["busy"])
        self.assertEqual(self.service.snapshot["accountMode"], "登录")
        self.assertIn("重置", self.service.snapshot["accountMessage"])

    def test_closed_login_never_reopens_or_resumes_download(self):
        self.load()
        gate, entered = threading.Event(), threading.Event()
        original = self.service.account._api
        def blocked(*args, **kwargs):
            entered.set()
            gate.wait(3)
            return original(*args, **kwargs)
        with patch.object(self.service.account, "_api", side_effect=blocked):
            self.service.downloadRoute("ver-2")
            self.service.submitAccount("alice", "", "", "", "secret1", "")
            self.assertTrue(entered.wait(2))
            self.service.closeAccount()
            self.service.setActive(False)
            gate.set()
            until(lambda: not self.service.snapshot["busy"])
        self.assertFalse(self.service.snapshot["accountOpen"])
        self.assertFalse(self.galleries.path.exists())
        self.assertFalse(any("/download" in call[1] for call in self.server.calls))

    def blocked_download(self, during):
        self.load()
        self.sign_in()
        gate, entered = threading.Event(), threading.Event()
        original = route_plaza.fetch_archive
        def blocked(*args):
            entered.set()
            gate.wait(3)
            return original(*args)
        with patch.object(route_plaza, "fetch_archive", side_effect=blocked):
            self.service.downloadRoute("ver-2")
            self.service.downloadRoute("ver-2")  # No second accepted writer.
            self.assertTrue(entered.wait(2))
            during()
            gate.set()
            until(lambda: not self.service.snapshot["busy"] and not self.galleries.busy)
        self.assertFalse(self.galleries.path.exists())
        self.assertFalse(self.service.model.rows[0]["installed"])
        self.assertEqual(sum("/download" in call[1] for call in self.server.calls), 1)

    @contextmanager
    def slow_download(self):
        gate, entered = threading.Event(), threading.Event()
        original = route_plaza.fetch_archive
        def blocked(*args):
            entered.set()
            if not gate.wait(4):
                raise AssertionError('download gate not released')
            return original(*args)
        with patch.object(route_plaza, 'fetch_archive', side_effect=blocked):
            self.service.downloadRoute('ver-2')
            self.assertTrue(entered.wait(2))
            try:
                yield gate
            finally:
                gate.set()
                until(lambda: not self.service.snapshot['busy'] and not self.galleries.busy)

    def test_slow_download_allows_selection_edit_use_and_preserves_undo_redo(self):
        self.load()
        self.sign_in()
        self.galleries.createGallery('编辑中')
        until(lambda: not self.galleries.busy)
        first = self.galleries.snapshot['selectedGallery']
        self.galleries.createGallery('另一套')
        until(lambda: not self.galleries.busy)
        second = self.galleries.snapshot['selectedGallery']
        used = []
        self.galleries.setUseHandler(lambda gid: used.append(gid) or dict(success=True, applied=True))
        ui_thread = threading.get_ident()
        prepare_threads, write_threads = [], []
        original_prepare, original_write = route_plaza.prepare_install, self.galleries._write
        def prepare(*args, **kwargs):
            prepare_threads.append(threading.get_ident())
            return original_prepare(*args, **kwargs)
        def write(operation):
            write_threads.append(threading.get_ident())
            return original_write(operation)
        with patch.object(route_plaza, 'prepare_install', side_effect=prepare), \
                patch.object(self.galleries, '_write', side_effect=write):
            with self.slow_download():
                self.assertFalse(self.galleries.busy)
                self.assertEqual(self.galleries.pool.activeThreadCount(), 0)
                self.galleries.useGallery()
                self.galleries.selectGallery(first)
                until(lambda: not self.galleries.busy)
                self.galleries.useGallery()
                self.assertEqual(used, [second, first])
                self.galleries.selectMap('m')
                until(lambda: not self.galleries.busy)
                self.assertTrue(self.galleries.snapshot['editing'])
                self.galleries.addPoint(45., 45.)
                until(lambda: not self.galleries.busy)
                self.galleries.addPoint(75., 15.)
                until(lambda: not self.galleries.busy)
                self.assertEqual(len(self.galleries.snapshot['points']), 2)
                self.galleries.undo()
                until(lambda: not self.galleries.busy)
                before = self.galleries.snapshot
                self.assertTrue(before['canUndo'])
                self.assertTrue(before['canRedo'])
        after = self.galleries.snapshot
        for field in ('selectedGallery', 'selectedMap', 'selectedFloor', 'editing', 'inUse',
                      'points', 'canUndo', 'canRedo'):
            self.assertEqual(after[field], before[field], field)
        self.assertTrue(self.service.model.rows[0]['installed'])
        self.galleries.redo()
        until(lambda: not self.galleries.busy)
        self.assertEqual(len(self.galleries.snapshot['points']), 2)
        self.assertNotEqual(prepare_threads[0], ui_thread)
        self.assertNotIn(prepare_threads[0], write_threads)
        self.assertNotIn(ui_thread, write_threads)

    def prepared_while_writing(self, during):
        self.load()
        self.sign_in()
        writer_entered, writer_release = threading.Event(), threading.Event()
        original = self.galleries._write
        def blocked(operation):
            writer_entered.set()
            if not writer_release.wait(4):
                raise AssertionError('writer gate not released')
            return original(operation)
        with patch.object(self.galleries, '_write', side_effect=blocked):
            with self.slow_download() as download_release:
                try:
                    self.galleries.createGallery('下载时创建')
                    self.assertTrue(writer_entered.wait(1))
                    download_release.set()
                    until(lambda: self.galleries.pendingWrites)
                    self.assertTrue(self.service.snapshot['busy'])
                    during()
                finally:
                    writer_release.set()

    def test_prepared_download_waits_for_short_writer_then_commits(self):
        self.prepared_while_writing(lambda: None)
        self.assertTrue(self.service.model.rows[0]['installed'])
        self.assertEqual(self.galleries.snapshot['galleryName'], '下载时创建')
        self.assertEqual(len(self.galleries.snapshot['galleries']), 3)
        self.assertFalse(self.galleries.pendingWrites)

    def test_refresh_while_prepared_save_is_queued_revokes_before_write(self):
        self.prepared_while_writing(self.galleries.refresh)
        self.assertFalse(self.service.model.rows[0]['installed'])
        self.assertFalse(any(row.get('source') for row in self.galleries.snapshot['galleries']))
        self.assertFalse(self.galleries._refresh_pending)
        self.assertFalse(self.galleries.pendingWrites)

    def test_cancel_while_prepared_save_is_queued_revokes_before_write(self):
        self.prepared_while_writing(self.service.cancelDownload)
        self.assertFalse(self.service.model.rows[0]['installed'])
        self.assertFalse(any(row.get('source') for row in self.galleries.snapshot['galleries']))

    def test_close_while_prepared_save_is_queued_does_not_import(self):
        self.prepared_while_writing(self.service.cancel)
        self.assertFalse(self.service.model.rows[0]['installed'])
        self.assertFalse(any(row.get('source') for row in self.galleries.snapshot['galleries']))
        self.assertFalse(self.galleries.pendingWrites)

    def test_cancelled_refresh_error_does_not_reopen_login_or_resume_download(self):
        self.load()
        self.sign_in()
        self.service.account._session.access_expires = 0
        self.server.fail_refresh = True
        entered, release = threading.Event(), threading.Event()
        original = self.service.account._api
        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise AssertionError('refresh gate not released')
            return original(*args, **kwargs)
        with patch.object(self.service.account, '_api', side_effect=blocked):
            self.service.downloadRoute('ver-2')
            try:
                self.assertTrue(entered.wait(1))
                self.service.cancelDownload()
            finally:
                release.set()
            until(lambda: not self.service.snapshot['busy'])
        self.assertFalse(self.service.snapshot['accountOpen'])
        self.assertIsNone(self.service._pending_download)
        self.assertIn('已取消', self.service.snapshot['message'])

    def test_unexpected_worker_failure_logs_only_type(self):
        with self.assertLogs('client_route_plaza', level='WARNING') as logs:
            with patch.object(self.service, 'listing', side_effect=RuntimeError('private-request-value')):
                self.service.search('')
                until(lambda: not self.service.snapshot['busy'])
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('private-request-value', ''.join(logs.output))
        self.assertNotIn('private-request-value', self.service.snapshot['message'])

    def test_cancel_then_retry_does_not_import_late_result(self):
        self.blocked_download(self.service.cancelDownload)
        self.assertTrue(self.service.snapshot["error"])
        self.download()

    def test_resource_refresh_revokes_download_and_is_drained(self):
        self.blocked_download(self.galleries.refresh)
        self.assertFalse(self.galleries._refresh_pending)

    def test_app_close_drains_without_late_ui_or_import(self):
        self.blocked_download(self.service.cancel)
        self.assertFalse(self.service.snapshot["accountOpen"])
        self.service.openAccount()
        self.assertFalse(self.service.snapshot["accountOpen"])

    def test_tampered_download_and_expired_login_show_errors(self):
        self.load()
        self.sign_in()
        self.server.served = b"tampered"
        self.service.downloadRoute("ver-2")
        until(lambda: not self.service.snapshot["busy"])
        self.assertIn("校验失败", self.service.snapshot["message"])
        self.assertFalse(self.galleries.path.exists())
        self.service.account._session.access_expires = 0
        self.server.fail_refresh = True
        self.service.downloadRoute("ver-2")
        until(lambda: not self.service.snapshot["busy"])
        self.assertEqual(self.service.snapshot["username"], "")
        self.assertIn("重新登录", self.service.snapshot["message"])
        self.assertTrue(self.service.snapshot['accountOpen'])
        self.assertIsNotNone(self.service._pending_download)
        self.server.fail_refresh = False
        self.server.served = None
        self.service.submitAccount('alice', '', '', '', 'secret1', '')
        until(lambda: not self.service.snapshot['busy'])
        self.assertTrue(self.service.model.rows[0]['installed'])

    def test_blocked_download_keeps_server_message_without_relogin_dialog(self):
        self.load()
        self.sign_in()
        original = self.service.account._api
        def blocked(method, path, body=None, **kwargs):
            if path.endswith('/download'):
                raise route_plaza.AccountError('账号被封禁，请联系管理员', 403, 'ACCOUNT_BLOCKED')
            return original(method, path, body, **kwargs)
        with patch.object(self.service.account, '_api', side_effect=blocked):
            self.service.downloadRoute('ver-2')
            until(lambda: not self.service.snapshot['busy'])
        self.assertEqual(self.service.snapshot['username'], '')
        self.assertIn('账号被封禁', self.service.snapshot['message'])
        self.assertNotIn('登录已失效', self.service.snapshot['message'])
        self.assertFalse(self.service.snapshot['accountOpen'])
        self.assertIsNone(self.service._pending_download)

    def test_store_save_failure_rolls_back_source_and_revision(self):
        store = GalleryStore(self.root / "store.json", self.root / "none.json")
        points = [dict(floor="1", x=30, y=30, kind="via")]
        source = dict(workId="work", versionId="v1", author="fixture")
        gid = store.install_plaza("first", dict(m=dict(points=points)), source)
        before = store.path.read_bytes()
        with patch.object(store, "_save", return_value=False):
            with self.assertRaises(OSError):
                store.install_plaza("second", dict(m=dict(points=points)), dict(source, versionId="v2"))
        self.assertEqual(store.revision, 1)
        self.assertEqual(store.plaza_versions(), {"work": "v1"})
        self.assertEqual(store.name(gid), "first")
        self.assertEqual(store.path.read_bytes(), before)

    def test_hidden_download_updates_global_status_then_visible_badge(self):
        self.load()
        self.sign_in()
        self.service.setActive(False)
        mutations = self.service.model.mutations
        self.download()
        self.assertEqual(self.service.model.mutations, mutations)
        self.assertIn("已下载", self.service.snapshot["message"])
        self.service.setActive(True)
        self.assertTrue(self.service.model.rows[0]["installed"])

    def test_missing_editor_resources_and_busy_writer_never_import(self):
        self.load()
        self.sign_in()
        self.galleries._pending = dict(kind="delete")
        self.service.downloadRoute("ver-2")
        self.assertIn("正忙", self.service.snapshot["message"])
        self.galleries._pending = None
        self.galleries.library = CustomMapLibrary(self.root / "missing")
        self.service.downloadRoute("ver-2")
        until(lambda: not self.service.snapshot["busy"])
        self.assertIn("未安装", self.service.snapshot["message"])
        self.assertFalse(self.galleries.path.exists())

    def test_new_version_replaces_gallery_id_and_reports_update_badge(self):
        from dataclasses import replace
        self.load()
        self.sign_in()
        installed = self.download()
        current = self.service._routes["ver-2"]
        for revision in (1, 2):
            rollback = replace(current, version_id='other-version', revision=revision)
            self.service._routes = {rollback.version_id: rollback}
            self.service._refresh_rows()
            self.assertFalse(self.service.model.rows[0]['updateAvailable'])
        newer = replace(current, version_id="ver-3", revision=3)
        self.service._routes = {newer.version_id: newer}
        self.service._refresh_rows()
        self.assertTrue(self.service.model.rows[0]["updateAvailable"])
        manifest, grant = route_plaza.download(self.service.account, current)
        manifest["revision"] = 3
        with patch.object(route_plaza, "download", return_value=(manifest, grant)):
            self.service.downloadRoute("ver-3")
            until(lambda: not self.service.snapshot["busy"])
        self.assertTrue(self.service.model.rows[0]["installed"])
        self.assertFalse(self.service.model.rows[0]["updateAvailable"])
        again = next(g for g in self.galleries.snapshot["galleries"] if g.get("source"))
        self.assertEqual(again["id"], installed["id"])
        self.assertEqual(again["source"]["versionId"], "ver-3")

    def test_qml_mouse_keyboard_login_search_and_navigation(self):
        engine = QQmlApplicationEngine()
        engine.addImageProvider("plazaroute", self.service.thumbnails)
        router = Router()
        engine.rootContext().setContextProperty("routePlazaService", self.service)
        engine.rootContext().setContextProperty("clientCoordinator", router)
        engine.rootContext().setContextProperty("settingsService", self.settings)
        warnings = []
        engine.warnings.connect(lambda rows: warnings.extend(str(row) for row in rows))
        engine.loadData(b'''import QtQuick
import QtQuick.Controls.Basic
ApplicationWindow { visible: true; width: 1000; height: 720
ClientRoutePlaza { anchors.fill: parent; anchors.margins: 24 }
ClientAccount {}
}''', QUrl.fromLocalFile(str(HERE / "plaza-test-harness.qml")))
        self.assertTrue(engine.rootObjects(), warnings)
        window = engine.rootObjects()[0]
        def click(name):
            target = item(window, name)
            self.assertIsNotNone(target, name)
            point = target.mapToScene(QPointF(target.width()/2, target.height()/2)).toPoint()
            QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, point)
            APP.processEvents()
        def type_text(text):
            for char in text:
                QCoreApplication.sendEvent(window, QKeyEvent(QEvent.KeyPress, ord(char.upper()), Qt.NoModifier, char))
                QCoreApplication.sendEvent(window, QKeyEvent(QEvent.KeyRelease, ord(char.upper()), Qt.NoModifier, char))
        try:
            until(lambda: self.service.snapshot["loaded"] and not self.service.snapshot["busy"])
            scope = item(window, "plazaRouteScope")
            sort = item(window, "plazaSort")
            self.assertFalse(scope.property("visible"))
            self.assertTrue(sort.property("visible"))
            self.assertTrue(item(window, "plazaSeasonFilter").property("visible"))
            self.assertTrue(item(window, "plazaModeFilter").property("visible"))
            until(lambda: item(window, "plazaPreview_ver-2") is not None)
            inline = item(window, "plazaInlinePreview_ver-2")
            self.assertFalse(inline.property("visible"))
            self.assertTrue(inline.property("source").isEmpty())
            click("plazaPreview_ver-2")
            preview = item(window, "plazaPreviewDialog")
            until(lambda: preview.property("opened"))
            self.assertEqual(preview.property("title"), "噩梦速通")
            self.assertTrue(item(window, "plazaLoadPreview").property("visible"))
            QTest.keyClick(window, Qt.Key_Escape)
            until(lambda: not preview.property("visible"))
            self.service.structure_available = lambda *_: False
            until(lambda: item(window, "plazaDownload_ver-2") is not None)
            click("plazaDownload_ver-2")
            dialog = item(window, "plazaStructureRequired")
            until(lambda: dialog.property("opened"))
            self.assertIn("灾厄之女 · 噩梦」结构包", dialog.property("message"))
            self.assertFalse(self.service.snapshot["accountOpen"])
            QTest.keyClick(window, Qt.Key_Escape)
            until(lambda: not dialog.property("visible"))
            self.service.structure_available = lambda season, mode: (season, mode) == ("s0", "nightmare")
            click("plazaLogin")
            until(lambda: item(window, "accountDialog").property("opened"))
            self.service.setAccountMode("注册")
            APP.processEvents()
            self.assertEqual(item(window, "accountHelpText").property("text"),
                "用户名 3–32 位英文小写、数字或下划线；密码 6–128 位。注册后请保存恢复码；确认保存后，本机不再显示。")
            accessible = QAccessible.queryAccessibleInterface(item(window, "accountRecoveryCode"))
            self.assertIsNotNone(accessible)
            self.assertEqual(accessible.text(QAccessible.Name), "账号恢复码")
            self.service.setAccountMode("找回密码")
            APP.processEvents()
            self.assertEqual(item(window, "accountHelpText").property("text"), "用账号恢复码重设密码。")
            self.service.setAccountMode("登录")
            APP.processEvents()
            click("accountIdentifier")
            type_text("alice")
            click("accountPassword")
            type_text("secret1")
            click("accountSubmit")
            until(lambda: not self.service.snapshot["busy"])
            self.assertEqual(self.service.snapshot["username"], "alice", self.service.snapshot)
            self.assertEqual(item(window, "accountPassword").property("text"), "")
            until(lambda: not item(window, "accountDialog").property("visible"))
            QTest.qWait(200)
            route_list = item(window, "plazaRouteList")
            click("plazaMine")
            until(lambda: scope.property("visible") and not self.service.snapshot["busy"])
            self.assertFalse(sort.property("visible"))
            click("plazaSquare")
            self.assertFalse(scope.property("visible"))
            self.assertIs(item(window, "plazaRouteList"), route_list)
            click("plazaSearch")
            type_text("sample")
            QTest.keyClick(window, Qt.Key_Return)
            until(lambda: not self.service.snapshot["busy"])
            self.assertEqual(self.service.snapshot["query"], "sample")
            click("plazaDownload_ver-2")
            until(lambda: not self.service.snapshot["busy"] and not self.galleries.busy)
            self.assertTrue(self.service.model.rows[0]["installed"], self.service.snapshot)
            requests = len(self.server.calls)
            until(lambda: inline.property("visible"))
            self.assertGreater(inline.property("paintedWidth"), 0)
            self.assertEqual(len(self.server.calls), requests)
            click("plazaDownload_ver-2")
            self.assertEqual(router.pages[-1], "custom")
            self.assertEqual(warnings, [])
        finally:
            window.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            APP.processEvents()

    def test_guest_card_loads_batch_rendered_cover_without_route_download(self):
        import hashlib
        from PIL import Image
        from render_plaza_covers import build_covers

        work = dict(id="ver-2", work_id="work-1", status="approved", content_kind="nightmare-routes",
                    modes=["nightmare"])
        snapshot = dict(works=[work, dict(work, id="missing", work_id="work-missing")], packages=[dict(
            version_id="ver-2", work_id="work-1", content_kind="nightmare-routes", archive="route.zip",
            package=dict(mode="nightmare", package_id="pkg-1", revision=2,
                         object_bytes=len(self.server.archive), manifest_bytes=self.server.manifest_bytes,
                         sha256=hashlib.sha256(self.server.archive).hexdigest()))])
        (self.root / "route.zip").write_bytes(self.server.archive)
        folder = self.root / "covers"
        result = build_covers(snapshot, self.root, folder, self.root / "maps", None)
        self.assertEqual([(row["version_id"], row["floor"]) for row in result["rendered"]], [("ver-2", "1")])
        self.assertEqual([row["version_id"] for row in result["missing"]], ["missing"])
        self.server.cover_urls = result["cover_urls"]["ver-2"]
        path = self.server.cover_urls["nightmare"]
        self.server.cover_objects[path] = (folder / path.lstrip("/")).read_bytes()
        with Image.open(folder / path.lstrip("/")) as cover:
            self.assertTrue(any(r > 205 and g < 155 and 80 < b < 165 for r, g, b in cover.convert("RGB").getdata()))

        engine = QQmlApplicationEngine()
        engine.addImageProvider("plazaroute", self.service.thumbnails)
        router = Router()
        for key, value in (("routePlazaService", self.service), ("settingsService", self.settings),
                           ("clientCoordinator", router)):
            engine.rootContext().setContextProperty(key, value)
        engine.loadData(b'''import QtQuick
import QtQuick.Controls.Basic
ApplicationWindow { visible: true; width: 1000; height: 720
ClientRoutePlaza { anchors.fill: parent; anchors.margins: 24 }
}''', QUrl.fromLocalFile(str(HERE / "plaza-cover-harness.qml")))
        self.assertTrue(engine.rootObjects())
        window = engine.rootObjects()[0]
        try:
            def public_cover_visible():
                cover = item(window, "plazaPublicCover_ver-2")
                return cover is not None and cover.property("visible")
            until(public_cover_visible)
            self.assertEqual(self.service.snapshot["username"], "")
            self.assertFalse(self.galleries.path.exists())
            self.assertIn(("GET", path, None), self.server.calls)
            self.assertTrue(all(method == "GET" and auth is None and "/download" not in url
                                for method, url, auth in self.server.calls), self.server.calls)
            self.server.cover_urls = {"nightmare": "https://other.invalid" + path}
            self.service.search("")
            until(lambda: not self.service.snapshot["busy"] and not public_cover_visible())
            self.assertEqual(self.service.model.rows[0]["coverUrl"], "")
        finally:
            window.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            APP.processEvents()

    def test_public_filters_preserve_scope_and_use_loaded_rows(self):
        from dataclasses import replace

        rows = route_plaza.list_routes()
        route = rows[0]
        self.service.listing = lambda _query: [route,
            replace(route, scenario="phosphorescence", mode="hard", version_id="s1"),
            replace(route, mode="hard")]
        self.service.setActive(True)
        until(lambda: not self.service.snapshot["busy"])
        model = self.service.model
        requests = len(self.server.calls)
        self.assertEqual(len(model.rows), 3)
        self.assertTrue(all(not row["thumbnailUrl"] for row in model.rows))
        self.assertIn("2 套", self.service.snapshot["message"])
        self.service.setPublicFilter("", "hard")
        self.assertEqual([row["key"] for row in model.rows], ["s1:season-s1-hard", "ver-2:classic-hard"])
        self.service.setPublicFilter("s1", "nightmare")
        self.assertEqual(model.rows, [])
        self.assertIn("没有符合条件", self.service.snapshot["message"])
        self.service.setPublicFilter("s1", "hard")
        self.assertEqual([row["scopeLabel"] for row in model.rows], ["磷光症 · 困难"])
        self.service.setPublicFilter("", "")
        self.assertEqual(len(model.rows), 3)
        self.assertEqual(len(self.server.calls), requests)
        self.assertEqual(self.galleries.scopeId, "legacy-nightmare")

    def test_preview_renders_route_without_import_and_revokes_stale_results(self):
        import base64
        import io
        from PIL import Image

        self.load()
        self.service.openPreview("ver-2")
        self.assertEqual(self.service.previewState["mapCount"], 2)
        self.assertNotIn("image", self.service.previewState)
        self.sign_in()
        self.service.loadPreview(False)
        until(lambda: not self.service.snapshot["busy"])
        state = self.service.previewState
        self.assertFalse(state["error"], state.get("message"))
        self.assertEqual(state["map"], "m")
        self.assertEqual(state["floor"], "1")
        with Image.open(io.BytesIO(base64.b64decode(state["image"].split(",", 1)[1]))) as image:
            self.assertEqual(image.size, (120, 90))
            self.assertIn((255, 107, 129, 255), list(image.getdata()))
        self.service.selectPreview("m", "2", True)
        until(lambda: not self.service.snapshot["busy"])
        self.assertEqual(self.service.previewState["floor"], "2")
        self.assertFalse(self.galleries.path.exists())
        self.galleries.refresh()
        self.assertNotIn("image", self.service.previewState)
        until(lambda: not self.galleries.busy)

        entered, release = threading.Event(), threading.Event()
        original = route_plaza.fetch_archive

        def hold(*args):
            entered.set()
            release.wait(5)
            return original(*args)

        with patch.object(route_plaza, "fetch_archive", side_effect=hold):
            self.service.loadPreview(False)
            try:
                self.assertTrue(entered.wait(2))
                self.service.closePreview()
            finally:
                release.set()
            until(lambda: not self.service.snapshot["busy"])
        self.assertEqual(self.service.previewState, {})
        self.assertFalse(self.galleries.path.exists())

        self.download()
        self.service.logout()
        until(lambda: not self.service.snapshot["busy"])
        self.service.openPreview("ver-2")
        self.assertTrue(self.service.previewState["local"])
        requests = len(self.server.calls)
        self.service.loadPreview(True)
        until(lambda: not self.service.snapshot["busy"])
        self.assertIn("image", self.service.previewState)
        self.assertEqual(len(self.server.calls), requests)

        thumbnail = self.service.model.rows[0]["thumbnailUrl"].rsplit("/", 1)[-1]
        self.assertGreater(self.service.thumbnails.requestImage(thumbnail, None, None).width(), 1)
        self.galleries.refresh()
        self.assertEqual(self.service.model.rows[0]["thumbnailUrl"], "")
        self.assertEqual(self.service.thumbnails.requestImage(thumbnail, None, None).width(), 1)
        until(lambda: not self.galleries.busy)
        self.assertNotEqual(self.service.model.rows[0]["thumbnailUrl"].rsplit("/", 1)[-1], thumbnail)
        self.assertEqual(len(self.server.calls), requests)

    def test_hard_download_uses_matching_structure_and_gallery_scope(self):
        from hashlib import sha256
        from uuid import UUID
        from scoped_route_library import ScopedRouteLibrary
        from test_scoped_routes import write_scoped_resources
        import route_submission

        resources = self.root / "_internal/assets/android-route-editor"
        write_scoped_resources(resources)
        library = ScopedRouteLibrary(resources, "classic-hard")
        mid = library.maps()[0][0]
        graph = library.graph(mid)
        points = [graph.pick("1", 5, 5), graph.pick("1", 11, 11)]
        maps = route_submission.prepare_maps(library, dict(id="local", maps={mid: dict(points=points)}))
        version, work = str(UUID(int=10)), str(UUID(int=11))
        record = dict(id=version, work_id=work, revision=1, content_kind="nightmare-routes", status="approved",
                      scenario=library.scope.scenario, packages=[], modes=["hard"], hard_map_count=1)
        package = route_submission.build_package(record, "local", maps, "困难测试路线", "alice", scope_id=library.scope.id)
        server, calls = self.server, []
        authorize = f"/v1/community/map-galleries/{version}/packages/hard/download"
        original = server.httpd.RequestHandlerClass

        class Handler(original):
            def do_GET(self):
                if self.path.startswith("/v1/community/map-galleries?"):
                    return self._reply(200, [record])
                if self.path == "/objects/hard.zip":
                    calls.append(self.path)
                    return self._reply(200, raw=package.archive, content="application/zip")
                return super().do_GET()

            def do_POST(self):
                if self.path == authorize:
                    calls.append(self.path)
                    if not self._authorized():
                        return self._reply(401, dict(detail="请先登录"))
                    return self._reply(200, dict(version_id=version, work_id=work, content_kind="nightmare-routes",
                        scenario=library.scope.scenario, download_url=server.url + "/objects/hard.zip", package=dict(
                            package_id=package.payload["package_id"], revision=package.payload["package_revision"],
                            mode="hard", manifest_bytes=package.payload["manifest_bytes"],
                            object_bytes=len(package.archive), sha256=sha256(package.archive).hexdigest())))
                return super().do_POST()

        server.httpd.RequestHandlerClass = Handler
        available = {("s0", "nightmare"), ("s1", "difficult")}
        self.service.structure_available = lambda season, mode: (season, mode) in available
        blocked = []
        self.service.downloadBlocked.connect(blocked.append)
        self.load()
        row = self.service.model.rows[0]
        self.assertIn("困难", row["scopeLabel"])
        self.service.downloadRoute(row["key"])
        self.assertEqual(len(blocked), 1)
        self.assertIn("灾厄之女 · 困难", blocked[0])
        self.assertEqual(calls, [])
        self.assertFalse(self.service.snapshot["accountOpen"])
        self.assertEqual(self.galleries.scopeId, "legacy-nightmare")

        available.add(("s0", "difficult"))
        self.service.downloadRoute(row["key"])
        self.assertTrue(self.service.snapshot["accountOpen"])
        self.service.submitAccount("alice", "", "", "", "secret1", "")
        until(lambda: not self.service.snapshot["busy"] and not self.galleries.busy)
        self.assertFalse(self.service.snapshot["error"], self.service.snapshot)
        self.assertEqual(calls, [authorize, "/objects/hard.zip"])
        self.assertEqual(self.galleries.scopeId, "classic-hard")
        self.assertTrue(self.service.model.rows[0]["installed"])
        downloaded = next(g for g in self.galleries.snapshot["galleries"] if g.get("source"))
        path = self.root / "route-galleries/classic-hard/galleries.json"
        self.assertTrue(path.exists())
        self.assertTrue(downloaded["readonly"])
        self.galleries.selectScope("legacy-nightmare")
        until(lambda: not self.galleries.busy)
        self.assertTrue(self.service.model.rows[0]["installed"])

    def test_short_route_card_keeps_actions_inside_the_cell(self):
        engine = QQmlApplicationEngine()
        engine.addImageProvider("plazaroute", self.service.thumbnails)
        router = Router()
        engine.rootContext().setContextProperty("routePlazaService", self.service)
        engine.rootContext().setContextProperty("clientCoordinator", router)
        engine.rootContext().setContextProperty("settingsService", self.settings)
        warnings = []
        engine.warnings.connect(lambda rows: warnings.extend(str(row) for row in rows))
        # 538×386 is the client content box at the 650×470 minimum window
        # (80px rail, 16px margins, 60px header, 24px bottom margin).
        engine.loadData(b'''import QtQuick
import QtQuick.Controls.Basic
ApplicationWindow { visible: true; width: 538; height: 386; font.family: "Microsoft YaHei UI"; font.pixelSize: 13
ClientRoutePlaza { anchors.fill: parent }
}''', QUrl.fromLocalFile(str(HERE / "plaza-card-fit.qml")))
        self.assertTrue(engine.rootObjects(), warnings)
        window = engine.rootObjects()[0]
        try:
            self.load()
            until(lambda: item(window, "plazaDownload_ver-2") is not None)
            routes = item(window, "plazaRouteList")
            self.assertTrue(routes.property("shortViewport"))
            button = item(window, "plazaDownload_ver-2")
            cell = button
            while cell.parentItem() is not None and cell.parentItem() is not routes:
                cell = cell.parentItem()
            bottom = button.mapToItem(cell, QPointF(0, button.height())).y()
            top = button.mapToItem(cell, QPointF(0, 0)).y()
            self.assertGreaterEqual(top, 0)
            self.assertLessEqual(bottom, cell.height() + 0.5)
            self.assertGreaterEqual(button.height(), 36)
            texts = []
            pending = list(button.childItems())
            while pending:
                node = pending.pop()
                if node.metaObject().className() == "QQuickText":
                    texts.append(node)
                pending.extend(node.childItems())
            self.assertTrue(texts)
            text = texts[0]
            pad = float(button.property("leftPadding")) + float(button.property("rightPadding"))
            self.assertGreaterEqual(button.width() + 1, text.implicitWidth() + pad)
            cancel = item(window, "plazaCancelDownload")
            cancel_text = []
            pending = list(cancel.childItems())
            while pending:
                node = pending.pop()
                if node.metaObject().className() == "QQuickText":
                    cancel_text.append(node)
                pending.extend(node.childItems())
            self.assertGreaterEqual(
                cancel.property("implicitWidth") + 1,
                cancel_text[0].implicitWidth() + float(cancel.property("leftPadding")) + float(cancel.property("rightPadding")))
            self.service._routes.clear()
            self.service._loaded = True
            self.service._error = True
            self.service._message = "路线广场加载失败：网络连接失败"
            self.service._refresh_rows()
            self.service.changed.emit()
            APP.processEvents()
            empty = item(window, "plazaEmpty")
            self.assertTrue(empty.property("visible"))
            self.assertIn("网络连接失败", empty.property("text"))
            self.assertEqual(empty.property("color").name(), "#b91c1c")
            self.service._error = False
            self.service._message = ""
            self.service.changed.emit()
            APP.processEvents()
            self.assertEqual(empty.property("text"), "暂无可显示的路线")
            self.assertEqual(empty.property("color").name(), "#526785")
            self.service.selectTab("mine")
            APP.processEvents()
            mine_empty = item(window, "plazaMineEmpty")
            self.assertEqual(mine_empty.property("text"), "登录后查看我的投稿")
            self.assertFalse(warnings)
        finally:
            window.close()
            engine.deleteLater()
            APP.processEvents()


class NavigationDownloadTests(unittest.TestCase):
    """Real worker/converter/gallery writer; synthetic grants and archive transport.

    No socket or account storage, so the new coordinate checks can also run in
    restricted Linux environments. Existing localhost HTTP tests stay intact.
    """
    load = PlazaTests.load
    download = PlazaTests.download

    def setUp(self):
        import hashlib
        from types import SimpleNamespace
        navigation = patch.object(route_plaza, "NAVIGATION_TEMPLATES", synthetic_navigation_catalog())
        navigation.start()
        self.addCleanup(navigation.stop)
        WORK_ROOT.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="qt-plaza-navigation-", dir=WORK_ROOT)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".qt-lab-owner").write_text("qt-quick-isolated-v1")
        write_package(self.root / "maps")
        path = self.root / "maps/manifest.json"
        data = json.loads(path.read_text())
        data["maps"][0]["templateId"] = "nightmare-layout-01"
        path.write_text(json.dumps(data))
        self.galleries = CustomGalleryService(self.root, library=CustomMapLibrary(self.root / "maps"),
                                              default_path=self.root / "none.json")
        self.addCleanup(self.galleries.shutdown)
        until(lambda: not self.galleries.busy and bool(self.galleries.snapshot["galleries"]))
        archive, length = package_bytes()
        self.server = SimpleNamespace(archive=archive, manifest_bytes=length)
        route = route_plaza.PlazaRoute("ver-2", "work-1", 2, "合成路线", "", "synthetic", 2, 0, "")
        def authorized(method, endpoint, body):
            self.assertEqual((method, endpoint, body),
                ("POST", "/v1/community/map-galleries/ver-2/packages/nightmare/download", dict(confirmed=True)))
            return dict(version_id=route.version_id, work_id=route.work_id, content_kind=route_plaza.CONTENT_KIND,
                download_url="https://fixture.oss-cn-hangzhou.aliyuncs.com/package.zip",
                package=dict(package_id="pkg-1", revision=2, object_bytes=len(self.server.archive),
                             manifest_bytes=self.server.manifest_bytes, sha256=hashlib.sha256(self.server.archive).hexdigest()))
        def fetch(url, length, digest):
            self.assertEqual(length, len(self.server.archive))
            self.assertEqual(digest, hashlib.sha256(self.server.archive).hexdigest())
            return self.server.archive
        transport = patch.object(route_plaza, "fetch_archive", side_effect=fetch)
        transport.start()
        self.addCleanup(transport.stop)
        account = SimpleNamespace(username="synthetic", persistent=False, pending_recovery_code="", identity_context="fixture", persistence_warning="",
                                  authorized=authorized, shutdown=lambda: None)
        self.service = RoutePlazaService(self.root, self.galleries, account=account, listing=lambda _: [route])
        self.addCleanup(self.service.shutdown)
        self.threads = []
        self.service.changed.connect(lambda: self.threads.append(threading.get_ident()))

    def test_current_and_compatible_signature_preserve_real_pc_road_targets(self):
        import io
        import zipfile
        self.load()
        gallery_id = None
        for signature in ("0" * 64, "1" * 64):
            with self.subTest(signature=signature):
                with zipfile.ZipFile(io.BytesIO(self.server.archive)) as bundle:
                    maps = json.loads(bundle.read("map-gallery.json"))["maps"]
                maps[0]["routePlan"]["navigationSignature"] = signature
                self.server.archive, self.server.manifest_bytes = package_bytes(maps=maps)
                gallery = self.download()
                if gallery_id is not None:
                    self.assertEqual(gallery["id"], gallery_id)
                gallery_id = gallery["id"]
                points = self.galleries.display_snapshot(gallery_id, "m")["points"]
                self.assertEqual([(p["floor"], p["kind"], p["x"], p["y"], p["color"], p.get("start", False))
                                  for p in points],
                    [("1", "room", 30., 30., "#FFD54F", False),
                     ("1", "via", 150., 30., "#FF6B81", False),
                     ("2", "via", 30., 30., "#FFD54F", True)])
                self.assertNotIn(route_plaza.NAVIGATION_UPDATE_MESSAGE, self.service.snapshot["message"])

    def test_missing_navigation_version_imports_only_with_registered_signature(self):
        import io
        import zipfile
        with zipfile.ZipFile(io.BytesIO(self.server.archive)) as bundle:
            maps = json.loads(bundle.read("map-gallery.json"))["maps"]
        del maps[0]["routePlan"]["navigationVersion"]
        self.server.archive, self.server.manifest_bytes = package_bytes(maps=maps)
        self.load()
        gallery = self.download()
        self.assertEqual(len(self.galleries.display_snapshot(gallery["id"], "m")["points"]), 3)
        self.assertIn("1 张旧路线缺少导航版本字段", self.service.snapshot["message"])
        self.assertNotIn(route_plaza.NAVIGATION_UPDATE_MESSAGE, self.service.snapshot["message"])

    def test_missing_signature_skips_map_and_keeps_saved_gallery(self):
        import io
        import zipfile
        with zipfile.ZipFile(io.BytesIO(self.server.archive)) as bundle:
            maps = json.loads(bundle.read("map-gallery.json"))["maps"]
        self.load()
        gallery = self.download()
        saved = self.galleries.path.read_bytes()
        for removed in (("navigationSignature",), ("navigationSignature", "navigationVersion")):
            with self.subTest(removed=removed):
                plan = dict(maps[0]["routePlan"])
                for key in removed:
                    del plan[key]
                self.server.archive, self.server.manifest_bytes = package_bytes(maps=[dict(routePlan=plan)])
                self.service.downloadRoute("ver-2")
                until(lambda: not self.service.snapshot["busy"] and not self.galleries.busy)
                self.assertTrue(self.service.snapshot["error"])
                self.assertIn(route_plaza.NAVIGATION_UPDATE_MESSAGE, self.service.snapshot["message"])
                self.assertNotIn("已按历史网格校验导入", self.service.snapshot["message"])
                self.assertEqual(self.galleries.path.read_bytes(), saved)
                self.assertEqual(len(self.galleries.display_snapshot(gallery["id"], "m")["points"]), 3)
        self.assertEqual(set(self.threads), {threading.get_ident()})

    def test_partial_download_distinguishes_version_missing_and_out_of_range(self):
        import io
        import zipfile
        with zipfile.ZipFile(io.BytesIO(self.server.archive)) as bundle:
            maps = json.loads(bundle.read("map-gallery.json"))["maps"]
        for fields in (dict(navigationSignature="f" * 64), dict(navigationVersion=2)):
            plan = dict(maps[0]["routePlan"], **fields)
            maps.append(dict(routePlan=plan))
        unsigned = dict(maps[0]["routePlan"])
        del unsigned["navigationSignature"]
        maps.append(dict(routePlan=unsigned))
        self.server.archive, self.server.manifest_bytes = package_bytes(maps=maps)
        self.load()
        gallery = self.download()
        message = self.service.snapshot["message"]
        self.assertIn("3 张图底图版本不符", message)
        self.assertIn("1 张图本软件没有", message)
        self.assertIn("1 个点超出网格范围", message)
        self.assertIn(route_plaza.NAVIGATION_UPDATE_MESSAGE, message)
        self.assertNotIn("不在道路上", message)
        points = self.galleries.display_snapshot(gallery["id"], "m")["points"]
        self.assertEqual(len(points), 3)
        self.assertEqual((points[1]["x"], points[1]["y"]), (150.0, 30.0))
        self.assertEqual(set(self.threads), {threading.get_ident()})

    def test_all_incompatible_download_keeps_saved_gallery(self):
        self.load()
        gallery = self.download()
        saved = self.galleries.path.read_bytes()
        plan = dict(templateId="nightmare-layout-01", navigationVersion=2, navigationSignature="0" * 64,
                    points=[dict(floor="1", cell=0, kind="via")])
        self.server.archive, self.server.manifest_bytes = package_bytes(maps=[dict(routePlan=plan)])
        self.service.downloadRoute("ver-2")
        until(lambda: not self.service.snapshot["busy"] and not self.galleries.busy)
        self.assertTrue(self.service.snapshot["error"])
        self.assertIn(route_plaza.NAVIGATION_UPDATE_MESSAGE, self.service.snapshot["message"])
        self.assertEqual(self.galleries.path.read_bytes(), saved)
        self.assertEqual(len(self.galleries.display_snapshot(gallery["id"], "m")["points"]), 3)



class PlazaCompositionTests(unittest.TestCase):
    def test_actual_client_navigation_screenshots_and_normal_close(self):
        import subprocess
        import sys
        run = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--composition"],
                             env=dict(os.environ), capture_output=True, text=True, timeout=40)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        result = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertTrue(result["closed"])
        self.assertTrue(result["inputGuard"])
        self.assertEqual(result["qmlErrors"], [])
        self.assertFalse(result["startupRequests"])


def composition(*, submitting=False):
    """Actual eight-window QtClient; native input/capture/resource engines are fixtures."""
    from client import QtClient
    from test_client_recapture_focus import RecaptureFocusTests
    from test_client_input import Native as InputNative
    import test_client_live_runtime as fixtures
    from client_theme import apply_light_theme
    from PySide6.QtGui import QFont

    fixture = RecaptureFocusTests("test_main_qml_click_returns_game_then_captures_via_real_guard")
    fixture.setUp()
    class Factories(dict):
        def set_custom_display(self, *args, **kwargs):
            pass
    providers = Factories(nightmare=lambda: fixtures.fixture_engine(), difficult=lambda: fixtures.fixture_engine("difficult"))
    client = None
    gate, entered = threading.Event(), threading.Event()
    if submitting:
        from test_route_submission import SubmissionServer, write_submission_resource
        server = SubmissionServer()
    else:
        server = FakeServer()
    try:
        WORK_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="qt-plaza-composition-", dir=WORK_ROOT) as directory, \
             patch.dict(os.environ, XINGTU_ACCOUNT_API_URL=server.url), \
             patch.object(route_plaza, "NAVIGATION_TEMPLATES", synthetic_navigation_catalog()):
            root = Path(directory)
            (root / ".qt-lab-owner").write_text("qt-quick-isolated-v1")
            library = root / "_internal/assets/custom-maps"
            if submitting:
                write_submission_resource(library)
            else:
                write_package(library)
            manifest = library / "manifest.json"
            data = json.loads(manifest.read_text())
            data["maps"][0]["templateId"] = "nightmare-layout-01"
            manifest.write_text(json.dumps(data))
            apply_light_theme(APP)
            APP.setFont(QFont("Noto Sans CJK SC", 10))
            with patch("client_input.NativeWindowAPI", return_value=InputNative()), \
                 patch("client_capture.ClientCaptureProvider", return_value=fixture.capture), \
                 patch("client_providers.build_engine_factories", return_value=providers):
                client = QtClient(APP, root, probe_output=root / "unused-probe", info_fetch=lambda *a, **k: {})
            until(lambda: not client.custom_galleries.busy and not client.session.busy and not client.resources.busy, 10)
            startup_requests = list(server.calls)
            def click(name):
                target = item(client.main, name)
                assert target is not None, name
                assert target.isEnabled(), name
                point = target.mapToScene(QPointF(target.width()/2, target.height()/2)).toPoint()
                QTest.mouseClick(client.main, Qt.LeftButton, Qt.NoModifier, point)
                APP.processEvents()
            def capture(name):
                evidence = os.environ.get("XINGTU_QT_PLAZA_EVIDENCE_DIR")
                if evidence:
                    folder = Path(evidence)
                    folder.mkdir(parents=True, exist_ok=True)
                    QTest.mouseMove(client.main, QPoint(client.main.width() - 20, client.main.height() - 20))
                    QTest.qWait(250)
                    pixels = client.main.grabWindow()
                    assert not pixels.isNull(), "offscreen capture missing"
                    assert pixels.save(str(folder / name))
            click("nav_plaza")
            until(lambda: client.route_plaza.snapshot["loaded"] and not client.route_plaza.snapshot["busy"])
            assert client.main.property("page") == "plaza"
            page = item(client.main, "routePlazaPage")
            click("nav_plaza")
            assert item(client.main, "routePlazaPage") is page
            # Real root wiring: the saved intent reaches display workers before
            # runtime presentation settings.
            assert not client.settings.persistedValues["routePointNumbers"]
            if submitting:
                assert client.settings.setValue("routePointNumbers", True)
                client.settings.saveFields(["routePointNumbers"])
            else:
                until(lambda: item(client.main, "plazaPreview_ver-2") is not None)
                click("plazaPreview_ver-2")
                until(lambda: item(client.main, "plazaPreviewDialog").property("opened"))
                click("routePointNumbersSwitch")
            until(lambda: not client.settings.busy and client.settings.persistedValues["routePointNumbers"])
            assert client.custom_display._point_numbers
            assert client.runtime._settings["routePointNumbers"]
            if submitting:
                assert client.settings.setValue("routePointNumbers", False)
                client.settings.saveFields(["routePointNumbers"])
            else:
                click("routePointNumbersSwitch")
                QTest.keyClick(client.main, Qt.Key_Escape)
                until(lambda: not item(client.main, "plazaPreviewDialog").property("visible"))
            until(lambda: not client.settings.busy and not client.settings.persistedValues["routePointNumbers"])
            assert not client.custom_display._point_numbers
            capture("qt-route-plaza.png")
            client.main.resize(650, 470)
            QTest.qWait(250)
            capture("qt-route-plaza-small.png")
            client.main.resize(1000, 720)
            QTest.qWait(250)
            click("plazaLogin")
            until(lambda: item(client.main, "accountDialog").property("opened"))
            capture("qt-account-login.png")
            click("accountIdentifier")
            guarded = client.coordinator.textEntryActive
            assert guarded, "account text field did not suspend game shortcuts"
            item(client.main, "accountIdentifier").setProperty("text", "alice")
            item(client.main, "accountPassword").setProperty("text", "secret1")
            click("accountSubmit")
            until(lambda: not client.route_plaza.snapshot["busy"])
            assert client.route_plaza.snapshot["username"] == "alice", client.route_plaza.snapshot
            until(lambda: not item(client.main, "accountDialog").property("visible"))
            QTest.qWait(250)
            if submitting:
                client.custom_galleries.createGallery("投稿测试")
                until(lambda: not client.custom_galleries.busy)
                client.custom_galleries.addPoint(45, 45)
                until(lambda: not client.custom_galleries.busy)
                saved = client.custom_galleries.path.read_bytes()
                click("plazaSubmit")
                until(lambda: item(client.main, "routeSubmissionDialog").property("opened"))
                QTest.qWait(100)
                click("submissionTitle")
                guarded = guarded and client.coordinator.textEntryActive
                assert guarded, "submission text field did not suspend game shortcuts"
                item(client.main, "submissionTitle").setProperty("text", "完整客户端投稿")
                capture("qt-route-submit.png")
                server.gate = "/object"
                server.release.clear()
                click("submissionSubmit")
                until(server.entered.is_set)
                client.coordinator.requestClose()
                APP.processEvents()
                assert not client.coordinator.closeReady, "submission was not drained"
                server.release.set()
                until(lambda: client.coordinator.closeReady, 10)
                assert client.custom_galleries.path.read_bytes() == saved, "upload changed the gallery"
                assert not any(call[1].endswith("/submit") for call in server.calls), "close submitted a late review"
                client.shutdown()
                client.engine.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
                print(json.dumps(dict(closed=client._closed, qmlErrors=list(client.warnings),
                                      inputGuard=guarded, startupRequests=startup_requests)))
                return
            click("plazaDownload_ver-2")
            structure_dialog = item(client.main, "plazaStructureRequired")
            until(lambda: structure_dialog.property("opened"))
            assert not any(call[1].endswith("/download") for call in server.calls)
            QTest.keyClick(client.main, Qt.Key_Escape)
            until(lambda: not structure_dialog.property("visible"))

            from original_qt_resource_fixtures import OriginalS0NightmareSourceFixture
            structure = OriginalS0NightmareSourceFixture(root / "structure-source", ids=["nightmare-01"])
            structure.export()
            client.resources.importArchive(QUrl.fromLocalFile(str(structure.output)).toString())
            until(lambda: client.resources.contextAvailable("s0", "nightmare") and not client.resources.busy
                  and not client.custom_galleries.busy, 10)
            original = route_plaza.fetch_archive
            def blocked(*args):
                entered.set()
                gate.wait(5)
                return original(*args)
            with patch.object(route_plaza, "fetch_archive", side_effect=blocked):
                click("plazaDownload_ver-2")
                assert entered.wait(2), "download did not start"
                client.coordinator.requestClose()
                APP.processEvents()
                assert not client.coordinator.closeReady, "writer was not drained"
                gate.set()
                until(lambda: client.coordinator.closeReady, 10)
            assert not client.custom_galleries.path.exists(), "late close-time download was imported"
            client.shutdown()
            client.engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            warnings = list(client.warnings)
            assert "tkinter" not in __import__("sys").modules, "Qt imported Tk"
            print(json.dumps(dict(closed=client._closed, qmlErrors=warnings,
                                  inputGuard=guarded, startupRequests=startup_requests)))
    finally:
        gate.set()
        if client is not None:
            client.shutdown()
        fixture.doCleanups()
        server.close()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


if __name__ == "__main__":
    import sys
    if "--composition" in sys.argv:
        composition()
    else:
        unittest.main()
