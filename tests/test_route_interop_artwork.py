"""V1 tap migration on a catalogued affine pair and two disconnected corridors."""
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from custom_maps import RouteError
from route_scopes import SCOPES
from scoped_route_library import ScopedRouteGraph


@pytest.fixture
def sample():
    qt = QCoreApplication.instance() or QCoreApplication([])
    raw = dict(version=1, width=20, height=8, step=4, cols=5, rows=2,
               edges=[1, 1, 4, 1, 0, 1, 1, 1, 4, 1, 0, 5],
               labels=[1, 1, 2, 1, 0, 1, 3, 1, 4, 1, 0, 5],
               rooms=[dict(cell=c, id=i) for i, c in enumerate([0, 1, 3, 4], 1)])
    current = dict(id="1", width=20, height=8, navigation="sample",
                   matrixImageToNative=[1, 0, 3, 0, 1, -2])
    old = dict(current, width=20, height=4, matrixImageToNative=[2, 0, 1, 0, 2, -2])
    old_frame = dict(artworkSignature="a" * 64, floors=[old, dict(old, id="2")])
    template = dict(id="sample", mapId="room", floors=[current, dict(current, id="2")],
                    navigationSignature="b" * 64, artworkSignature="c" * 64,
                    artworkHistory=[old_frame], stairs=[])
    lib = SimpleNamespace(scope=SCOPES["classic-hard"], max_points=512, _templates={"room": template})
    graph = ScopedRouteGraph(lib, "room", navigation_loader=lambda _: raw)
    rows = [dict(floor="1", x=x, y=.25) for x in (.1, .2, .4, .5)]
    rows[1]["color"] = "#FAC571"
    rows[2]["start"] = True
    plan = dict(kind="drawn-route", version=1, sourceMapId="room", templateId="sample",
                lineColor="#ABCDEF", artworkSignature="a" * 64, points=rows)
    yield graph, plan
    assert qt is not None


def migrate(graph, plan):
    return graph.migrate_drawing(plan, graph.drawn_frames(plan))


def test_known_legacy_artwork_recovers_rooms_and_starts_on_current_grid(sample):
    g, p = sample
    original = deepcopy(p)
    # Incoming metadata must never replace the local registration.
    p["matrixImageToNative"] = [0] * 6
    result = migrate(g, p)
    assert p["points"] == original["points"]
    assert [v["x"] for v in result] == [2, 6, 14, 18]
    assert [v["room"] for v in result] == ["1", "2", "3", "4"]
    assert [i for i, v in enumerate(result) if v.get("start")] == [0, 2]
    assert [v["color"] for v in result[:2]] == ["#ABCDEF", "#FAC571"]
    assert [s["end"] for s in g.plan(result)] == [1, 3]
    p["artworkSignature"] = "c" * 64
    for row, x in zip(p["points"], (.1, .3, .7, .9)):
        row["x"] = x
    assert migrate(g, p) == result


@pytest.mark.parametrize("bad", [
    dict(sourceMapId="unrelated"), dict(templateId="wrong"), dict(artworkSignature="d" * 64),
    dict(version=True), dict(kind="planned-route"), dict(points=[]), dict(points=[None]),
    dict(points=[dict(x=0, y=.5, floor="absent")]), dict(points=[dict(x=1, y=1, floor="1")]),
    *[dict(points=[dict(x=x, y=.25, floor="1")]) for x in (-.01, True, 1.01, float("nan"), "0.3")],
])
def test_never_guess_a_binding_or_keep_part_of_a_bad_route(sample, bad):
    graph, plan = sample
    with pytest.raises(RouteError):
        migrate(graph, dict(plan, **bad))


def test_unjoined_points_do_not_acquire_a_silent_start(sample):
    graph, plan = sample
    plan["points"][2].pop("start")
    with pytest.raises(RouteError):
        migrate(graph, plan)
    assert "start" not in plan["points"][2]


def test_duplicate_frames_and_degenerate_matrices_are_never_used(sample):
    graph, plan = sample
    history = graph.template["artworkHistory"]
    history.append(deepcopy(history[0]))
    with pytest.raises(RouteError):
        migrate(graph, plan)
    history.pop()
    history[0]["floors"][0]["matrixImageToNative"] = [1, 2, 0, 2, 4, 0]
    with pytest.raises(RouteError):
        migrate(graph, plan)


def test_a_single_legacy_target_is_not_discarded(sample):
    graph, plan = sample
    restored, = migrate(graph, dict(plan, points=plan["points"][:1]))
    assert restored["room"] == "1" and restored["start"] and restored["floor"] == "1"
