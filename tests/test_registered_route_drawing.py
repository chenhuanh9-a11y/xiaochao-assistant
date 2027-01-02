"""Upper route lines use Android display vertices while retained grid walks drive lengths and exports."""
from pathlib import Path
from types import SimpleNamespace
import sys

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from android_native_route_planner import AndroidNativePlanner
from imported_structure_route_library import _ImportedStructureGraph
from route_length import summarize_route_length
from route_scopes import SCOPES
from scoped_route_library import ScopedRouteGraph, UI_FLOORS


@pytest.fixture(scope="module", autouse=True)
def qt():
    return QCoreApplication.instance() or QCoreApplication([])


def graph_for(scope, *, edges=None):
    # Four linked cells, including both traversable diagonals. Sides are 4 px.
    ids = {"legacy-nightmare": ["minus-1", "1", "2"], "classic-hard": ["1", "2"]}.get(scope, ["b1", "b2", "b3"])
    nav = dict(version=1, width=8, height=8, step=4, cols=2, rows=2,
               edges=edges or [35, 1, 70, 1, 25, 1, 140, 1], labels=[0, 4], rooms=[])
    floors = [dict(id=f, width=8, height=8, navigation=f, entrances=[]) for f in ids]
    template = dict(id="check", floors=floors, stairs=[], navigationSignature="0" * 64, artworkSignature="1" * 64)
    lib = SimpleNamespace(scope=SCOPES[scope], max_points=128, _templates={"check": template})
    return ScopedRouteGraph(lib, "check", navigation_loader=lambda _: nav), UI_FLOORS[ids[0]]


def point(floor, cell, color="#123456", **options):
    return dict(floor=floor, x=(cell % 2) * 4 + 2, y=(cell // 2) * 4 + 2,
                kind="via", color=color, room=None, **options)


def adapter(g):
    planner = AndroidNativePlanner.__new__(AndroidNativePlanner)
    planner.android = g
    planner.matrix = {k: np.array([[2., 0., 10.], [0., 3., 7.], [0., 0., 1.]]) for k in g.floors}
    return planner


@pytest.mark.parametrize("scope", list(SCOPES))
def test_registered_diagonal_draws_the_android_corner_without_changing_walk_or_length(scope):
    g, f = graph_for(scope)
    pts = [point(f, 0), point(f, 3)]
    raw = g.encode_points(pts)
    legs, gaps = g.draft_plan(pts)
    assert not gaps and legs[0]["cells"] == [(f, 0), (f, 3)]
    spans = adapter(g).native_segments(legs)
    assert spans[0]["points"] == [(14., 13.), (22., 25.)]
    assert spans[0]["sourcePixels"] == pytest.approx(4 * 2**.5)
    canvas = _ImportedStructureGraph.floor_lines(spans, f)
    assert canvas == [([(14., 13.), (22., 13.), (22., 25.)], "#123456")]
    length = summarize_route_length(None, spans, [f], {}, 20, points=pts)
    assert length["totalPixels"] == 5.66
    assert g.encode_points(pts) == raw


def test_recolour_reuses_shape_and_reverse_visits_have_independent_corners(monkeypatch):
    g, f = graph_for("classic-hard")
    pts = [point(f, 0), point(f, 3), point(f, 0), point(f, 3, start=True)]
    before, gaps = g.draft_plan(pts)
    assert not gaps and len(before) == len(g._draft_legs) == 2
    monkeypatch.setattr(g, "_execute", lambda *a, **kw: pytest.fail("cached leg recomputed"))
    pts[1]["color"] = "#F0A322"
    drawn, gaps = g.draft_plan(pts)
    assert not gaps
    spans = adapter(g).native_segments(drawn)
    assert _ImportedStructureGraph.floor_lines(spans, f) == [
        ([(14., 13.), (22., 13.), (22., 25.)], "#F0A322"),
        ([(22., 25.), (14., 25.), (14., 13.)], "#123456"),
    ]
    assert [s["end"] for s in spans] == [1, 2]
    assert before[0]["color"] == "#123456"


def test_stair_return_never_joins_visits_or_loses_a_single_cell():
    g, f = graph_for("classic-hard")
    leg = dict(cells=[(f, 0), (f, 3), ("2", 1), (f, 3), (f, 0)], end=2,
               color="#FFED19", width="thin", displayRuns=((0, 1, 3), (1,), (3, 2, 0)))
    spans = adapter(g).native_segments([leg], index=4)
    assert [s["end"] for s in spans] == [6, 6, 6]
    assert [len(s["points"]) for s in spans] == [2, 1, 2]
    assert _ImportedStructureGraph.floor_lines(spans, f) == [
        ([(14., 13.), (22., 13.), (22., 25.)], "#FFED19"),
        ([(22., 25.), (14., 25.), (14., 13.)], "#FFED19"),
    ]
    assert _ImportedStructureGraph.floor_lines(spans, "2") == [([(22., 13.)], "#FFED19")]


def test_unregistered_path_and_fourth_floor_ink_remain_literal():
    for f in ("-4", "1"):
        original = dict(floor=f, points=[(1., 1.), (5., 5.)], color="#22AA44", end=-1)
        line, = _ImportedStructureGraph.floor_lines([original], f)
        assert line == (original["points"], original["color"])
        line[0].clear()
        assert len(original["points"]) == 2


def test_no_valid_corner_keeps_the_confirmed_walk():
    # Neither orthogonal move is legal. Never fabricate a bend between the two diagonal cells.
    g, f = graph_for("classic-hard", edges=[32, 1, 0, 2, 128, 1])
    legs, gaps = g.draft_plan([point(f, 0), point(f, 3)])
    assert not gaps
    spans = adapter(g).native_segments(legs)
    assert _ImportedStructureGraph.floor_lines(spans, f) == [([(14., 13.), (22., 25.)], "#123456")]


def test_missing_edges_and_new_starts_do_not_receive_a_display_segment():
    # A pair of isolated rows. Both legal paths are present on either side of the gap.
    g, f = graph_for("classic-hard", edges=[1, 1, 4, 1, 1, 1, 4, 1])
    pts = [point(f, i) for i in range(4)]
    lines, gaps = g.draft_plan(pts)
    assert [i for i, _ in gaps] == [2]
    assert [s["end"] for s in lines] == [1, 3]
    assert [s["displayRuns"] for s in lines] == [((0, 1),), ((2, 3),)]
    pts[2]["start"] = True
    changed, gaps = g.draft_plan(pts)
    assert not gaps and changed == lines
