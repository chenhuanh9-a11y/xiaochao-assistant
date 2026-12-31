"""Map markers share an identity with a specific mask; never infer it from a map number."""
import json
from pathlib import Path
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "experiments/qt_quick"), str(ROOT / "app")]
import map_landmarks as marks
from s1_android_route_registration import S1_CURRENT


def _native(row):
    return {key: row[key] for key in ("width", "height", "maskSha256")}


def _rows(table):
    for maps in table["modes"].values():
        for mid, floors in maps.items():
            for fid, row in floors.items():
                yield mid, fid, row


def test_all_current_floors_have_verified_bindings_and_reject_stale_art():
    data = marks.load_data()
    assert data["sourceVersion"] == "2.106.3194610"
    assert data["androidSourceSha256"] == "576da588a5c36f4b811aba6501d1a4bbe4c051f3c87379e7a2a7267fd594b23e"
    # The navigation registry also retains two retired identities for historical imports.
    assert set(S1_CURRENT) - {mid for mid, _, _ in _rows(data)} == {'106020', '107018'}
    assert {(mid, fid) for mid, fid, _ in _rows(data)} == {
        (mid, fid) for mid, (_, registered) in S1_CURRENT.items() for fid in registered
        if mid not in ('106020', '107018')
    }
    total = cart_count = 0
    for mid, fid, row in _rows(data):
        native = _native(row)
        digest = S1_CURRENT[mid][1][fid][1]
        assert marks.bound_entry(mid, fid, native) is row
        assert marks.bound_entry(mid, fid, dict(androidLayerMaskSha256=digest)) is row
        assert not marks.editor_items(mid, fid, dict(native, height=native["height"] + 1))
        assert not marks.editor_items(mid, fid, dict(native, maskSha256="0" * 64))
        assert not marks.bound_entry(mid, fid, dict(native, androidLayerMaskSha256="0" * 64))
        items = marks.editor_items(mid, fid, native)
        total += len(items)
        cart_count += sum(v["kind"] == "minecart" for v in items)
    assert (total, cart_count) == (964, 412)


def test_previous_reference_masks_keep_attachments_without_enabling_unknown_layers():
    legacy = json.loads(marks.PREVIOUS_FILE.read_bytes())
    assert legacy["sourceVersion"] == "2.105.3133558"
    different = missing = 0
    for mid, fid, old in _rows(legacy):
        active = marks.floor_entry(mid, fid)
        match = marks.bound_entry(mid, fid, _native(old))
        assert match is not None and _native(match) == _native(old)
        if not active or _native(old) != _native(active):
            assert match == old
            assert marks.bound_entry(mid, fid, dict(androidLayerMaskSha256=old["androidLayerMaskSha256"])) == old
            if active:
                different += 1
            else:
                missing += 1
        # Supplying a table explicitly must not mix it with unrelated bundled data.
        assert marks.bound_entry(mid, fid, _native(old), data=legacy) == old
    assert (different, missing) == (36, 6)
    assert marks.floor_entry("107022", "-1", data=legacy) is None


def test_107022_new_landmarks_are_display_only_and_cart_setting_works():
    row = marks.floor_entry("107022", "-1")
    items = marks.editor_items("107022", "-1", _native(row))
    assert len(items) == 3 and all(i["kind"] == "minecart" for i in items)
    assert not marks.select(items, marks.LandmarkPreferences(minecarts=False))
    assert marks.select(items, marks.LandmarkPreferences(rooms=False)) == items
    pixels = np.zeros((16, 16, 4), dtype=np.uint8)
    mask = np.zeros((row["height"], row["width"]), dtype=np.uint8)
    assert marks.decorate_bgra(pixels, "107022", "-1", mask) is pixels


def test_current_asset_error_keeps_prior_verified_table(monkeypatch, tmp_path):
    file = tmp_path / "unreadable.json"
    file.write_text('{"schema": "unknown"}', encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(marks, "DATA_FILE", file)
        assert marks.load_data()["sourceVersion"] == "2.105.3133558"
        assert marks.data_error()
        assert marks.floor_entry("107022", "-1") is None
    assert marks.load_data()["sourceVersion"] == "2.106.3194610"
    assert not marks.data_error()
