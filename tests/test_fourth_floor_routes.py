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


def test_b4_only_is_included_in_the_selected_gallery(library, tmp_path):
    entry = sample()
    maps, report = convert_manifest(library, manifest(entry))
    assert report["maps"] == 1 and maps[MID]["points"] == []
    rows = fourth.display_segments(library, MID, maps[MID])
    assert [x["color"] for x in rows] == entry["b4StrokeColors"]
    assert [x["points"] for x in rows] == entry["b4Drawing"]["strokes"]
    assert all(x["floor"] == "-4" and x["end"] == -1 for x in rows)
    gallery = dict(id="personal", maps=maps)
    assert prepare_maps(library, gallery) == [entry]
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


def test_mixed_plan_keeps_ink_and_separate_visits_without_modifying_gallery(library):
    entry = sample()
    nav, association = S1_CURRENT[MID][0]
    points = [dict(floor=f, x=i, y=i) for i, f in enumerate(("-1", "-4", "-4", "-2"))]
    points[1]["start"] = points[3]["start"] = True
    row = dict(points=points, **fourth.attachment(entry))
    gallery = dict(id="personal", maps={MID: row})
    original = deepcopy(gallery)

    def document(upper):
        assert upper == [points[0], points[3]]
        return dict(navigationSignature=nav, floorAssociationSignature=association,
                    sourceMapId=MID, templateId="season-s1-" + MID, segments=[],
                    points=[dict(floor="b1"), dict(floor="b2", start=True)])

    graph = SimpleNamespace(fourth=lambda: True, _verified_android_planner=lambda: True,
                            document=document, plan_warning="",
                            plan=lambda p: [dict(floor="-4", end=2, points=[[1, 1], [2, 2]], color="#339966")])
    library.graph = lambda _: graph
    result, = prepare_maps(library, gallery)
    assert result["b4Drawing"]["strokes"] == entry["b4Drawing"]["strokes"] + [[[1, 1], [2, 2]]]
    assert result["b4StrokeColors"] == entry["b4StrokeColors"] + ["#339966"]
    assert not result["routePlan"]["segments"] and result["routePlan"]["points"][1]["start"]
    assert gallery == original


@pytest.mark.parametrize("failure", ["unregistered", "absent", "wrong-scope", "bad-art",
                                     "orphan-color", "no-grid", "size", "cancel"])
def test_incomplete_gallery_is_not_partially_submitted(library, failure, monkeypatch):
    gallery = dict(id="personal", maps={MID: dict(points=[], **fourth.attachment(sample()))})
    if failure in ("unregistered", "absent"):
        mid = "107001" if failure == "unregistered" else "109999"
        if failure == "unregistered":
            library._maps[mid] = library._maps[MID]
        gallery["maps"][mid] = dict(points=[dict(floor="-4", x=1, y=2)])
    elif failure == "wrong-scope":
        library.scope = SCOPES["season-s1-hard"]
    elif failure == "bad-art":
        library.floor(MID, "-4").image_path.write_bytes(b"changed")
    elif failure == "orphan-color":
        del gallery["maps"][MID]["b4Drawing"]
    elif failure == "no-grid":
        library.graph = lambda _: SimpleNamespace(fourth=lambda: None)
        gallery["maps"][MID]["points"] = [dict(floor="-4", x=2, y=2)]
    elif failure == "size":
        monkeypatch.setattr(fourth, "LIMIT", 32)
    before = deepcopy(gallery)
    with pytest.raises(RouteError, match="已停止" if failure == "cancel" else "B4"):
        prepare_maps(library, gallery, cancelled=lambda: failure == "cancel")
    assert gallery == before


def test_total_limit_is_for_the_whole_selected_gallery(library, monkeypatch):
    other = "107023"
    library._maps[other] = library._maps[MID]
    monkeypatch.setitem(fourth.FOURTH, other, fourth.FOURTH[MID])
    rows = {}
    for mid in (MID, other):
        drawing = dict(sample()["b4Drawing"], mapId=mid, strokes=[[[24, 12]] * 1000] * 40)
        rows[mid] = dict(points=[], b4Drawing=drawing)
        assert len(prepare_maps(library, dict(id="local", maps={mid: rows[mid]}))) == 1
    with pytest.raises(RouteError, match="512 KiB"):
        prepare_maps(library, dict(id="local", maps=rows))


