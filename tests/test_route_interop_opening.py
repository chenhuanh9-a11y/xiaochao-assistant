"""PC map-card selection for imported, downloaded and inherited route data."""
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "experiments/qt_quick"), str(ROOT / "app")]
from client_custom_gallery import _shared_opening_floor


@pytest.mark.parametrize("identity", [dict(source={"workId": "offline"}), dict(originWorkId="offline")])
@pytest.mark.parametrize(
    "current, targets, ink, expected",
    [("-1", [], True, "-4"), ("-1", ["-3", "-3"], True, "-3"),
     ("-4", ["-1", "-2"], False, "-1"), ("-2", ["-1", "-2"], False, "-2"),
     ("-4", ["-3"], True, "-4"), ("-3", [], False, "-3"),
     ("-1", ["unknown", "-2"], False, "-2")],
)
def test_opening_floor_follows_content_and_retains_visible_choices(identity, current, targets, ink, expected):
    row = dict(points=[dict(floor=f) for f in targets])
    if ink:
        row["b4Drawing"] = {"strokes": [[[3, 4], [7, 12]]]}
    gallery = dict(identity, maps={"map": row})
    floors = ("-1", "-2", "-3", "-4")
    assert _shared_opening_floor(gallery, "map", current, floors) == expected
    assert _shared_opening_floor(gallery, "unmapped", current, floors) == current
    assert _shared_opening_floor({"maps": gallery["maps"]}, "map", current, floors) == current


def test_opening_floor_never_introduces_an_unavailable_level():
    gallery = dict(source={"workId": "work"}, maps={"map": dict(b4Drawing={"strokes": [1]})})
    assert _shared_opening_floor(gallery, "map", "-1", ("-1", "-2")) == "-1"
