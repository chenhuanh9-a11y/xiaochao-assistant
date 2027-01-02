"""Switching an active base keeps every resource receipt and allows switching back."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "experiments/qt_quick")]
import client_imported_activation as activation
from client_imported_resources import ImportedResourceService
from client_paths import RuntimePaths
from imported_resource_archive import save_archive
from imported_resource_catalog import ResourceResolver
from test_client_resource_batch import package


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("first,second", [("v1", "v2"), ("v2", "v1")])
def test_switch_preserves_immutable_package(tmp_path, monkeypatch, first, second, bulk):
    paths = RuntimePaths(tmp_path, False)
    root = paths.imported_resource_root
    resolver = ResourceResolver(root)
    # Synthetic files are real archives. Only decode of the game-specific payload is substituted.
    monkeypatch.setattr(activation._SelectionValidator, "__call__", lambda self, doc: None)
    versions = {}
    for version in (first, second):
        source = tmp_path / f"{version}.zip"
        package(source, "fixture", {"recognition-base": {"version": version}, "controls-profile": {}},
                version=version)
        versions[version] = save_archive(source, root).component_refs

    def files():
        return {p: (p.stat().st_ino, p.read_bytes()) for p in (root / "packages").rglob("*") if p.is_file()}

    before = files()
    assert len(before) == 6
    service = SimpleNamespace(resolver=resolver, paths=paths, _semantic_qualifications=None,
                              _automatic_import="base", _activate=lambda run, kind: run(lambda: False),
                              _clear_activation_plan=lambda: None, changed=SimpleNamespace(emit=lambda: None))
    for version in (first, second, first):
        base, controls = versions[version]
        item = SimpleNamespace(season="s0", mode="nightmare", base_ref=base, controls_ref=controls)
        plan = SimpleNamespace(rows=[], catalog_stamp=resolver.snapshot().catalog_stamp,
                               **({"contexts": [item]} if bulk else vars(item)))
        outcome = ImportedResourceService._submit_activation_plan(service, plan, {})
        assert outcome and not outcome["removedSupersededBases"]
        active = resolver.snapshot().contexts["s0:nightmare"]
        assert active["recognitionBase"] == base and active["controls"] == controls
        assert files() == before