def test_retry_after_interruption_reuses_the_complete_b4_package(library, monkeypatch):
    import io
    import uuid
    import zipfile
    import route_submission as submission

    calls, payloads = [], []
    draft = dict(id=str(uuid.uuid4()), work_id=str(uuid.uuid4()), revision=1, packages=[],
                 status="draft", content_kind=submission.CONTENT_KIND, scenario=SCOPE.scenario)

    def local_request(method, path, body):
        calls.append((method, path))
        if path.endswith("/upload-sessions"):
            payloads.append(body.copy())
            if len(payloads) == 1:
                raise AccountError("本地中断")
            return dict(body, gallery_version_id=draft["id"], id=str(uuid.uuid4()), status="completed")
        if path.endswith("/submit"):
            assert body == {"confirmed": True}
            return dict(draft, status="pending")
        return draft

    monkeypatch.setattr(submission, "upload_object", lambda *a, **kw: pytest.fail("unexpected upload"))
    gallery = dict(id="personal", maps={MID: dict(points=[], **fourth.attachment(sample()))})
    attempt = submission.Submission(gallery["id"], prepare_maps(library, gallery), "本地测试", "", scope_id=SCOPE.id)
    account = SimpleNamespace(username="local", authorized=local_request)
    with pytest.raises(AccountError, match="本地中断"):
        attempt.run(account)
    package = attempt.package
    assert attempt.run(account)["status"] == "pending"
    assert attempt.package is package and payloads[0] == payloads[1]
    assert calls.count(("POST", submission.BASE)) == 1
    with zipfile.ZipFile(io.BytesIO(package.archive)) as archive:
        assert archive.namelist() == [submission.MANIFEST_NAME]
        assert json.loads(archive.read(submission.MANIFEST_NAME))["maps"] == [sample()]


def test_missing_editor_cannot_silently_publish_just_the_upper_route():
    from scoped_route_library import ScopedRouteLibrary
    row = dict(points=[dict(floor="-4", x=1, y=2)])
    other = dict(points=[], **fourth.attachment(sample()))
    for data in (row, other):
        gallery = dict(id="personal", maps={MID: data})
        with pytest.raises(RouteError, match="B4"):
            ScopedRouteLibrary.package_maps(SimpleNamespace(scope=SCOPE), gallery)
        with pytest.raises(AccountError, match="B4"):
            prepare_maps(SimpleNamespace(scope=SCOPE), gallery)


@pytest.mark.parametrize("flags", [{"source": {"workId": "source"}}, {"readonly": True},
                                   {"originWorkId": "copied"}, {"id": "default"}])
def test_fourth_saves_never_bypass_gallery_ownership(library, flags):
    gallery = dict(id="personal", maps={MID: fourth.attachment(sample())})
    gallery.update(flags)
    with pytest.raises(AccountError, match="可编辑图库"):
        prepare_maps(library, gallery)


@pytest.mark.parametrize("invalid", ["truncated", "malformed"])
def test_loading_must_not_drop_saved_visits_in_a_fourth_route(tmp_path, invalid):
    path = tmp_path / "gallery.json"
    points = [dict(floor="-1", x=i, y=2) for i in range(128 if invalid == "truncated" else 2)]
    points.append(dict(floor="-4", x=4, y=2 if invalid == "truncated" else "invalid"))
    gallery = dict(id="personal", name="本地", maps={MID: dict(points=points)})
    raw = json.dumps(dict(schema=custom_maps.GALLERY_SCHEMA, routeCatalogId=SCOPE.id, galleries=[gallery])).encode()
    path.write_bytes(raw)
    store = GalleryStore(path, scope=SCOPE)
    assert "B4" in store.load_error
    assert path.read_bytes() == raw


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


