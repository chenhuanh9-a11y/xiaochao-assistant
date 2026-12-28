"""One-command foolproof release bundler for Xingtu PC client.

Automates:
1. Optional version.json bump (always increments numericVersion so QtIFW upgrades cleanly).
2. Targeted regression tests (pytest) + real client import verification of all bundled .xingtu-map packs.
3. Frozen production client build + Standard Setup + Bundled all-4-modes Setup.
4. Gathering ONLY final user-facing upload files into E:\\codex\\deliveries\\待上传-<version>\\.
5. Dry-run validating 更新公告-<version>.txt (never auto-publishes).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUILD_VENV_PYTHON = Path(r"E:\codex project\inno-redo-9-final-validation\work\build-venv\Scripts\python.exe")
DEFAULT_DOTNET_DIR = Path(r"E:\codex project\2026-11-09\full-csharp-validation\dotnet-sdk-10.0.403")
DEFAULT_IFW_BIN = Path(r"E:\codex\tools\qtifw-4.11.0\bin")
DEFAULT_RESOURCE_ROOT = Path(r"E:\codex\temp\xingtu-1.1.21-resources")
DEFAULT_RESOURCE_INV = Path(r"E:\codex\temp\xingtu-1.1.21-resource-inventory.json")
DEFAULT_SEED_DIR = Path(r"E:\codex\deliveries\星图-结构包-非嵌套-2.106.3194610")
DEFAULT_SEED_PACKS = (
    "星图-磷光症-噩梦-结构包-2.106.3194610.xingtu-map",
    "星图-磷光症-困难-结构包-2.106.3194610.xingtu-map",
    "星图-厄运之女-噩梦-结构包-2.106.3194610.xingtu-map",
    "星图-厄运之女-困难-结构包-2.106.3194610.xingtu-map",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def _bump_version_json(new_version: str) -> dict:
    vp = ROOT / "version.json"
    doc = json.loads(vp.read_text(encoding="utf-8"))
    if doc.get("version") != new_version:
        parts = [int(x) for x in str(doc["numericVersion"]).split(".")]
        parts[-1] += 1
        doc["version"] = new_version
        doc["displayVersion"] = new_version
        doc["numericVersion"] = ".".join(str(x) for x in parts)
        vp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return doc


def _verify_seed_packs(seed_packs: list[Path]) -> None:
    for p in (ROOT / "app", ROOT / "experiments" / "qt_quick", ROOT):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    from PySide6.QtCore import QCoreApplication, QUrl
    import client_paths as cp
    import imported_resource_catalog as irc
    from client_imported_providers import build_imported_engine_factories, SUPPORTED_CAPABILITIES
    import client_imported_resources as cir

    app = QCoreApplication.instance() or QCoreApplication([])

    class _Lease:
        def acquireResourceLease(self):
            return object()
        def releaseResourceLease(self, lease):
            pass

    with tempfile.TemporaryDirectory(prefix="xingtu-seed-verify-") as td:
        sb = Path(td) / "sandbox"
        sb.mkdir()
        paths = cp.RuntimePaths(sb, False)
        resolver = irc.ResourceResolver(paths.imported_resource_root, supported_capabilities=SUPPORTED_CAPABILITIES)
        providers = build_imported_engine_factories(resolver, paths)
        svc = cir.ImportedResourceService(resolver, paths=paths, engine_factories=providers)
        svc.setLeaseProvider(_Lease())
        try:
            for pack in seed_packs:
                errs = []
                svc.errorReported.connect(lambda e: errs.append(e))
                svc.importArchive(QUrl.fromLocalFile(str(pack)).toString())
                t0 = time.time()
                while svc.busy and time.time() - t0 < 45:
                    app.processEvents()
                    time.sleep(0.02)
                app.processEvents()
                svc.errorReported.disconnect()
                if errs:
                    raise RuntimeError(f"内置结构包导入自检失败（{pack.name}）：{errs}")
        finally:
            svc.shutdown()


def _run(cmd: list[str], *, env: dict | None = None, cwd: Path = ROOT) -> None:
    print(">>>", " ".join(str(x) for x in cmd), flush=True)
    subprocess.run(cmd, cwd=str(cwd), env=env, check=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="One-command foolproof Xingtu release builder.")
    parser.add_argument("--version", required=True, help="Target version (e.g. 1.1.21)")
    parser.add_argument("--notes", type=Path, default=None, help="Optional release notes .txt file to copy & preview-validate")
    parser.add_argument("--extra-upload", type=Path, action="append", default=[], help="Extra files to copy into 待上传-<version>")
    parser.add_argument("--seed-dir", type=Path, default=DEFAULT_SEED_DIR)
    parser.add_argument("--resource-root", type=Path, default=DEFAULT_RESOURCE_ROOT)
    parser.add_argument("--resource-inventory", type=Path, default=DEFAULT_RESOURCE_INV)
    parser.add_argument("--upload-dir", type=Path, default=None, help="Override 待上传-<version> directory")
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--skip-seed-verify", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Only run checks without invoking PyInstaller/QtIFW")
    args = parser.parse_args(argv)

    vdoc = _bump_version_json(args.version)
    version = vdoc["version"]
    seed_packs = [args.seed_dir / name for name in DEFAULT_SEED_PACKS]
    for sp in seed_packs:
        if not sp.is_file():
            raise FileNotFoundError(f"缺少内置结构包：{sp}")

    if not args.skip_tests:
        _run([sys.executable, "-m", "pytest", "tests/test_client_resource_batch.py", "tests/test_imported_structure_route_plaza.py", "tests/test_android_native_planner.py", "-q"])

    if not args.skip_seed_verify:
        print(">>> 正在用真实客户端导入流程校验 4 个内置结构包…", flush=True)
        _verify_seed_packs(seed_packs)
        print(">>> 4 个内置结构包全部导入自检通过。", flush=True)

    if args.dry_run:
        print(json.dumps({"dryRun": True, "version": vdoc, "seedPacks": [p.name for p in seed_packs]}, ensure_ascii=False, indent=2))
        return 0

    env = dict(os.environ)
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "safe.directory"
    env["GIT_CONFIG_VALUE_0"] = "*"
    env["PATH"] = f"{DEFAULT_DOTNET_DIR};{DEFAULT_IFW_BIN};{env.get('PATH', '')}"
    if not env.get("NUGET_PACKAGES"):
        nuget_link = Path(r"C:\Users\Administrator\.nuget\packages")
        if nuget_link.exists():
            env["NUGET_PACKAGES"] = str(nuget_link.resolve())

    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(ROOT), env=env, text=True).strip()
    short_sha = sha[:12]
    stage_dir = ROOT / "dist" / f"v{version}-stage"
    rel_dir = Path(r"E:\codex\releases") / f"xingtu-{version}-{short_sha}"
    bundled_dir = Path(r"E:\codex\releases") / f"xingtu-{version}-{short_sha}-bundled"
    py_exe = str(DEFAULT_BUILD_VENV_PYTHON if DEFAULT_BUILD_VENV_PYTHON.is_file() else sys.executable)

    _run([
        py_exe, "tools/build_qt_client.py",
        "--instance", "production",
        "--source-commit", sha,
        "--resource-root", str(args.resource_root),
        "--resource-inventory", str(args.resource_inventory),
        "--stage-only",
        "--output-dir", str(stage_dir),
    ], env=env)

    std_name = f"星图-{version}-Setup.exe"
    bundled_name = f"星图-{version}-内置全模式结构包-Setup.exe"
    _run([
        py_exe, "tools/build_qtifw_trial.py",
        "--build-record", str(stage_dir / "build-record.json"),
        "--stage", str(stage_dir / "freeze" / "星图"),
        "--ifw-bin", str(DEFAULT_IFW_BIN),
        "--output", str(rel_dir),
        "--release",
        "--setup-name", std_name,
    ], env=env)

    seed_args = []
    for sp in seed_packs:
        seed_args.extend(["--seed-resource-packages", str(sp)])
    _run([
        py_exe, "tools/build_qtifw_trial.py",
        "--build-record", str(stage_dir / "build-record.json"),
        "--stage", str(stage_dir / "freeze" / "星图"),
        "--ifw-bin", str(DEFAULT_IFW_BIN),
        "--output", str(bundled_dir),
        "--release",
        "--setup-name", bundled_name,
        *seed_args,
    ], env=env)

    shutil.copy2(bundled_dir / bundled_name, rel_dir / bundled_name)

    upload_dir = args.upload_dir or (Path(r"E:\codex\deliveries") / f"待上传-{version}")
    upload_dir.mkdir(parents=True, exist_ok=True)
    uploaded = []
    for src_f in [rel_dir / std_name, rel_dir / bundled_name, *args.extra_upload]:
        dst_f = upload_dir / src_f.name
        shutil.copy2(src_f, dst_f)
        uploaded.append(dict(name=dst_f.name, bytes=dst_f.stat().st_size, sha256=_sha256_file(dst_f)))

    if args.notes and args.notes.is_file():
        dst_notes = rel_dir / f"更新公告-{version}.txt"
        shutil.copy2(args.notes, dst_notes)
        _run([sys.executable, "tools/publish_windows_notice.py", "--installer", str(rel_dir / std_name), "--notes", str(dst_notes)], env=env)

    print(json.dumps({"version": version, "releaseDir": str(rel_dir), "uploadDir": str(upload_dir), "files": uploaded}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
