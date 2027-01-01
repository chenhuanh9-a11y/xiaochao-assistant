"""The Android editor uses a stricter entry identity than its package reader."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from imported_structure_route_library import ImportedStructureRouteLibrary
from route_scopes import SCOPES, package_map_entry_id
from route_submission import prepare_maps
from scoped_route_library import ScopedRouteLibrary


@pytest.mark.parametrize("library_type,scope_id,mid,source,template,entry", [
    (ImportedStructureRouteLibrary, "classic-hard", "difficult-map-01", "map-01", "classic-hard-map-01", "classic-map-01"),
    (ScopedRouteLibrary, "classic-hard", "map-01", "map-01", "classic-hard-map-01", "classic-map-01"),
    (ImportedStructureRouteLibrary, "season-s1-hard", "106001", "106001", "season-s1-106001", "s1-map-106001"),
    (ScopedRouteLibrary, "season-s1-nightmare", "107022", "107022", "season-s1-107022", "s1-map-107022"),
    (ImportedStructureRouteLibrary, "season-s1-nightmare", "107022", "107022", "season-s1-107022", "s1-map-107022"),
    (ImportedStructureRouteLibrary, "legacy-nightmare", "nightmare-03", "route-03", "nightmare-layout-01", "nightmare-03"),
])
def test_export_preserves_local_identity_and_route(library_type, scope_id, mid, source, template, entry):
    library = library_type.__new__(library_type)
    scope = library.scope = SCOPES[scope_id]
    library.has = lambda key: key == mid
    library.name = lambda key: key
    plan = dict(version=2, sourceMapId=source, templateId=template, scenario=scope.scenario,
                difficulty=scope.mode, points=[dict(floor="1" if scope.season == "s0" else "b1")])
    library.graph = lambda key: SimpleNamespace(document=lambda points: plan)
    gallery = dict(id="personal", maps={mid: dict(points=[dict(floor=scope.floors[0], x=11, y=12)])})
    before = deepcopy((gallery, plan))
    row, = prepare_maps(library, gallery)
    assert row["mapEntryId"] == entry and row["routePlan"] == plan
    assert (gallery, plan) == before
    assert prepare_maps(library, gallery) == [row]
    if library_type is ImportedStructureRouteLibrary and scope.schema_version == 4:
        for key in (mid, entry):
            assert library._route_map(dict(row, mapEntryId=key), plan) == (mid, template)


def test_no_android_identity_inferred_for_private_or_mismatched_plans():
    scope = SCOPES["season-s1-hard"]
    plan = dict(version=2, sourceMapId="106001", templateId="season-s1-106001",
                scenario=scope.scenario, difficulty=scope.mode)
    for changes in (dict(version=None, schemaVersion=4), dict(templateId="106001"), dict(difficulty="nightmare"),
                    dict(scenario="other"), dict(sourceMapId="106002"), dict(sourceMapId=None)):
        assert package_map_entry_id(scope, "106001", dict(plan, **changes)) == "106001"
    assert package_map_entry_id(scope, "local", plan) == "local"
    future = replace(scope, id="season-s2-hard", season_id="s2")
    assert package_map_entry_id(future, "106001", plan) == "106001"