def test_only_registered_b4_taps_use_android_image_rounding():
    from client_custom_gallery import CustomGalleryService

    saved = []
    planner = SimpleNamespace(cart={"room": 8, "target": [30, 10]})
    planner.pick = lambda x, y, room: dict(floor="-4", x=x, y=y, room=room)
    graph = SimpleNamespace(
        uses_android_editing=lambda f: True,
        fourth=lambda: planner,
        pick=lambda f, x, y, **kw: dict(floor=f, x=x, y=y),
    )
    asset = SimpleNamespace(image_size=(40, 20), to_native=np.diag([2, 2, 1]))
    service = SimpleNamespace(
        _map=MID, _gallery="test", _floor="-4", _color="#FFD54F", _line_width="normal", _start=False,
        library=SimpleNamespace(floor=lambda *_: asset, graph=lambda _: graph),
        _store=SimpleNamespace(route=lambda *_: []), _edit=saved.extend,
        _run=lambda edit, *args, **kw: edit(),
    )

    def tap(x, y, **options):
        CustomGalleryService._add_point(service, x, y, 1, **options)
        return saved[-1]["x"], saved[-1]["y"]

    assert tap(2.5, 7.56) == (6, 16)
    assert tap(2.49, 7.49) == (4, 14)
    assert tap(39.9, 19.9) == (78, 38)
    with pytest.raises(RouteError):
        tap(-0.25, 10)
    assert len(saved) == 3
    assert tap(0, 0, minecart=True) == (30, 10) and saved[-1]["room"] == 8
    service._floor = "-3"
    assert tap(2.5, 7.56) == (5, 15.12)
    service._floor = "-4"
    graph.uses_android_editing = lambda f: False
    graph.plan = lambda points: []
    assert tap(2.5, 7.56) == (5, 15.12)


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


def test_submission_checks_current_generation_inside_snapshot_for_every_gallery():
    import threading
    from client_custom_gallery import CustomGalleryService
    state = SimpleNamespace(_committed_lock=threading.RLock(), _resource_generation=2, _committed_generation=9,
                            _committed_library=object(), _closed=False, _busy=False, _pending=False,
                            _data_error="", _refresh_pending=False, _committed={"personal": dict(id="personal", maps={})},
                            submissionChoices=lambda: [dict(id="personal", generation=9)])
    with pytest.raises(ValueError, match="图库已变化"):
        CustomGalleryService.submissionSnapshot(state, "personal", 8)
    with pytest.raises(ValueError, match="可编辑"):
        CustomGalleryService.submissionSnapshot(state, "other", 9)
    lib, generation, gallery = CustomGalleryService.submissionSnapshot(state, "personal", 9)
    assert lib is state._committed_library and generation == 2
    assert gallery == state._committed["personal"] and gallery is not state._committed["personal"]


def test_changed_gallery_during_local_packaging_stops_before_draft(monkeypatch):
    import route_submission
    from client_route_plaza import RoutePlazaService
    captured, sent, notes = [], [], []
    owner = ("local", 1)
    context = (object(), 3, dict(id="personal", maps={}))
    current = iter([True, False])
    gallery = SimpleNamespace(submissionSnapshot=lambda gid, generation: context,
                              submissionContextCurrent=lambda _: True,
                              submissionDiskCurrent=lambda _: next(current))
    state = SimpleNamespace(_editor_open=True, _busy=False, _closing=False, _closed=False,
                            _submission=None, _editor_generation=2, _editor_version="", _scope_id=SCOPE.id,
                            _request=(1,), account=SimpleNamespace(username="local", identity_context=owner),
                            _job=SimpleNamespace(signals=SimpleNamespace(progress=SimpleNamespace(emit=lambda *_: None))),
                            galleries=gallery, _run=lambda name, job: captured.append(job), _note=lambda *a: notes.append(a))
    monkeypatch.setattr(route_submission, "prepare_maps", lambda *a, **kw: [sample()])
    monkeypatch.setattr(route_submission.Submission, "run", lambda *a, **kw: sent.append(True))
    RoutePlazaService.submitGallery(state, "personal", "本地测试", "", 9)
    with pytest.raises(AccountError, match="图库"):
        captured[0]()
    assert not sent and state._submission.maps is None
