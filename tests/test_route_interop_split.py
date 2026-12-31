"""Only the first gap of an editable, current route may become a new start."""
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "experiments/qt_quick"), str(ROOT / "app")]
from client_custom_gallery import CustomGalleryService
from imported_structure_route_library import _ImportedStructureGraph


def _service():
    rows = [dict(floor="1", x=x, y=5, color="#FF8899") for x in (1, 5, 10, 12)]
    state = dict(selectedGallery="mine", selectedMap="m", readonly=False, firstGap=2,
                 points=deepcopy(rows), planError="第2段不连通")
    return SimpleNamespace(_state=state, _editing=True, _gallery="mine", _map="m", _start=True,
                           _store=SimpleNamespace(route=lambda *args: deepcopy(rows)),
                           _run=lambda function, *args, **kwargs: function(),
                           edits=[], rows=rows)


def apply(s, i):
    s._edit = s.edits.append
    CustomGalleryService.splitGap(s, i)


def test_first_gap_is_typed_and_only_changes_the_destination_start():
    g = SimpleNamespace(android_planner=SimpleNamespace(gaps=[(2, "a"), (4, "b")]))
    assert _ImportedStructureGraph.first_gap.fget(g) == 2
    g.android_planner = None
    assert _ImportedStructureGraph.first_gap.fget(g) == 0
    s = _service()
    apply(s, 2)
    assert s.edits == [[dict(row, start=True) if i == 2 else row for i, row in enumerate(s.rows)]]
    assert not s._start
    assert s.rows == s._state["points"]


@pytest.mark.parametrize("change", [
    {"readonly": True}, {"planError": ""}, {"firstGap": 0}, {"firstGap": 1}
])
def test_no_split_without_an_editable_matching_warning(change):
    s = _service()
    s._state.update(change)
    apply(s, 2)
    assert not s.edits


@pytest.mark.parametrize("changed", ["gallery", "map", "sequence", "alreadySplit"])
def test_stale_selection_is_left_untouched(changed):
    s = _service()
    if changed == "gallery":
        s._gallery = "other"
    elif changed == "map":
        s._map = "other"
    elif changed == "sequence":
        s.rows.reverse()
    else:
        s.rows[2]["start"] = s._state["points"][2]["start"] = True
    with pytest.raises(ValueError, match="路线已变化"):
        apply(s, 2)
    assert not s.edits
