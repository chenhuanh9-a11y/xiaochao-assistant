"""Receipt consistency and preservation of installed downloads on partial updates."""
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from account_service import AccountError
from custom_maps import GalleryStore
import route_plaza as plaza


def manifest():
    row = dict(schemaVersion=3, mode="nightmare", workId="work", packageId="package",
               revision=1, contentKind=plaza.CONTENT_KIND, imageCount=0, maps=[{}])
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w") as z:
        z.writestr(plaza.MANIFEST_NAME, json.dumps(row))
    return blob.getvalue(), dict(mode="nightmare", package_id="package", revision=1), dict(work_id="work")


@pytest.mark.parametrize("mismatch", [dict(map_count=2), dict(image_count=1), dict(map_count=True)])
def test_download_rejects_counts_that_disagree_with_the_grant(mismatch):
    raw, package, version = manifest()
    with pytest.raises(AccountError, match="数量"):
        plaza.read_manifest(raw, dict(package, **mismatch), version)


def test_legacy_file_import_without_receipt_counts_still_works():
    raw, package, version = manifest()
    assert plaza.read_manifest(raw, package, version) == plaza.read_manifest(
        raw, dict(package, map_count=1, image_count=0), version
    )


def route(x):
    return dict(points=[dict(x=x, y=10, floor="1", kind="via", color="#63CAFF")])


@pytest.mark.parametrize("failure", [
    dict(missingMaps=1), dict(missingMaps=2, retiredMaps=1),
    dict(versionMismatchMaps=1), dict(droppedPoints=1),
])
def test_update_keeps_existing_download_until_compatible(tmp_path, monkeypatch, failure):
    path = tmp_path / "data.json"
    store = GalleryStore(path, tmp_path / "none")
    source = dict(workId="work", versionId="old", revision=1)
    gid = store.install_plaza("原图", {"first": route(10), "second": route(20)}, source)
    before = path.read_bytes()
    old = store.export(gid, include_source=True)
    report = dict(maps=1, droppedPoints=0, missingMaps=0, versionMismatchMaps=0)
    report.update(failure)
    target = dict(workId="work", versionId="new", revision=2)
    prepared = ("更新", {"second": route(30)}, target, report)
    monkeypatch.setattr(plaza, "prepare_install", lambda *args: deepcopy(prepared))
    with pytest.raises(AccountError, match="保留"):
        plaza.install(None, None, store, None)
    assert path.read_bytes() == before
    assert store.export(gid, include_source=True) == old
    assert GalleryStore(path, tmp_path / "none").export(gid, include_source=True) == old

    # Reviewed retirements may be omitted. The existing selected gallery ID survives.
    report.update(droppedPoints=0, missingMaps=1, retiredMaps=1, versionMismatchMaps=0)
    assert plaza.install(None, None, store, None)[0] == gid
    new = store.export(gid, include_source=True)
    assert set(new["maps"]) == {"second"} and new["source"]["versionId"] == "new"
    assert store.readonly(gid)


def test_initial_download_with_partial_coverage_remains_available(tmp_path, monkeypatch):
    store = GalleryStore(tmp_path / "data.json", tmp_path / "none")
    info = dict(workId="work", versionId="new", revision=1)
    report = dict(maps=1, droppedPoints=0, missingMaps=1)
    monkeypatch.setattr(plaza, "prepare_install", lambda *args: ("首版", {"valid": route(30)}, info, report))
    gid, result = plaza.install(None, None, store, None)
    assert store.readonly(gid) and result["missingMaps"] == 1


def test_file_import_uses_same_manifest_checks_without_a_grant():
    raw, package, version = manifest()
    scope = plaza.scope_for("lady-of-misfortune", "nightmare")
    assert plaza.read_local_manifest(raw, scope) == plaza.read_manifest(raw, package, version)
    with pytest.raises(AccountError, match="场景与难度"):
        plaza.read_local_manifest(raw, plaza.scope_for("phosphorescence", "nightmare"))


@pytest.mark.parametrize("raw, message", [(b"truncated", "已损坏"), (None, "不符合格式"),
                                          (b"[]", "不符合格式"), (b"{", "无法识别")])
def test_file_import_reports_a_bad_or_partial_file_in_the_ui_language(raw, message):
    if raw == b"truncated":
        data = raw
    else:
        blob = io.BytesIO()
        with zipfile.ZipFile(blob, "w") as z:
            z.writestr("other.json" if raw is None else plaza.MANIFEST_NAME, raw or b"{}")
        data = blob.getvalue()
    with pytest.raises(AccountError, match=message):
        plaza.read_local_manifest(data, plaza.scope_for("lady-of-misfortune", "nightmare"))
