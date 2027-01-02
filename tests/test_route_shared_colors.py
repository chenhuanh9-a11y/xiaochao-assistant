"""Retracing the same road must not erase the first leg's color."""
from copy import deepcopy
from pathlib import Path
import math
import sys

from PIL import Image, ImageDraw
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from custom_maps import draw_route, shared_color_runs

BLUE = "#63CAFF"
GOLD = "#FFD54F"
GREEN = "#63E6BE"
A, B, C, D = (12, 30), (30, 30), (58, 30), (58, 48)


def rendered(lines, transform=lambda p: p, scale=1):
    image = Image.new("RGBA", (156, 128))
    draw_route(ImageDraw.Draw(image), transform, [(pts, c) for pts, c, _ in lines], [],
               width=6 * scale, pill=10, width_scales=[s for _, _, s in lines])
    return image


def color(value):
    return tuple(bytes.fromhex(value[1:])) + (255,)


@pytest.mark.parametrize("reverse", (False, True))
def test_two_visits_keep_distinct_colors_on_both_straight_roads_and_bends(reverse):
    path = [A, B, C, D]
    lines = [(path, BLUE, 1), (path[::-1] if reverse else path.copy(), GOLD, 1)]
    saved = deepcopy(lines)
    run, = shared_color_runs(lines)
    assert run["colors"] == [BLUE, GOLD]
    assert [tuple(q[:2]) for q in run["vertices"]] == path
    assert all(math.hypot(*v[2:]) == pytest.approx(1) for v in run["vertices"])
    image = rendered(lines)
    for at in [[(20, y) for y in range(27, 34)], [(x, 39) for x in range(55, 62)]]:
        assert {color(BLUE), color(GOLD)} <= {image.getpixel(pt) for pt in at}
    assert lines == saved


def test_retraced_portions_only_and_duplicate_color_does_not_split_into_extra_lanes():
    lines = [([A, B, C, D], BLUE, 1), ([C, B], GOLD, .7), ([B, C], BLUE.lower(), 1)]
    expected, = shared_color_runs(lines)
    assert expected["colors"] == [BLUE, GOLD] and expected["scale"] == .7
    assert [tuple(p[:2]) for p in expected["vertices"]] == [B, C]
    image = rendered(lines)
    assert image.getpixel((21, 30)) == image.getpixel((58, 39)) == color(BLUE)
    assert color(GOLD) in [image.getpixel((47, y)) for y in range(26, 35)]


@pytest.mark.parametrize("other", ([A, (13, 31)], [(12, 30.0001), (30, 30.0001)],
                                    [(20, 20), (20, 40)], [B, B], [(11, 30), (29, 30)]))
def test_no_invented_shared_grid_edge(other):
    assert shared_color_runs([([A, B], BLUE, 1), (other, GOLD, 1)]) == []


def test_same_color_reversals_and_gaps_across_separate_lines_stay_unmodified():
    assert shared_color_runs([([A, B, C, B, A], BLUE, 1), ([B, A], BLUE.lower(), 1)]) == []
    assert shared_color_runs([([A, B], BLUE, 1), ([C, D], BLUE, 1), ([B, C], GREEN, 1)]) == []


def test_separate_common_sections_keep_first_traversal_order_and_distinct_widths():
    lines = [([A, B, C, D], BLUE, 1), ([D, C, B, A], GOLD, 1), ([B, C], GREEN, .6)]
    runs = shared_color_runs(lines)
    assert [s["colors"] for s in runs] == [[BLUE, GOLD], [BLUE, GOLD, GREEN], [BLUE, GOLD]]
    assert [s["scale"] for s in runs] == [1, .6, 1]
    assert [len(s["vertices"]) for s in runs] == [2, 2, 2]


def test_fourth_floor_exact_retrace_keeps_both_colors_without_changing_endpoints():
    line = [(390, 782), (390, 690), (450, 690)]
    tracks = [(line, GREEN, 1), (line[::-1], "#FFFFFF", 1)]
    image = rendered(tracks, lambda p: (p[0] - 370, p[1] - 670))
    assert {color(GREEN), color("#FFFFFF")} <= {image.getpixel((x, 60)) for x in range(16, 25)}
    assert image.getpixel((20, 118))[3] == 0
    assert image.getpixel((80, 20)) == image.getpixel((20, 112)) == color("#FFFFFF")


def test_same_edges_at_multiple_zoom_levels_keep_two_visible_colors_and_leave_outline():
    for factor in (.5, 1, 2):
        image = rendered([([A, B, C], BLUE, 1), ([C, B, A], GOLD, 1)],
                         lambda p: tuple(value * factor for value in p))
        x, y = int(40 * factor), int(30 * factor)
        column = [image.getpixel((x, k)) for k in range(y - 10, y + 11)]
        assert {color(BLUE), color(GOLD)} <= set(column)
        assert column[0][3] == column[-1][3] == 0
        assert any(p[3] and p not in [color(BLUE), color(GOLD)] for p in column)


def test_minimum_width_is_stable_even_if_the_first_color_was_seen_twice():
    lines = [([A, B], BLUE, 1), ([B, A], BLUE.lower(), .6), ([B, A], GOLD, .8)]
    run, = shared_color_runs(lines)
    assert run["scale"] == .6
    assert run["colors"] == [BLUE, GOLD]
