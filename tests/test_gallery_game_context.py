"""A plaza visit can change the browsing scope without changing the current game."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

root = Path(__file__).resolve().parents[1]
for path in (root / "app", root / "experiments" / "qt_quick"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from client_custom_display import CustomGalleryDisplay
from route_scopes import SCOPES


@pytest.mark.parametrize("scope_id,other_season,other_mode", [
    ("legacy-nightmare", "s1", "nightmare"),
    ("classic-hard", "s0", "nightmare"),
    ("season-s1-hard", "s0", "difficult"),
    ("season-s1-nightmare", "s1", "difficult"),
])
def test_browsing_a_different_route_explains_the_game_selector(scope_id, other_season, other_mode):
    scope = SCOPES[scope_id]
    gallery = "route" if scope_id == "legacy-nightmare" else scope_id + "~route"
    reads = []

    def snapshot(key):
        reads.append(key)
        return {"galleryId": key, "library": SimpleNamespace(available=True, scope=scope)}

    display = CustomGalleryDisplay(SimpleNamespace(display_snapshot=snapshot))
    blocked = display.use_request(gallery, other_mode, other_season)
    assert not blocked["success"] and not blocked["applied"] and not blocked["allowed"]
    assert blocked["reason"] == "custom-gallery-scope-mismatch"
    assert "主页面" in blocked["message"] and "本局" in blocked["message"]
    assert scope.label in blocked["message"] and "在游戏中使用" in blocked["message"]
    assert "profileId" not in blocked and reads == []

    ready = display.use_request(gallery, scope.runtime_mode, scope.season)
    assert reads == [gallery] and ready["success"] and not ready["applied"]
    assert ready["profileId"] == "custom:" + gallery


def test_unknown_gallery_scope_does_not_suggest_an_unregistered_mode():
    display = CustomGalleryDisplay(None)
    result = display.use_request("invalid~route", "nightmare", "s0")
    assert not result["success"] and result["reason"] == "custom-gallery-scope-mismatch"
    assert result["message"] == "图库不属于当前场景或难度"
