from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
from PySide6.QtCore import QCoreApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from android_native_route_planner import s1_floor_registration
from imported_structure_route_library import ImportedStructureRouteLibrary
from route_scopes import SCOPES
from scoped_route_library import ScopedRouteGraph
from s1_android_route_registration import S1_CURRENT
from custom_maps import RouteError

@pytest.fixture(scope="module")
def qt():
    return QCoreApplication.instance() or QCoreApplication([])

def test_current_signature_accepts_verified_map_but_not_unknown_mask(tmp_path):
    library = ImportedStructureRouteLibrary(None, SCOPES["season-s1-hard"], tmp_path)
    mid, floor = "106001", "-1"
    pair, floors = S1_CURRENT[mid]
    grid, mask, matrix = floors[floor]
    library._maps[mid] = {"floors": {floor: {"size": (1200, 1700)}}}
    library.landmark_binding = lambda *_: {"maskSha256": mask, "width": 1200, "height": 1700}
    assert s1_floor_registration(library, mid, floor) == (grid, matrix)
    plan = {"navigationSignature": pair[0], "floorAssociationSignature": pair[1]}
    assert library._route_coordinates(mid, f"season-s1-{mid}", plan, [{"floor": "b1"}]) == ("cell", {floor: (grid, matrix)})
    library.landmark_binding = lambda *_: {"maskSha256": "0"*64, "width": 1200, "height": 1700}
    with pytest.raises(RouteError):
        library._route_coordinates(mid, f"season-s1-{mid}", plan, [{"floor": "b1"}])
    with pytest.raises(RouteError):
        library._route_coordinates(mid, f"season-s1-{mid}", dict(plan, floorAssociationSignature="f"*64), [{"floor": "b1"}])

def test_android_draft_keeps_good_legs_and_caches_direction(qt):
    # Two separate horizontal corridors, each with two mutually-linked cells.
    raw = {"version": 1, "width": 20, "height": 8, "step": 4, "cols": 5, "rows": 2,
           "edges": [1, 1, 4, 1, 0, 1, 1, 1, 4, 1, 0, 5],
           "labels": [0, 10], "rooms": []}
    row = {"id": "1", "width": 20, "height": 8, "navigation": "test-nav", "entrances": []}
    template = {"id": "test", "floors": [row, dict(row, id="2")], "stairs": [], "navigationSignature": "0"*64}
    lib = SimpleNamespace(scope=SCOPES["classic-hard"], max_points=512, _templates={"test": template})
    graph = ScopedRouteGraph(lib, "test", navigation_loader=lambda _: raw)
    route = [{"floor": "1", "x": (cell+.5)*4, "y": 2, "kind": "via", "room": None, "color": "#123456"}
             for cell in (0, 1, 3, 4)]
    segments, gaps = graph.draft_plan(route)
    assert [segment["end"] for segment in segments] == [1, 3]
    assert [idx for idx, _ in gaps] == [2]
    length = len(graph._draft_legs)
    # Recoloring and redraw reuse the same directed cells and keep the gap.
    route[1]["color"] = "#654321"
    segments, gaps2 = graph.draft_plan(route)
    assert gaps == gaps2 and len(graph._draft_legs) == length
    assert segments[0]["color"] == "#654321"
    segments, gaps = graph.draft_plan(route[::-1])
    assert len(graph._draft_legs) == 2 * length

def test_android_model_resource_hashes_are_locked():
    import hashlib
    from android_planner_resource_lock import MODEL_SHA256, DRAFT_SHA256, PLANNER_RESOURCES
    from scoped_route_library import MODEL_FILE, DRAFT_FILE
    assert hashlib.sha256(MODEL_FILE.read_bytes()).hexdigest() == MODEL_SHA256
    assert hashlib.sha256(DRAFT_FILE.read_bytes()).hexdigest() == DRAFT_SHA256
    assert len(PLANNER_RESOURCES) == 112
