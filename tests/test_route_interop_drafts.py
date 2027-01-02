"""A saved personal route should open on a visible layer without moving an explicit floor choice."""
import json
import os
from pathlib import Path
import sys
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


def test_opening_personal_map_card_keeps_transit_layers_and_explicit_switches(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication.instance() or QGuiApplication([])
    paths = RuntimePaths(tmp_path, False)
    monkeypatch.setattr(module, "runtime_paths", lambda _: paths)
    pts = [dict(floor="2", x=x, y=5, kind="via", color="#63CAFF") for x in (10, 30)]
    maps = {key: dict(points=pts) for key in ("local", "transit")}
    doc = dict(schema=GALLERY_SCHEMA, galleries=[dict(id="draft", name="本地自绘", maps=maps)])
    path = paths.custom_galleries_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf8")
    before = path.read_bytes()
    asset = SimpleNamespace(image_path=tmp_path / "test.png", to_image=np.eye(3), image_size=(100, 80))
    floors = ("1", "2")

    def graph(mid):
        def plan(points):
            if not points:
                return []
            levels = floors if mid == "transit" else ("2",)
            return [dict(floor=f, points=[(10, 5), (30, 5)], color="#63CAFF", end=1) for f in levels]

        def lines(segments, floor):
            return [(s["points"], s["color"]) for s in segments if s["floor"] == floor]

        return SimpleNamespace(plan=plan, floor_lines=lines, floors=dict.fromkeys(floors, asset))

    library = SimpleNamespace(
        root=tmp_path, available=True, error="", graph=graph, floor_ids=floors, map_floors=lambda _: floors,
        maps=lambda: [(mid, mid) for mid in (*maps, "new")], name=str, has=lambda mid: mid in (*maps, "new"),
        floor=lambda mid, floor: asset,
    )
    service = module.CustomGalleryService(tmp_path, library=library, default_path=tmp_path / "none")
    monkeypatch.setattr(service, "_build_library_for_scope", lambda *args: library)
    monkeypatch.setattr(service, "_restore_scoped_snapshots", lambda: None)

    def wait():
        end = time.monotonic() + 10
        while time.monotonic() < end:
            app.processEvents()
            if service._store is not None and not service.busy:
                return service.snapshot
            time.sleep(0.005)
        pytest.fail(service.message)

    try:
        assert wait()["selectedGallery"] == "default"
        service.selectGallery("draft")
        assert wait()["selectedGallery"] == "draft"
        service.selectFloor("1")
        assert wait()["selectedFloor"] == "1"
        service.selectMap("local")
        loaded = wait()
        assert loaded["selectedFloor"] == "2" and loaded["lines"] and not loaded["readonly"]
        service.selectFloor("1")
        assert wait()["selectedFloor"] == "1" and not service.snapshot["lines"]
        service.selectMap("local")
        assert wait()["selectedFloor"] == "1"  # in-editor map selector
        service.browseGalleries()
        service.selectMap("transit")
        assert wait()["selectedFloor"] == "1" and service.snapshot["lines"]
        service.browseGalleries()
        service.selectMap("new")
        assert wait()["selectedFloor"] == "1" and not service.snapshot["points"]
        service.browseGalleries()
        service.selectMap("local")
        assert wait()["selectedFloor"] == "2" and service.snapshot["lines"]
        assert path.read_bytes() == before
    finally:
        service.shutdown()
        app.processEvents()


@pytest.mark.parametrize(
    "current, floors, target_floors, transit, expected",
    [
        ("-1", ["-1", "-2", "-3", "-4"], ["-4", "-4"], False, "-4"),
        ("B1", ["B1", "1", "2"], ["1", "2"], False, "1"),
        ("-2", ["-1", "-2", "-3"], ["-3", "-1"], True, "-2"),
        ("-1", ["-1", "-2", "-3"], ["-3", "-1"], False, "-1"),
        ("1", ["1", "2"], ["retired", "2"], False, "2"),
        ("1", ["1", "2"], ["retired"], False, "1"),
        ("2", ["1", "2"], [], False, "2"),
        ("-1", ["-1", "-2"], ["-2"], False, "-2"),
    ],
)
def test_personal_opening_floor(current, floors, target_floors, transit, expected):
    points = [dict(floor=f) for f in target_floors]
    lines = [([(1, 2), (3, 4)], "#63CAFF")] if transit else []
    graph = SimpleNamespace(floor_lines=lambda legs, floor: lines)
    assert module._draft_opening_floor(current, floors, points, [{}], graph) == expected
