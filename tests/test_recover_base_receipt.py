"""Missing receipt recovery must not become an overwrite path."""
import hashlib
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "experiments/qt_quick")]
import imported_resource_archive as archive
from test_client_resource_batch import package


@pytest.mark.parametrize("scenario", [
    "exact", "corrupt", "missing", "unexpected", "unexpected-dir", "extra-root",
    "existing-receipt", "no-admission", "not-opted-in", "cancel", "race", "route",
])
def test_missing_receipt(tmp_path, monkeypatch, scenario):
    path = tmp_path / "fixture.zip"
    root = tmp_path / "private"
    components = {"recognition-base":{"n":1}, "controls-profile":{"n":2}}
    if scenario == "route":
        components = {"display":{"n":3}}
    digest = package(path, "fixture", components)
    archive.save_archive(path, root)
    target = root / "packages" / "fixture" / "v1"
    receipt = target / "manifest.json"
    receipt.unlink()
    payload = target / "data" / next(iter(components)) / "index.json"
    if scenario == "corrupt":
        payload.write_bytes(b"!" * payload.stat().st_size)
    elif scenario == "missing":
        payload.unlink()
    elif scenario == "unexpected":
        (payload.parent / "notes").write_bytes(b"user")
    elif scenario == "unexpected-dir":
        (payload.parent / "notes").mkdir()
    elif scenario == "extra-root":
        (target / "notes").write_bytes(b"user")
    elif scenario == "existing-receipt":
        receipt.write_bytes(b"invalid")
    elif scenario == "race":
        rename = archive.resource_transaction.rename_no_replace
        def competing_writer(src, dst):
            assert dst == receipt
            receipt.write_bytes(b"other")
            return rename(src, dst)
        monkeypatch.setattr(archive.resource_transaction, "rename_no_replace", competing_writer)
    stop = []
    if scenario == "cancel":
        verify = archive.packages.PackageView._validate_data_tree
        def stop_after_verification(folder, *args):
            verify(folder, *args)
            if folder == target / "data":
                stop.append(True)
        monkeypatch.setattr(archive.packages.PackageView, "_validate_data_tree", staticmethod(stop_after_verification))

    def files():
        return {p:(p.stat().st_ino, p.read_bytes()) for p in target.rglob("*") if p.is_file()}

    before = files()
    def retry():
        return archive.save_archive(path, root, cancelled=lambda: bool(stop),
            validate_components=None if scenario == "no-admission" else lambda views: None,
            repair_missing_base_manifest=scenario != "not-opted-in")
    if scenario == "exact":
        assert retry().status == "already-saved"
        assert hashlib.sha256(receipt.read_bytes()).hexdigest() == digest
        assert retry().status == "already-saved"
    else:
        with pytest.raises(archive.files.ImportRejected) as caught:
            retry()
        code = str(getattr(caught.value, "code", caught.value))
        if scenario == "cancel":
            assert stop and "cancel" in code
        else:
            assert "version-conflict" in code
    after = files()
    if scenario == "race":
        assert after.pop(receipt)[1] == b"other"
    if scenario == "exact":
        after.pop(receipt)
    assert before == after
    assert not list((root / "staging").iterdir())
