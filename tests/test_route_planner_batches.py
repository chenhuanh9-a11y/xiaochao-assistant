"""Compare batched routes with the locked Android JS in a single pass."""
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtQml import QJSEngine

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from custom_maps import RouteError
from route_scopes import SCOPES
from scoped_route_library import ScopedRouteGraph, UI_FLOORS


@pytest.fixture(scope="module", autouse=True)
def qt():
    return QCoreApplication.instance() or QCoreApplication([])


def make_graph(scope, cells):
    # Two separate horizontal pairs per floor. Only the first pair has a stair.
    floors = {"classic-hard": ["1", "2"], "legacy-nightmare": ["minus-1", "1", "2"]}.get(scope, ["b1", "b2", "b3"])
    raw = {"version": 1, "width": 20, "height": 8, "step": 4, "cols": 5, "rows": 2,
           "edges": [1, 1, 4, 1, 0, 1, 1, 1, 4, 1, 0, 5], "labels": [0, 10], "rooms": []}
    links = [{"verified": True, "kind": "stairs", "cost": 3.5, "bidirectional": True,
              "from": {"floor": a, "cell": 1}, "to": {"floor": b, "cell": 1}}
             for a, b in zip(floors, floors[1:])]
    template = {"id": "test", "stairsVerified": True, "stairs": links,
                "floors": [{"id": f, "width": 20, "height": 8, "navigation": f, "entrances": []} for f in floors],
                "navigationSignature": "0" * 64, "artworkSignature": "1" * 64}
    lib = SimpleNamespace(scope=SCOPES[scope], max_points=512, _templates={"test": template})
    graph = ScopedRouteGraph(lib, "test", navigation_loader=lambda _: raw)
    graph._BATCH_CELLS = cells
    return graph, [UI_FLOORS[f] for f in floors]


def target(floor, cell, color="#123456", **other):
    return dict(floor=floor, x=cell * 4 + 2, y=2, color=color, kind="via", **other)


@pytest.mark.parametrize("scope", list(SCOPES))
@pytest.mark.parametrize("budget", [1, 60])
def test_revisits_crossings_and_breaks_match_one_pass(scope, budget):
    batch, floors = make_graph(scope, budget)
    single, _ = make_graph(scope, 999999)
    a, b = floors[0], floors[-1]
    points = [target(a, 0), target(a, 1), target(b, 0, "#22AA33"), target(b, 1),
              target(a, 0), target(a, 1, "#a904bB", width="thick"), target(b, 0, "#000099"),
              target(b, 3, start=True), target(b, 4), target(a, 0, start=True), target(a, 1)]
    old = deepcopy(points)
    plen = single.plan(points)
    assert batch.plan(points) == plen
    doc = batch.document(points)
    assert doc == single.document(points)
    assert [x["to"] for x in doc["segments"]] == [1, 2, 3, 4, 5, 6, 8, 10]
    assert doc["points"][5]["color"] == "#A904BB"
    assert len(doc["segments"][1]["parts"]) == len(floors)
    assert batch.draft_plan(points) == single.draft_plan(points)
    assert len(batch._draft_legs) == 5
    assert points == old
    assert batch.document([]) == single.document([])
    assert batch.plan(points[:1]) == []


def test_qt_collects_between_full_and_draft_batches(monkeypatch):
    graph, fs = make_graph("classic-hard", 40)  # Two 10-cell floors, two legs per batch.
    points = [target(floor, i) for floor in (fs[0], fs[1], fs[0]) for i in (0, 1)]
    calls = []
    collect = QJSEngine.collectGarbage

    def observe(engine):
        calls.append(1)
        collect(engine)

    monkeypatch.setattr(QJSEngine, "collectGarbage", observe)
    graph.document(points)
    assert len(calls) == 2
    calls.clear()
    graph.draft_plan(points)
    assert len(calls) == 1
    calls.clear()
    graph.draft_plan(points)
    graph.document(points[:3])
    assert not calls


def test_original_error_index_and_validation_order_survive_chunking():
    g, _ = make_graph("classic-hard", 20)
    s, _ = make_graph("classic-hard", 999999)
    pts = [target("1", n) for n in (0, 1, 0, 1, 3, 4)]
    for graph in (g, s):
        for make in (graph.document, graph.plan):
            with pytest.raises(RouteError, match="第4段："):
                make(pts)
            with pytest.raises(RouteError, match="线段颜色无效"):
                make([*pts[:-1], target("1", 4, "not-a-color")])
    assert g.draft_plan(pts) == s.draft_plan(pts)
    assert [k for k, _ in g.draft_plan(pts)[1]] == [4]
    # Skip only the bad leg. Cached failed legs remain gaps after undo.
    pts[4]["start"] = True
    assert g.document(pts) == s.document(pts)
    assert not g.draft_plan(pts)[1]
    pts[4].pop("start")
    assert [k for k, _ in g.draft_plan(pts)[1]] == [4]


def test_no_bypass_of_locked_model_limit():
    g, f = make_graph("season-s1-nightmare", 1)
    points = [target(f[0], 0, start=True)] * 129
    with pytest.raises(RouteError, match="最多添加128个点"):
        g.document(points)
