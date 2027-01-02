from types import SimpleNamespace
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "experiments/qt_quick"), str(ROOT / "app")]
from client_custom_gallery import _outline_floors


def test_outline_controls_follow_each_floor_not_global_library_presence():
    lib = SimpleNamespace(has_true_rooms=True)
    present = SimpleNamespace(has_true_rooms=True)
    missing = SimpleNamespace(has_true_rooms=False)
    mixed = SimpleNamespace(floors={"-1": present, "-2": missing, "-4": missing})
    assert _outline_floors(lib, mixed) == ["-1"]
    assert _outline_floors(lib, SimpleNamespace(floors={"-1": missing})) == []
    assert _outline_floors(lib, SimpleNamespace(floors={"1": object()})) == ["1"]
    assert _outline_floors(SimpleNamespace(has_true_rooms=False), mixed) == []
