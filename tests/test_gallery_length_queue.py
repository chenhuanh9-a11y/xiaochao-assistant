"""The large-gallery picker remains usable while background route lengths arrive."""
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtGui import QGuiApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "experiments/qt_quick"), str(ROOT / "app")]
import client_custom_gallery as module
from client_paths import RuntimePaths
from custom_maps import GALLERY_SCHEMA


@pytest.mark.parametrize("single_download", [False, True])
def test_queued_card_lengths_do_not_block_use_or_change_a_later_selection(tmp_path, monkeypatch, single_download):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])
    paths = RuntimePaths(tmp_path, False)
    monkeypatch.setattr(module, "runtime_paths", lambda _: paths)
    first = threading.Event()
    release = threading.Event()
    solves = []
    points = [dict(floor="1", x=x, y=1, kind="via", color="#63CAFF") for x in (1, 21)]
    maps = {key: dict(points=points) for key in ("a", "b", "c")}
    gallery = dict(id="large", name="多张路线", maps=maps)
    if single_download:
        maps = {"a": maps["a"]}
        gallery.update(name="下载单图", maps=maps, source=dict(workId="work", versionId="version", revision=1))
    doc = dict(schema=GALLERY_SCHEMA, galleries=[gallery])
    paths.custom_galleries_path.parent.mkdir(parents=True, exist_ok=True)
    paths.custom_galleries_path.write_text(json.dumps(doc), encoding="utf8")
    saved = paths.custom_galleries_path.read_bytes()
    asset = SimpleNamespace(image_path=tmp_path / "preview.png", to_image=np.eye(3), image_size=(100, 80))

    def graph(mid):
        def plan(pts):
            if not pts:
                return []
            solves.append((mid, threading.get_ident()))
            if mid == "a":
                first.set()
                release.wait(timeout=1)
            return [dict(floor="1", end=1, points=[(1, 1), (21, 1)])]

        return SimpleNamespace(plan=plan, floors={"1": asset}, floor_lines=lambda *args: [],
                               plan_warning="中断" if mid == "b" else "")

    library = SimpleNamespace(
        root=tmp_path, available=True, error="", floor_ids=("1",), graph=graph,
        maps=lambda: [(mid, mid) for mid in (*maps, "empty")], name=str, map_floors=lambda _: ["1"],
        floor=lambda mid, floor: asset,
    )
    service = module.CustomGalleryService(tmp_path, library=library, default_path=tmp_path / "none")
    monkeypatch.setattr(service, "_build_library_for_scope", lambda *args: library)
    monkeypatch.setattr(service, "_restore_scoped_snapshots", lambda: None)

    def wait_for(condition):
        until = time.monotonic() + 8
        while not condition() and time.monotonic() < until:
            app.processEvents()
            time.sleep(0.005)  # Let Python workers run even with a busy event loop.
        assert condition(), service.message

    def selected(key):
        return not service.busy and service.snapshot["selectedGallery"] == key

    try:
        wait_for(lambda: service._store is not None and selected("default"))
        assert not solves, "Hidden comparisons must wait until the map editor is visible"
        service.selectGallery("large")
        wait_for(lambda: selected("large"))
        rows = [r for r in service.snapshot["maps"] if r["drawn"]]
        assert len(rows) == len(maps) and all(r.get("routeLengthPending") for r in rows)
        assert all("0 格" not in r["routeLengthText"] for r in rows)
        wait_for(first.is_set)
        assert not service.busy
        applied = []
        service.setUseHandler(lambda key: applied.append(key) or dict(success=True, applied=True))
        service.useGallery()
        assert applied == ["large"]
        service.selectGallery("default")
        release.set()
        wait_for(lambda: selected("default"))
        assert not any(r["drawn"] for r in service.snapshot["maps"])
        service.selectGallery("large")
        wait_for(lambda: selected("large") and not any(
            row.get("routeLengthPending") for row in service.snapshot["maps"]
        ))
        cards = {r["id"]: r for r in service.snapshot["maps"] if r["drawn"]}
        assert cards["a"]["routeLengthText"] == "20.0 格"
        if not single_download:
            assert cards["c"]["routeLengthText"] == "20.0 格"
            assert cards["b"]["routeLengthError"]
        assert [m for m, _ in solves] == list(maps)
        assert all(tid != threading.get_ident() for _, tid in solves)
        assert paths.custom_galleries_path.read_bytes() == saved
    finally:
        release.set()
        service.shutdown()
        app.processEvents()
