from io import BytesIO
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from imported_structure_route_library import ImportedStructureRouteLibrary, _read_cached_mask
from map_landmarks import floor_entry
from route_plaza import convert_manifest
from route_plaza_registration import CLASSIC_S0, S1_ROUTE_SIGNATURES
from route_scopes import SCOPES


@pytest.mark.parametrize("format", ["PNG", "WEBP"])
def test_display_materialized_from_cold_cache(tmp_path, format):
    original = BytesIO()
    Image.new("RGBA", (32, 18), (200, 60, 12, 255)).save(original, format=format)
    binary = BytesIO()
    Image.new("L", (32, 18), 255).save(binary, format="PNG")
    sources = {"floor": original.getvalue(), "mask": binary.getvalue()}
    cache = tmp_path / "星图缓存"
    cache.mkdir()
    path, size, mask = ImportedStructureRouteLibrary._materialize_display(
        SimpleNamespace(path=Path), lambda name: sources[name.name],
        None, cache, "map", "1", display_rel="floor", typed_row=None, mask_rel="mask",
    )
    assert size == (32, 18)
    assert set(cache.iterdir()) == {path, mask}
    assert (_read_cached_mask(mask) == 255).all()
    with Image.open(path) as cached:
        assert cached.format == "PNG" and cached.size == size


@pytest.fixture
def classic(tmp_path):
    library = ImportedStructureRouteLibrary(None, SCOPES["classic-hard"], tmp_path)
    library._maps["difficult-map-01"] = dict(floors={"1": dict(size=(1680, 2100))})
    library._maps["difficult-map-02"] = dict(floors={"1": dict(size=(1980, 1560))})
    return library


def classic_plan(**changes):
    return dict(dict(
        templateId="classic-hard-map-01", sourceMapId="map-01", version=1, kind="drawn-route",
        scenario="lady-of-misfortune", difficulty="hard",
        artworkSignature=CLASSIC_S0["classic-hard-map-01"][1],
        points=[dict(floor="1", x=.5, y=.25, start=True)],
    ), **changes)


def classic_manifest(*plans):
    return dict(schemaVersion=4, routeCatalogId="classic-hard", scenario="lady-of-misfortune",
                mode="hard", maps=[dict(mapEntryId="server-entry", routePlan=plan) for plan in plans])


def test_drawn_package_resolves_android_map_and_scales_normalized_points(classic):
    maps, report = convert_manifest(classic, classic_manifest(classic_plan()))
    assert report["maps"] == 1
    point, = maps["difficult-map-01"]["points"]
    assert (point["x"], point["y"], point["start"]) == (840, 525, True)


def test_bad_grid_cell_is_not_saved_at_the_edge(classic):
    planned = classic_plan(kind="planned-route", version=2, navigationVersion=1,
                           navigationSignature=CLASSIC_S0["classic-hard-map-01"][2],
                           points=[dict(floor="1", cell=100_000_000)])
    maps, report = convert_manifest(classic, classic_manifest(planned))
    assert maps == {} and report["droppedPoints"] == 1
    assert report["pointError"] == "路线点超出网格范围"


def test_unregistered_navigation_signature_does_not_use_current_grid(classic):
    planned = classic_plan(kind="planned-route", version=2, navigationVersion=1,
                           navigationSignature="0" * 64, points=[dict(floor="1", cell=500)])
    maps, report = convert_manifest(classic, classic_manifest(planned))
    assert maps == {} and report["versionMismatchMaps"] == 1


def test_signed_s1_grid_projects_to_the_bound_structure_canvas(tmp_path, monkeypatch):
    scope = SCOPES["season-s1-hard"]
    library = ImportedStructureRouteLibrary(None, scope, tmp_path)
    library._maps["106001"] = dict(floors={"-2": dict(size=(1920, 1980))})
    entry = floor_entry("106001", "-2")
    bound = {key: entry[key] for key in ("width", "height", "maskSha256")}
    monkeypatch.setattr(library, "landmark_binding", lambda mid, floor: bound)
    navigation, association = S1_ROUTE_SIGNATURES["106001"][0]
    plan = dict(templateId="season-s1-106001", sourceMapId="106001",
                navigationVersion=1, navigationSignature=navigation, floorAssociationSignature=association,
                points=[dict(floor="b2", cell=310, kind="via")])
    manifest = dict(schemaVersion=4, mode=scope.mode, scenario=scope.scenario,
                    routeCatalogId=scope.id, maps=[dict(routePlan=plan)])
    maps, report = convert_manifest(library, manifest)
    assert report["maps"] == 1
    point, = maps["106001"]["points"]
    assert (point["floor"], point["x"], point["y"]) == ("-2", 13.11, 13.00)
    monkeypatch.setattr(library, "landmark_binding", lambda mid, floor: dict(bound, maskSha256="0" * 64))
    maps, report = convert_manifest(library, manifest)
    assert maps == {} and report["versionMismatchMaps"] == 1
