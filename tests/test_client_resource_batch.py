"""Qt batch operations using small real archives and a private resource catalog."""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import zipfile

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtGui import QGuiApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "experiments/qt_quick"), str(ROOT / "app")]
from client_imported_resources import ImportedResourceService
from client_live_runtime import LiveRuntime
from client_paths import RuntimePaths
from client_session import SessionService
from imported_resource_catalog import ResourceResolver
import client_imported_activation
import imported_author_display
import imported_original_base


def package(path, package_id, components, dependency=None, *, version="v1"):
    manifest = dict(schema="xingtu-resource-package", formatVersion=1, packageId=package_id,
                    resourceVersion=version, clientCompatibility=dict(resourceProtocol=1, requiredCapabilities=[]),
                    components=[], files=[])
    with zipfile.ZipFile(path, "w") as archive:
        for kind, document in components.items():
            raw = json.dumps(document).encode()
            manifest["components"].append(dict(componentId=kind, type=kind, schemaVersion=1,
                contexts=[dict(season="s0", mode="nightmare")], entrypoint="index.json",
                dependencies={"base": dependency} if dependency else {}))
            manifest["files"].append(dict(componentId=kind, path="index.json", bytes=len(raw),
                                          sha256=hashlib.sha256(raw).hexdigest()))
            archive.writestr(f"data/{kind}/index.json", raw)
        raw = json.dumps(manifest).encode()
        archive.writestr("manifest.json", raw)
    return hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("cancel", [False, True])
def test_batch_dependencies_failure_and_cancel(tmp_path, monkeypatch, cancel):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])
    paths = RuntimePaths(tmp_path, False)
    resolver = ResourceResolver(paths.imported_resource_root)
    runtime = LiveRuntime(engine_factories={}, evidence_kind="synthetic")
    session = SessionService(runtime)
    service = ImportedResourceService(resolver, paths=paths)
    service.setLeaseProvider(session)
    # Only the game asset semantic decoder is substituted. The Qt queue,
    # dependency admission, idle lease, ZIP verification and catalog writes run.
    monkeypatch.setattr(client_imported_activation._SelectionValidator, "__call__", lambda self, doc: None)
    base = tmp_path / "base.xingtu-base"
    sha = package(base, "fixture-base", {"recognition-base": {"schema": imported_original_base.SCHEMA},
                                        "controls-profile": {}})
    route = tmp_path / "author.xingtu-route"
    package(route, "fixture-author", {"display": dict(schema=imported_author_display.SCHEMA,
            season="s0", mode="nightmare", profileId="author-fixture")}, dict(packageId="fixture-base",
            resourceVersion="v1", componentId="recognition-base", manifestSha256=sha))
    broken = tmp_path / "bad.xingtu-route"
    broken.write_bytes(b"corrupt")
    completed, inventories, changes, progress = [], [], [], []
    service.importCompleted.connect(lambda title, message: completed.append(message))
    service.inventoryChanged.connect(lambda: inventories.append(service.packageRows))
    service.resourcesChanged.connect(lambda: changes.append(True))
    def changed():
        progress.append(service.message)
        if cancel and "第 2 / 3" in service.message and service.canCancel:
            service.cancel()
    service.changed.connect(changed)
    try:
        assert service.importArchives([QUrl.fromLocalFile(str(p)) for p in (broken, route, base)])
        deadline = time.monotonic() + 12
        while not completed and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.002)
        assert len(completed) == 1, service.message
        assert len(inventories) == len(changes) == 1
        assert "s0:nightmare" in service.availableContexts
        assert len(resolver.snapshot().displays) == (0 if cancel else 1)
        if cancel:
            assert "已导入 1 个" in completed[0] and "剩余 1 个未处理" in completed[0]
            assert not any("第 3 / 3" in p for p in progress)
        else:
            assert "已导入 2 个资源包，失败 1 个" in completed[0]
            assert "bad.xingtu-route" in completed[0] and "resource-archive-directory-format" in completed[0]
            assert "第 1 / 3" in progress[0] and any("第 3 / 3" in p for p in progress)
    finally:
        service.shutdown()
        service.pool.waitForDone()
        session.shutdown()
        runtime.shutdown()
