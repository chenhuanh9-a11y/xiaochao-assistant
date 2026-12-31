"""Offline parity of display lengths for routes already bound to Android grids."""
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from android_native_route_planner import AndroidNativePlanner
from route_length import format_route_length, summarize_route_length


def measured_spans():
    # Same coordinates in two independently scaled, shifted display rooms.
    planner = AndroidNativePlanner.__new__(AndroidNativePlanner)
    planner.matrix = {
        "1": np.array([[2., 0., 10.], [0., 3., 7.], [0., 0., 1.]]),
        "2": np.array([[4., 0., 41.], [0., 5., 13.], [0., 0., 1.]]),
    }
    planner.android = SimpleNamespace(
        raw={"1": {"width": 80, "height": 50}, "2": {"width": 50, "height": 70}},
        floors={
            "1": SimpleNamespace(points=[(0, 0), (3, 4), (18, 5), (18, 8)]),
            "2": SimpleNamespace(points=[(42, 3), (42, 5)]),
        },
    )
    return planner.native_segments([
        dict(cells=[("1", 0), ("1", 1), ("2", 0), ("2", 1), ("1", 2), ("1", 3)],
             end=1, color="#ABCDEF", width="normal"),
    ])


def test_measure_on_original_canvas_but_draw_on_native_canvas():
    spans = measured_spans()
    assert spans[0]["points"] == [(10., 7.), (16., 19.)]
    assert spans[1]["points"] == [(209., 28.), (209., 38.)]
    points = [dict(floor="1"), dict(floor="1"), dict(floor="2", start=True)]
    report = summarize_route_length(None, spans, ["1", "2"], {}, 600, points=points)
    assert report["referenceLongEdge"] == 80
    assert report["totalPixels"] == 10
    assert report["totalText"] == "12.5 格"
    assert [r["units"] for r in report["floors"]] == [10, 2.5]
    assert report["pointSegments"][1]["units"] == 12.5
    assert report["pointSegments"][1]["crossFloor"]
    assert not report["pointSegments"][2]["hasSegment"]
    assert all(seg["crossFloor"] for seg in report["segments"])
    assert not summarize_route_length(None, spans, ["1", "2"], {}, 600,
                                      points=points, error="gap")["totalUnits"]


def test_floor_visit_is_not_inferred_only_from_endpoints():
    spans = [dict(floor=f, end=1, points=xy) for f, xy in [
        ("1", [(0, 0), (0, 8)]), ("2", [(100, 100)]), ("1", [(8, 0), (10, 0)])]]
    report = summarize_route_length(None, spans, ["1", "2"], {}, 100,
                                    points=[dict(floor="1"), dict(floor="1")])
    assert report["pointSegments"][1]["crossFloor"]
    assert report["totalUnits"] == 10


def test_native_ink_never_adds_lengths_in_two_coordinate_systems():
    spans = measured_spans()
    spans.append(dict(floor="-4", end=-1, points=[(0, 0), (40, 0)]))
    report = summarize_route_length(None, spans, ["1", "2", "-4"], {}, 600)
    assert report["referenceLongEdge"] == 600
    assert report["totalPixels"] == round(np.hypot(6, 12) + 10 + 9 + 40, 2)


@pytest.mark.parametrize(("value", "display"), [(1.25, "1.3 格"), (.01, "0.1 格"), (0, "0 格")])
def test_same_decimal_labels_as_android(value, display):
    assert format_route_length(value) == display
    result = summarize_route_length(None, [dict(floor="1", end=1, points=[(0, 0), (value, 0)])],
                                    ["1"], {}, 100, points=[dict(floor="1"), dict(floor="1")])
    assert result["totalUnits"] == value
    assert result["pointSegments"][1]["text"] == result["totalText"] == display

def test_other_saved_gallery_with_gap_is_not_shown_as_shorter():
    from collections import OrderedDict

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments/qt_quick"))
    from client_custom_gallery import CustomGalleryService

    graph = SimpleNamespace(
        floors={"1": object()}, plan_warning="第2段没有通路",
        plan=lambda points: [dict(floor="1", end=1, points=[(0, 0), (10, 0)])],
    )
    service = SimpleNamespace(
        library=SimpleNamespace(floor_labels={"1": "一楼"}),
        _map_length_cache=OrderedDict(),
        _map_reference_span=lambda *a, **kw: 100,
    )
    summary = CustomGalleryService._route_length_for_map(
        service, "a", [dict(floor="1", x=i, y=0) for i in range(3)], graph=graph, floors=["1"]
    )
    assert summary["error"]
    assert not summary["totalUnits"]
