"""A publication may reuse a mode package. Delayed downloads cannot undo later commits."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from account_service import AccountError
from custom_maps import GalleryStore, RouteError
import route_plaza as plaza
from route_scopes import SCOPES


def drawing(x):
    return {"m": {"points": [dict(x=x, y=20, floor="1", kind="via", color="#63CAFF")]}}


def origin(publication, package, *, work="w"):
    return dict(workId=work, versionId=f"v{publication}", revision=package, workRevision=publication)


def installed(tmp_path):
    return GalleryStore(tmp_path / "store.json", tmp_path / "no-default")


@pytest.mark.parametrize("scope", list(SCOPES.values()), ids=lambda item: item.id)
def test_publication_number_comes_from_list_and_package_number_from_manifest(scope, monkeypatch):
    row = dict(id="v2", work_id="w", revision=2, content_kind=plaza.CONTENT_KIND, status="approved",
               scenario=scope.scenario, modes=[scope.mode], **{scope.mode + "_map_count": 1})
    route = plaza.parse_summary(row, scope_id=scope.id)
    assert route.scope.id == scope.id
    monkeypatch.setattr(plaza, "download", lambda *args: (dict(revision=5), {}))
    monkeypatch.setattr(plaza, "convert_manifest", lambda *args: (drawing(30), dict(maps=1)))
    _, _, source, _ = plaza.prepare_install(None, SimpleNamespace(available=True), route)
    assert source["workRevision"] == 2 and source["revision"] == 5
    assert route.work_revision_delta(origin(1, 5)) > 0
    assert route.work_revision_delta(origin(3, 1)) < 0
    assert route.work_revision_delta(source) == 0
    assert route.work_revision_delta(dict(workId="w", revision=10)) == 0
    assert route.work_revision_delta(origin(1, 5, work="other")) == 0


@pytest.mark.parametrize("stale", [
    origin(1, 1), origin(2, 8), origin(2, 10),
    dict(origin(3, 8), versionId="conflicting-id"),
    dict(origin(3, 8), workRevision=0),
    dict(origin(3, 8), workRevision="3"), origin(3, 7), origin(3, 9),
])
def test_older_or_contradictory_response_never_changes_disk(tmp_path, stale, monkeypatch):
    store = installed(tmp_path)
    gid = store.install_plaza("current", drawing(30), origin(3, 8))
    before = store.path.read_bytes()
    count = store.revision
    monkeypatch.setattr(plaza, "prepare_install", lambda *args: ("delayed", drawing(10), stale, {}))
    with pytest.raises(AccountError, match="保留"):
        plaza.install(None, None, store, None)
    assert store.path.read_bytes() == before and store.revision == count
    reopened = installed(tmp_path)
    assert reopened.source(gid) == origin(3, 8)
    assert reopened.readonly(gid) and reopened.route(gid, "m")[0]["x"] == 30


def test_migration_is_lazy_and_does_not_compare_a_package_with_a_publication(tmp_path):
    store = installed(tmp_path)
    old = dict(workId="w", versionId="v2", revision=8)
    gid = store.install_plaza("legacy", drawing(30), old)
    before = store.path.read_bytes()
    store = installed(tmp_path)
    assert store.source(gid) == old and store.path.read_bytes() == before
    with pytest.raises(RouteError, match="保留"):
        store.install_plaza("older", drawing(20), origin(1, 7))
    assert store.path.read_bytes() == before
    assert store.install_plaza("new name", drawing(30), origin(3, 8)) == gid
    assert installed(tmp_path).source(gid) == origin(3, 8)
    assert "source" not in store.export(gid)


def test_repair_reuse_and_author_restore_keep_the_profile_and_other_work(tmp_path):
    store = installed(tmp_path)
    gid = store.install_plaza("current", drawing(30), origin(3, 8))
    other = store.install_plaza("other", drawing(50), origin(1, 1, work="w2"))
    assert store.install_plaza("repair", drawing(30), origin(3, 8)) == gid
    assert store.install_plaza("metadata only", drawing(30), origin(4, 8)) == gid
    assert store.install_plaza("intentional restore", drawing(10), origin(5, 1)) == gid
    reopened = installed(tmp_path)
    assert reopened.route(gid, "m")[0]["x"] == 10 and reopened.source(gid) == origin(5, 1)
    assert reopened.route(other, "m")[0]["x"] == 50 and reopened.readonly(gid)
    before = reopened.path.read_bytes()
    with pytest.raises(RouteError, match="保留"):
        reopened.install_plaza("late publication", drawing(30), origin(4, 8))
    assert reopened.path.read_bytes() == before
