"""The cart coordinates are display data. Never move a target to match an icon."""
import copy
import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import map_landmarks as lm


def _observed(monkeypatch):
    seen = []
    monkeypatch.setattr(lm, "_draw_cart", lambda _, x, y, r: seen.append(("icon", x, y, r)))
    monkeypatch.setattr(lm, "_draw_room", lambda _, label, x, y, size, *a, **kw: seen.append((label, x, y, size)))
    return seen


def test_b4_registered_center_does_not_follow_route_or_move_to_the_target(monkeypatch):
    marks = [{"kind": "minecart", "x": 630.0, "y": 779.5589, "caption": "矿车"}]
    old = copy.deepcopy(marks)
    calls = _observed(monkeypatch)
    im = Image.new("RGBA", (900, 1440))
    for route in (True, False):
        calls.clear()
        assert lm.draw(im, marks, route=route) == {"rooms": 0, "minecarts": 1}
        assert [v[0] for v in calls] == ["icon", "矿车"]
        assert calls[0][1:] == pytest.approx((630.0, 779.5589, 30.24))
        assert calls[1][1:] == pytest.approx((630.0, 779.5589 + 30.24 * 1.1 + 40.32 * .65, 40.32))
    assert marks == old


def test_transfer_text_and_cart_label_offsets_are_independent(monkeypatch):
    row = dict(width=1000, height=750, items=[
        dict(kind="room", label="矿车中转站", x=810, y=400, captionOffset=[-8, 0]),
        dict(kind="room", label="矿车", x=120, y=710, captionOffset=[24, 5]),
        dict(kind="minecart", label="出口", x=490, y=230)])
    items = lm.important_items(row, "-2")
    assert lm.select(items, lm.LandmarkPreferences(minecarts=False)) == []
    assert lm.select(items, lm.LandmarkPreferences(rooms=False)) == items
    seen = _observed(monkeypatch)
    for route in (False, True):
        seen.clear()
        lm.draw(Image.new("RGBA", (1000, 750)), items, route=route)
        assert [e[0] for e in seen] == ["中转站", "icon", "矿车", "icon"]
        assert seen[0][1:] == pytest.approx((802, 400 - (29.4 if route else 0), 28))
        assert seen[1][1:] == pytest.approx((120, 710, 21))
        assert seen[2][1:] == pytest.approx((144, 710 - 21 * 1.05 - 28 * .55 + 5, 28))
        assert seen[3][1:] == pytest.approx((490, 230, 21))


def test_only_registered_cart_text_has_an_offset_and_exit_models_have_no_caption():
    counts = [0, 0, 0]
    for maps in lm.load_data()["modes"].values():
        for mid, floors in maps.items():
            for fid, row in floors.items():
                anchor = dict(width=row["width"], height=row["height"], maskSha256=row["maskSha256"])
                for mark in lm.editor_items(mid, fid, anchor):
                    if mark["kind"] == "minecart":
                        counts[0] += 1
                        counts[1] += int(mark.get("drawIcon") is False)
                        counts[2] += int("captionOffset" in mark)
                        assert (mark.get("drawIcon") is False) == (mark.get("caption") == "中转站")
                        if "captionOffset" in mark:
                            assert mark.get("caption") in ("中转站", "矿车")
                    else:
                        assert "captionOffset" not in mark
    assert counts == [412, 158, 27]


def test_affine_display_translates_points_but_not_vectors(monkeypatch):
    mask = np.ones((160, 200), dtype=np.uint8)
    row = dict(width=200, height=160, maskSha256=lm.mask_sha256(mask), items=[
        dict(kind="room", label="矿车", x=80, y=90, captionOffset=[12, -8])])
    source = dict(schema=lm.SCHEMA, importantRooms={}, modes={"sample": {"106001": {"-2": row}}})
    monkeypatch.setattr(lm, "load_data", lambda: source)
    # x' = 0.5x + 7, y' = 0.5y + 2
    matrix = [[.5, 0, 7], [0, .5, 2], [0, 0, 1]]
    binding = dict(width=200, height=160, maskSha256=row["maskSha256"], toImage=matrix)
    mark, = lm.editor_items("106001", "-2", binding)
    assert [mark["x"], mark["y"]] == [47, 47]
    assert mark["captionOffset"] == [6, -4]
    seen = []
    monkeypatch.setattr(lm, "draw", lambda _, placed, **kw: seen.extend(placed))
    pixels = np.zeros((80, 100, 4), np.uint8)
    inv = np.linalg.inv(matrix)
    lm.decorate_bgra(pixels, "106001", "-2", mask, inv, route=True, prefs=lm.LandmarkPreferences())
    assert len(seen) == 1 and seen[0]["captionOffset"] == [6, -4]
    assert (seen[0]["x"], seen[0]["y"]) == (47, 47)
    assert lm.decorate_bgra(pixels, "106001", "-2", 1 - mask, inv) is pixels


def test_builder_preserves_caption_vector_without_translating_it():
    spec = importlib.util.spec_from_file_location("landmark_build", ROOT / "tools/maps/build_s1_map_landmarks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    matrix = [1.5, -.25, 60, .125, 2, 80]
    item = dict(kind="room", label="矿车中转站", captionOffset=[-8, 4])
    assert module._caption_offset(item, matrix) == [-13, 7]
    assert module._caption_offset({"kind": "room", "label": "维修站"}, matrix) is None
    for offset in ([True, 0], [0, float("nan")], None, [2], [[2], 1], "xx"):
        with pytest.raises(ValueError):
            module._caption_offset(dict(item, captionOffset=offset), matrix)


@pytest.mark.parametrize("offset", [[True, 0], [0, float("nan")], None, [2], [1, None], "xx"])
def test_invalid_table_offset_cannot_poison_rendering(offset):
    item = dict(kind="room", label="矿车", x=30, y=40, captionOffset=offset)
    row = dict(width=120, height=100, maskSha256="1" * 64, items=[item])
    doc = dict(schema=lm.SCHEMA, modes={"sample": {"107001": {"-2": row}}}, importantRooms={})
    assert not lm._valid_document(doc)
