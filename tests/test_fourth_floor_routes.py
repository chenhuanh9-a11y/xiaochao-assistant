"""Synthetic cells and artwork only. No private grids or gallery files required."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "experiments/qt_quick")]

from account_service import AccountError
import custom_maps
from custom_maps import GalleryStore, RouteError
from fourth_floor_planner import FourthPlanner
import fourth_floor_routes as fourth
from imported_structure_route_library import ImportedStructureRouteLibrary
from route_length import summarize_route_length
from route_plaza import convert_manifest
from route_scopes import SCOPES
from route_submission import prepare_maps
from s1_android_route_registration import S1_CURRENT

MID = "107022"
SCOPE = SCOPES["season-s1-nightmare"]


@pytest.fixture
def library(tmp_path, monkeypatch):
    path = tmp_path / "test.png"
    path.write_bytes(b"fixture")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    mask = np.ones((40, 80), dtype=np.uint8)
    mask_hash = custom_maps.mask_sha256(mask)
    monkeypatch.setitem(fourth.FOURTH, MID, ((80, 40), "a" * 64, digest, mask_hash, "missing", "-"))
    target = ImportedStructureRouteLibrary(None, SCOPE, tmp_path)
    target._maps[MID] = dict(name="本地测试", floors={"-4": dict(size=(80, 40), path=path)})
    target.landmark_binding = lambda *_: dict(width=80, height=40, maskSha256=mask_hash)
    target.graph = lambda _: SimpleNamespace(_verified_android_planner=lambda: None)
    return target


def sample():
    nav, association = S1_CURRENT[MID][0]
    plan = dict(version=2, navigationVersion=1, templateId="season-s1-" + MID, sourceMapId=MID,
                navigationSignature=nav, floorAssociationSignature=association, scenario=SCOPE.scenario,
                difficulty=SCOPE.mode, editorFloor="b1", lineColor="#63CAFF", points=[], segments=[])
    ink = dict(mapId=MID, floor="b4", signature="a" * 64, width=80, height=40,
               strokes=[[[2, 2], [6, 2]], [[6, 6], [2, 6]]])
    return dict(mapEntryId="s1-map-" + MID, defaultFloor="b1", displayName="本地测试",
                floors=[], routePlan=plan, b4Drawing=ink, b4StrokeColors=["#ff7788", "#0099FF"])


def manifest(*rows):
    return dict(schemaVersion=4, routeCatalogId=SCOPE.id, mode=SCOPE.mode, scenario=SCOPE.scenario, maps=list(rows))


def test_b4_only_file_and_explicit_publication(library, tmp_path):
    entry = sample()
    maps, report = convert_manifest(library, manifest(entry))
    assert report["maps"] == 1 and maps[MID]["points"] == []
    rows = fourth.display_segments(library, MID, maps[MID])
    assert [x["color"] for x in rows] == entry["b4StrokeColors"]
    assert [x["points"] for x in rows] == entry["b4Drawing"]["strokes"]
    assert all(x["floor"] == "-4" and x["end"] == -1 for x in rows)
    gallery = dict(id="personal", maps=maps)
    with pytest.raises(AccountError):
        prepare_maps(library, gallery)
    with pytest.raises(AccountError):
        prepare_maps(library, dict(gallery, originWorkId="original"), include_fourth=True)
    assert prepare_maps(library, gallery, local_file=True) == [entry]
    assert prepare_maps(library, gallery, include_fourth=True) == [entry]
    entry["b4StrokeColors"][0] = "#FFFFFF"
    assert maps[MID]["b4StrokeColors"][0] == "#ff7788"

    path = tmp_path / "gallery.json"
    store = GalleryStore(path, scope=SCOPE)
    read_only = store.install_plaza("下载", maps, dict(workId="work", versionId="v1"))
    gid = store.create("副本", copy_from=read_only)
    assert store.export(gid)["originWorkId"] == "work"
    assert not store.set_route(read_only, MID, [], ink={})
    assert store.set_route(gid, MID, [dict(floor="-1", x=2, y=3, kind="via")])
    restored = GalleryStore(path, scope=SCOPE)
    assert restored.fourth_drawing(gid, MID) == fourth.attachment(maps[MID])
    assert restored.set_route(gid, MID, [])
    assert MID in restored.drawn_maps(gid)
    assert restored.set_route(gid, MID, [], ink={})
    assert MID not in restored.drawn_maps(gid)
    assert restored.fourth_drawing(read_only, MID)


@pytest.mark.parametrize("change", [
    lambda x: x.update(mapEntryId="s1-map-107023"),
    lambda x: x["b4Drawing"].update(mapId="107023"),
    lambda x: x["b4Drawing"].update(floor="b1"),
    lambda x: x["b4Drawing"].update(strokeColors=x["b4StrokeColors"]),
    lambda x: x["b4Drawing"].update(strokes=[[[True, 1], [3, 4]]]),
    lambda x: x["b4Drawing"].update(strokes=[[[2, 40], [3, 4]]]),
    lambda x: x["b4Drawing"].update(strokes=[[[2, 1]]]),
    lambda x: x["b4Drawing"].update(strokes=[[[2, 1], [3, 3]]] * 101),
    lambda x: x["b4Drawing"].update(strokes=[[[2, 1]] * 1025]),
    lambda x: x["b4Drawing"].update(strokes=[[[2, 1]] * 1000] * 41),
    lambda x: x.update(b4StrokeColors=["#333333"]),
    lambda x: x.update(b4StrokeColors=["#FF123456", "#006644"]),
    lambda x: x.pop("b4Drawing"),
    lambda x: x["routePlan"].update(segments=[{}]),
    lambda x: x["routePlan"].update(navigationVersion=True),
    lambda x: x["routePlan"].update(templateId="season-s1-107023"),
])
def test_reject_malformed_attachment(library, change):
    row = sample()
    change(row)
    with pytest.raises(RouteError):
        convert_manifest(library, manifest(row))


def test_mismatch_is_not_a_blank_route_or_an_identity_vote(library):
    row = sample()
    row["b4Drawing"]["signature"] = "b" * 64
    maps, report = convert_manifest(library, manifest(row))
    assert not maps and report["versionMismatchMaps"] == 1
    assert not fourth.matches(library, MID, row["b4Drawing"])
    with pytest.raises(RouteError):
        fourth.validate(SCOPES["season-s1-hard"], MID, row)
    mask = np.ones((40, 80), dtype=np.uint8)
    library.validate_reference(MID, "-4", mask)
    mask[0, 0] = 0
    with pytest.raises(RouteError):
        library.validate_reference(MID, "-4", mask)
    with pytest.raises(RouteError):
        library.validate_reference(MID, "-4", mask.T)
    library.floor(MID, "-4").image_path.write_bytes(b"changed")
    assert not fourth.matches(library, MID)
    with pytest.raises(RouteError):
        fourth.display_segments(library, MID, sample())


def test_retired_template_does_not_hide_unknown_or_other_mode(library):
    def removed(mid):
        return dict(mapEntryId="s1-map-" + mid, routePlan=dict(templateId="season-s1-" + mid, sourceMapId=mid))
    current, report = convert_manifest(library, manifest(sample(), removed("107018")))
    assert list(current) == [MID] and report["retiredMaps"] == report["missingMaps"] == 1
    _, report = convert_manifest(library, manifest(sample(), removed("106020"), removed("109999")))
    assert report.get("retiredMaps", 0) == 0 and report["missingMaps"] == 2
    with pytest.raises(RouteError):
        convert_manifest(library, manifest(sample(), sample()))


def test_omitting_lower_floor_breaks_path_without_modifying_gallery():
    points = [dict(floor=f, x=i, y=i) for i, f in enumerate(("-1", "-4", "-4", "-2"))]
    rows = {MID: dict(points=points, **fourth.attachment(sample()))}
    original = deepcopy(rows)
    assert fourth.publication_rows(rows, False) == {
        MID: dict(points=[points[0], dict(points[-1], start=True)])}
    assert fourth.publication_rows(rows, True) == rows == original


def test_cross_floor_badge_sums_spans_and_ignores_transfer():
    spans = [dict(floor="-3", end=1, points=[(0, 0), (0, 30)]),
             dict(floor="-4", end=1, points=[(800, 800), (840, 800)])]
    result = summarize_route_length(None, spans, ["-3", "-4"], {}, 100,
                                    points=[dict(floor="-3"), dict(floor="-4")])
    badge = result["pointSegments"][1]
    assert badge["crossFloor"] and badge["units"] == result["totalUnits"] == 70
    assert [f["units"] for f in badge["floors"]] == [30, 40]


def test_b4_grid_checks_labels_doors_and_stair_direction():
    qt = QCoreApplication.instance() or QCoreApplication([])
    assert qt
    grid = dict(width=16, height=4, step=4, cols=4, rows=1,
                edges=[1, 1, 5, 2, 4, 1], labels=[1, 2, 2, 2], rooms=[])
    data = dict(grid=grid, cart=None, doors=[[0, 1, 8, 2]], stairs=[[[14, 2], [6, 2], 3]])
    planner = FourthPlanner(SimpleNamespace(scope=SCOPE), MID, data)
    assert planner.pick(2, 2, room=0)["floor"] == "-4"
    with pytest.raises(RouteError):
        planner.pick(2, 2, room=1)
    with pytest.raises(RouteError):
        planner.pick(16, 2)
    assert planner.leg((2, 2), (14, 2))[0] == (2, 2)
    wrong = FourthPlanner(SimpleNamespace(scope=SCOPE), MID, dict(data, doors=[[0, 2, 8, 2]]))
    with pytest.raises(RouteError):
        wrong.leg((2, 2), (14, 2))
    stair = {"from": dict(floor="-4", x=14, y=2), "to": dict(floor="-3", x=6, y=2), "bidirectional": False}
    upper = SimpleNamespace(native=SimpleNamespace(stairs=[stair]), point=lambda p: p)
    assert len(list(planner.ports(upper, True))) == 1
    assert not list(planner.ports(upper, False))
    stair["to"]["x"] += 1
    assert not list(planner.ports(upper, True))


def test_store_write_failure_and_bad_drawing_keep_original(tmp_path, monkeypatch):
    path = tmp_path / "galleries.json"
    store = GalleryStore(path, scope=SCOPE)
    gid = store.create("本地")
    assert store.set_route(gid, MID, [], ink=sample())
    before = path.read_bytes()
    monkeypatch.setattr(custom_maps, "GALLERY_MAX_BYTES", 10)
    assert not store.set_route(gid, MID, [], ink={})
    assert store.fourth_drawing(gid, MID) == fourth.attachment(sample())
    assert path.read_bytes() == before
    broken = json.loads(before)
    broken["galleries"][0]["maps"][MID]["b4Drawing"]["width"] = False
    path.write_text(json.dumps(broken))
    bad = path.read_bytes()
    restored = GalleryStore(path, scope=SCOPE)
    assert restored.load_error
    with pytest.raises(OSError):
        restored.create("拒绝写入")
    assert path.read_bytes() == bad

def test_json_large_drawing_checks_plane_and_roundtrips(library, tmp_path):
    entry = sample()
    entry["b4Drawing"]["strokes"] = [[[p % 80, p % 40] for p in range(1000)] for _ in range(24)]
    entry.pop("b4StrokeColors")
    store = GalleryStore(tmp_path / "source.json", scope=SCOPE)
    gid = store.create("画线")
    assert store.set_route(gid, MID, [], ink=entry)
    exported = store.export(gid)
    data = custom_maps.encode_gallery(exported)
    assert len(data) <= custom_maps.GALLERY_MAX_BYTES
    copy = GalleryStore(tmp_path / "copy.json", scope=SCOPE)
    payload = json.loads(data)
    fourth.check_local_gallery(library, payload)
    new_id = copy.import_gallery(payload)
    assert copy.fourth_drawing(new_id, MID) == fourth.attachment(entry)
    payload["maps"][MID]["b4Drawing"]["signature"] = "f" * 64
    with pytest.raises(RouteError, match="结构底图"):
        fourth.check_local_gallery(library, payload)


def test_broken_sibling_scope_revokes_snapshot_without_rewriting_file(tmp_path):
    import threading
    from client_custom_gallery import CustomGalleryService
    from client_paths import RuntimePaths
    state = SimpleNamespace(_scope_id="legacy-nightmare", _scope_snapshots={},
                            _committed_lock=threading.RLock(), paths=RuntimePaths(tmp_path, False),
                            _build_library_for_scope=lambda *args: object())
    path = state.paths.settings_path.parent / "route-galleries" / SCOPE.id / "galleries.json"
    path.parent.mkdir(parents=True)
    item = dict(id="one", name="样例", maps={}, source=dict(workId="test", versionId="v1"))
    path.write_text(json.dumps(dict(schema=custom_maps.GALLERY_SCHEMA, routeCatalogId=SCOPE.id,
                                    scenario=SCOPE.scenario, mode=SCOPE.mode, galleries=[item])))
    CustomGalleryService._restore_scoped_snapshots(state)
    assert len(CustomGalleryService.plazaSources(state)) == 1
    path.write_bytes(b"{")
    CustomGalleryService._restore_scoped_snapshots(state)
    assert not CustomGalleryService.plazaSources(state)
    assert path.read_bytes() == b"{"


def test_share_checkbox_from_previous_gallery_snapshot_cannot_send_new_ink():
    from client_route_plaza import RoutePlazaService
    notes = []
    state = SimpleNamespace(_editor_open=True, _busy=False, _closing=False, _closed=False,
                            account=SimpleNamespace(username="local"), _submission=None,
                            galleries=SimpleNamespace(submissionChoices=lambda: [
                                dict(id="personal", hasFourth=True, generation=9)]),
                            _note=lambda text, error: notes.append(text))
    RoutePlazaService.submitGallery(state, "personal", "本地测试", "", True, 8)
    assert len(notes) == 1 and "重新确认" in notes[0]
    assert state._submission is None
