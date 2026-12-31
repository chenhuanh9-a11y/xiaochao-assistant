"""Community packages must preserve every selected map and use the Android grid."""
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from account_service import AccountError
from custom_maps import RouteError
from imported_structure_route_library import ImportedStructureRouteLibrary
from route_scopes import SCOPES
from route_submission import prepare_maps, Submission


def personal_gallery():
    return dict(id="test", maps={"107022": dict(points=[
        dict(floor="-1", x=672.0, y=282.0, color="#63CAFF", kind="via"),
        dict(floor="-1", x=690.0, y=282.0, color="#FFD54F", kind="via"),
    ])})


def native_library():
    library = ImportedStructureRouteLibrary.__new__(ImportedStructureRouteLibrary)
    library.scope = SCOPES["season-s1-nightmare"]
    library.has = lambda mid: mid == "107022"
    library.name = lambda mid: mid
    library.graph = lambda mid: SimpleNamespace(document=lambda points: dict(
        schemaVersion=4, templateId=mid, sourceMapId=mid, points=deepcopy(points),
        scenario="phosphorescence", difficulty="nightmare", navigationSignature="a" * 64,
    ))
    return library


@pytest.mark.parametrize("missing", ["107018", "109999"])
def test_saved_upper_floor_never_disappears_from_a_package(missing):
    library = native_library()
    gallery = personal_gallery()
    gallery["maps"][missing] = deepcopy(gallery["maps"]["107022"])
    old = deepcopy(gallery)
    with pytest.raises(RouteError, match="JSON"):
        prepare_maps(library, gallery)
    assert gallery == old


@pytest.mark.parametrize("scope_id", [
    "legacy-nightmare", "classic-hard", "season-s1-hard", "season-s1-nightmare",
])
def test_native_only_archive_stays_local_before_draft_or_update(scope_id):
    gallery = personal_gallery()
    gallery["maps"]["109999"] = dict(points=[])
    old = deepcopy(gallery)
    native, = prepare_maps(native_library(), gallery)
    assert native["routePlan"]["points"] == gallery["maps"]["107022"]["points"]
    client = SimpleNamespace(authorized=lambda *args: pytest.fail("must not create or change a draft"))
    for version in [None, "00000000-0000-4000-a000-000000000000"]:
        attempt = Submission("test", [native], "本地验证", "", scope_id=scope_id, version=version)
        with pytest.raises(AccountError, match="安卓"):
            attempt.run(client)
        assert attempt.draft is None and not attempt.creation_unknown
    assert gallery == old

def test_new_registered_android_catalog_uses_the_same_publication_guard(monkeypatch):
    from dataclasses import replace
    from android_planner_resource_lock import PLANNER_RESOURCES

    scope = replace(SCOPES["season-s1-nightmare"], id="new-registered-catalog")
    monkeypatch.setitem(SCOPES, scope.id, scope)
    monkeypatch.setitem(PLANNER_RESOURCES, (scope.id, "map"), ("resource", "digest", {}))
    native, = prepare_maps(native_library(), personal_gallery())
    client = SimpleNamespace(authorized=lambda *args: pytest.fail("must not create a draft"))
    with pytest.raises(AccountError, match="安卓"):
        Submission("test", [native], "本地验证", "", scope_id=scope.id).run(client)
