"""Build an offline QtIFW Setup from an existing verified Xingtu freeze.

No installation, app launch, registry write or production source relabeling.
Selected empty targets are claimed explicitly; support files stay in this run.
"""
from __future__ import annotations

import argparse
import filecmp
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
import zipfile

import build_qt_client as build
from rebuild_qt_installer import validate_managed_runtime_reuse
from probe_qtifw_lifecycle import write_xml

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "org.xingtu.qtifw.realtrial"
DATA_PACKAGE = "org.xingtu.qtifw.trialdata"


def qtifw_component_version(product_version, *, release):
    """Keep QtIFW's package revision independent from the public product version."""
    if not release:
        return "1.0.0"
    # The emergency 1.1.8 repair keeps the shipped product and executable
    # versions unchanged. QtIFW needs a higher package version to extract it
    # over an already installed 1.1.8 package.
    if product_version == "1.1.8":
        return "1.1.8.4"
    return product_version


def check_archive_inventory(prior_policy_path, compiled, inventory, program_copies=()):
    if program_copies:
        raise ValueError("Deduplicated program archives cannot be reused without their copy plan")
    prior_policy = json.loads(prior_policy_path.read_bytes())
    if prior_policy.get("payloadSource") != compiled or prior_policy.get("files") != inventory["files"]:
        raise ValueError("Prior trial archive inventory differs from this freeze")


def deduplicate_payload(output, inventory, support_root):
    """Store large identical files once; native Copy restores the original tree."""
    data = output / "packages" / PACKAGE / "data/program"
    canonical, copies = {}, []
    for source in sorted(support_root.rglob("*")):
        if source.is_file() and source.stat().st_size >= 65536:
            canonical.setdefault((source.stat().st_size, build.sha256(source)),
                ("@TargetDir@/_installer-support/" + source.relative_to(support_root).as_posix(), source))
    omitted = 0
    staged_aliases = []
    for name, row in sorted(inventory["files"].items()):
        if row["bytes"] < 65536:
            continue
        path = build._local_file(data, name)
        key = (row["bytes"], row["sha256"].lower())
        destination = "@TargetDir@/program/" + name
        if key not in canonical:
            canonical[key] = (destination, path)
            continue
        source_name, source_path = canonical[key]
        if not filecmp.cmp(path, source_path, shallow=False):
            raise ValueError("Staged duplicate differs from its inventory: " + name)
        copies.append([source_name, destination])
        staged_aliases.append(path)
        omitted += row["bytes"]
    # Only remove this invocation's staged names after the full plan is valid.
    # Frozen inputs (including inputs sharing an inode) remain untouched.
    for path in staged_aliases:
        path.unlink()
    return copies, dict(copiedProgramFiles=len(copies), omittedProgramBytes=omitted,
                        originalProgramFiles=len(inventory["files"]))


def build_upgrade_support(output, packages, config, ifw_bin, *, compression=9):
    """Use one identical program archive for native fresh and local update.

    Only repository metadata/tools enter the additional QRC. At update time
    QtIFW's own devtool reads the program archive out of the running Setup;
    native QtIFW verifies it against the repository metadata before extraction.
    """
    output, packages, config = map(Path, (output, packages, config))
    ifw_bin = Path(ifw_bin)
    boot = output / "upgrade-support/boot"
    boot.mkdir(parents=True)
    # Solid LZMA archive shrinks installerbase.exe + devtool.exe (~67 MB) to ~15 MB.
    import tarfile
    boot_archive = boot / "boot-tools.tar.xz"
    with tarfile.open(boot_archive, "w:xz", preset=6) as tf:
        for tool_name in ("installerbase.exe", "devtool.exe"):
            tf.add(ifw_bin / tool_name, arcname=tool_name)
    shutil.copy2(config / "controller.js", boot / "upgrade-controller.js")
    repository = boot / "repository"
    subprocess.run([str(ifw_bin / "repogen.exe"), "--compression", str(compression), "-p", str(packages), str(repository)],
        check=True)
    layout = []
    updates = ET.parse(repository / "Updates.xml").getroot()
    for package in updates.findall("PackageUpdate"):
        name, version = package.findtext("Name"), package.findtext("Version")
        for archive in filter(None, (package.findtext("DownloadableArchives") or "").split(",")):
            archive = archive.strip()
            if name not in {PACKAGE, DATA_PACKAGE} or archive not in {"program.7z", "_installer-support.7z"} or not version:
                raise ValueError("Unexpected native repository program archive")
            compiled = build._local_file(repository, name + "/" + version + archive)
            data = packages / name / "data"
            # These are this invocation's new staged inputs. Frozen sources
            # can be hard-linked: remove only the staged directory entries.
            staged_subdir = archive.removesuffix(".7z")
            program = data / staged_subdir
            if program.exists():
                if program.resolve() != (output / "packages" / name / "data" / staged_subdir).resolve():
                    raise ValueError("Staged program directory escaped this build")
                shutil.rmtree(program)
            shutil.copy2(compiled, data / archive)
            layout.append(dict(package=name, archive=version + archive,
                               repository=name + "/" + version + archive))
            compiled.unlink()  # Program bytes live once, in the native archive segment.
    (boot / "archive-layout.json").write_text(json.dumps(layout), encoding="utf-8")
    # QtIFW's -rcc replaces its default resource segment; it does not merge
    # extra --resources QRC entries. The persistent controller is updated via
    # the native component package and resolves helper support from its owner.
    subprocess.run([str(ifw_bin / "binarycreator.exe"), "-c", str(config / "config.xml"),
        "-p", str(packages), "-rcc"], cwd=boot, check=True)
    if not (boot / "update.rcc").is_file():
        raise ValueError("QtIFW binarycreator completed without update.rcc")
    return dict(repository="boot/repository", archiveSource="native-setup-component-archives",
        updateResource="boot/update.rcc", controller="boot/upgrade-controller.js",
        installerBase="boot/installerbase.exe", archiveLayout=layout)


def administrator_installer_base(ifw_bin, output):
    """Keep the official QtIFW engine and the release's existing Setup UAC level."""
    from PyInstaller.utils.win32.winmanifest import write_manifest_to_executable
    target = Path(output) / "installerbase-admin.exe"
    shutil.copy2(Path(ifw_bin) / "installerbase.exe", target)
    write_manifest_to_executable(str(target), build.qt_manifest("星图安装"))
    build.verify_administrator_manifest(target)
    return target


def stage_payload(stage, record, output, *, payload_stage=None, archive_from=None, ifw_bin=None):
    """Use the original installed inventory; exclude every active data plane."""
    from managed_base_resources import CANDIDATE
    compiled = validate_managed_runtime_reuse(stage, record, record["source"])
    inventory_path = build.write_installer_program_inventory(stage, record, output, record["source"])
    inventory = json.loads(inventory_path.read_bytes())
    data = output / "packages" / PACKAGE / "data/program"
    if archive_from:
        prior = json.loads(build._local_file(archive_from, "qtifw-build-record.json").read_bytes())
        binary = build._local_file(archive_from, Path(prior["setup"]).name)
        if (prior["payloadSource"] != compiled or prior["programFiles"] != len(inventory["files"])
                or binary.stat().st_size != prior["bytes"] or build.sha256(binary) != prior["sha256"]):
            raise ValueError("Prior trial archive source changed")
        check_archive_inventory(build._local_file(archive_from, "qtifw-trial-policy.json"), compiled, inventory,
                                prior.get("programCopies", []))
        dump = output / "archive-dump"
        subprocess.run([str(ifw_bin / "devtool.exe"), "dump", str(binary), str(dump)], check=True)
        archives = list((dump / "metadata" / PACKAGE).glob("*program.7z"))
        if len(archives) != 1:
            raise ValueError("Expected one original program archive")
        data.parent.mkdir(parents=True)
        shutil.copy2(archives[0], data.parent / "program.7z")
        return compiled, inventory
    data.mkdir(parents=True)
    for name, row in inventory["files"].items():
        if name.startswith(CANDIDATE + "/payload/"):
            original = name[len(CANDIDATE + "/payload/"):]
        else:
            original = name
        source = build._local_file(payload_stage, name) if payload_stage else build._local_file(stage, original)
        if source.stat().st_size != row["bytes"] or build.sha256(source) != row["sha256"]:
            raise ValueError("Frozen file changed during QtIFW staging: " + name)
        target = data / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if payload_stage:
            # Read-only build inputs only; native archives materialize regular
            # independent files. Never link an installed runtime/user directory.
            os.link(source, target)
        else:
            shutil.copy2(source, target)
        if build.sha256(target) != row["sha256"]:
            raise ValueError("QtIFW staged file differs: " + name)
    return compiled, inventory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-record", type=Path, required=True)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--ifw-bin", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--release", action="store_true", help="Portable distribution; no build-machine scope dependency")
    parser.add_argument("--payload-stage", type=Path, help="Reuse verified read-only staged build inputs on the same volume")
    parser.add_argument("--reuse-archive-from", type=Path, help="Reuse program archive from a hash-verified prior trial Setup; rebuild scripts/helper")
    parser.add_argument("--upgrade-capable", action="store_true",
        help="Compatibility flag: releases always contain native offline maintenance upgrade support")
    parser.add_argument("--seed-resource-packages", type=Path, action="append", default=[],
        help="Optional .xingtu-map base resource package(s) bundled into _installer-support/seed-resources/ for out-of-the-box seeding on install")
    parser.add_argument("--setup-name", type=str, default="",
        help="Optional custom Setup executable filename (e.g. 星图-1.1.13-内置全模式结构图-Setup.exe)")
    args = parser.parse_args()
    if args.upgrade_capable and not args.release:
        parser.error("--upgrade-capable requires --release")
    args.upgrade_capable = args.release
    if args.release and args.reuse_archive_from:
        parser.error("Release payload deduplication requires the original freeze or --payload-stage; compressed archive reuse is trial-only")
    if build._git("status", "--porcelain").strip():
        raise ValueError("Build from a clean committed checkout")
    installer_source = build.source_identity(build._git("rev-parse", "HEAD"))
    output = args.output.absolute()
    if output.exists():
        raise ValueError("QtIFW trial output must be new")
    from resource_transaction import _safe
    _safe(output)
    record = json.loads(args.build_record.read_bytes())
    packages = []
    output.mkdir(parents=True)
    compiled, inventory = stage_payload(args.stage, record, output, payload_stage=args.payload_stage,
        archive_from=args.reuse_archive_from, ifw_bin=args.ifw_bin)
    if args.release and compiled != installer_source["commit"]:
        raise ValueError("Release Setup and frozen program must use the same final source commit")
    seed_packages = []
    if args.seed_resource_packages:
        seed_dir = output / "packages" / PACKAGE / "data" / "_installer-support" / "seed-resources"
        seed_dir.mkdir(parents=True, exist_ok=True)
        for idx, raw_src in enumerate(args.seed_resource_packages):
            src = Path(raw_src).resolve(strict=True)
            if not src.is_file():
                raise ValueError(f"seed-resource-package-missing: {src}")
            import imported_resource_archive as irar
            with irar._open_archive(src) as (arch, _digest):
                manifest_entry = next(e for e in arch.infolist() if e.filename == "manifest.json")
                with arch.open(manifest_entry, "r") as mf:
                    manifest = json.loads(mf.read().decode("utf-8"))
            pkg_id = str(manifest["packageId"])
            res_ver = str(manifest["resourceVersion"])
            contexts = []
            for comp in manifest.get("components", []):
                if comp.get("type") == "recognition-base":
                    for ctx in comp.get("contexts", []):
                        contexts.append(f"{ctx['season']}:{ctx['mode']}")
            ascii_name = f"seed-{idx:02d}-{pkg_id}.xingtu-map"
            dst = seed_dir / ascii_name
            shutil.copy2(src, dst)
            seed_packages.append(dict(
                path=f"_installer-support/seed-resources/{ascii_name}",
                bytes=dst.stat().st_size,
                sha256=build.sha256(dst),
                packageId=pkg_id,
                resourceVersion=res_ver,
                contexts=sorted(set(contexts)),
            ))
    instance = uuid.uuid4().hex
    (output / "targets").mkdir()
    (output / ".qtifw-trial-scope").write_text(instance + "\n", encoding="ascii")
    policy = dict(scope=str(output), instance=instance, payloadSource=compiled, allowNewTargets=True, fullUninstall=True,
                  files=inventory["files"], faultsAllowed=not args.release, portable=args.release,
                  mapPackages=packages, seedResourcePackages=seed_packages)
    policy["localCacheDir"] = "xingtu-setup" if args.release else "xingtu-trial-" + instance
    if args.release:
        policy.pop("scope")
    policy_path = output / "qtifw-trial-policy.json"
    component_version = qtifw_component_version(record["version"]["version"], release=args.upgrade_capable)
    if args.upgrade_capable:
        policy.update(upgradeCapable=True, targetVersion=record["version"], packageVersion=component_version)
    policy_path.write_text(json.dumps(policy, ensure_ascii=False), encoding="utf-8")
    # Small asInvoker helper, independent of the application's administrator EXE.
    exclusions = ["--exclude-module", "numpy", "--exclude-module", "cv2"]
    if args.release:
        exclusions += ["--exclude-module", "PIL"]
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--console",
        "--name", "qtifw-trial-helper", "--paths", str(ROOT / "app"),
        "--exclude-module", "PySide6", *exclusions,
        "--distpath", str(output / "helper"), "--workpath", str(output / "helper-work"),
        "--specpath", str(output), "--add-data", str(policy_path) + ";.",
        str(ROOT / "tools/qtifw_trial_helper.py")], cwd=ROOT, check=True)
    helper_root = output / "helper/qtifw-trial-helper"
    helper = helper_root / "qtifw-trial-helper.exe"
    build.verify_invoker_manifest(helper)
    program_copies, deduplication = [], None
    if args.release:
        program_copies, deduplication = deduplicate_payload(output, inventory, helper_root)
    qrc = output / "trial.qrc"
    support_files = sorted(path.relative_to(helper_root).as_posix() for path in helper_root.rglob("*") if path.is_file())
    config = output / "config"
    meta = output / "packages" / PACKAGE / "meta"
    meta.mkdir()
    config.mkdir()
    shutil.copy2(build._local_file(args.stage, "_internal/" + build.BRAND_ICON), config / "xingtu.ico")
    shutil.copy2(build._local_file(args.stage, "_internal/assets/brand/xingtu-round.png"), config / "xingtu-window.png")
    scripts = ROOT / "tools/qtifw_trial"
    controller = (scripts / "controller.js").read_text(encoding="utf-8")
    controller = controller.replace("__SCOPE__", json.dumps("" if args.release else output.as_posix())).replace("__INSTANCE__", json.dumps(instance))
    controller = controller.replace("__SUPPORT_FILES__", json.dumps(support_files))
    # The persistent maintenance controller never needs the temporary archive
    # tools. The standalone Setup gets its list after repository generation.
    controller = controller.replace("__UPGRADE_FILES__", "[]")
    (config / "controller.js").write_text(controller, encoding="utf-8")
    shutil.copy2(scripts / "trial.qss", config / "trial.qss")
    shutil.copy2(scripts / "component.js", meta / "component.js")
    component_script = (meta / "component.js").read_text(encoding="utf-8")
    (meta / "component.js").write_text(component_script.replace("__PROGRAM_COPIES__", json.dumps(program_copies)), encoding="utf-8")
    shutil.copy2(scripts / "install-location.ui", meta / "install-location.ui")
    shutil.copy2(scripts / "existing-update.ui", meta / "existing-update.ui")
    shutil.copy2(scripts / "maintenance-repair.ui", meta / "maintenance-repair.ui")
    if args.release:
        for path in (config / "controller.js", meta / "component.js", meta / "install-location.ui"):
            text = path.read_text(encoding="utf-8").replace("星图试用版", "星图").replace("星图（试用版）", "星图")
            text = text.replace("测试安装操作未完成", "安装操作未完成").replace("本测试目录", "安装目录")
            text = text.replace("安装器试用向导", "安装向导").replace("本测试安装", "星图")
            text = text.replace("本试用版", "星图")
            path.write_text(text, encoding="utf-8")
    write_xml(meta / "package.xml", "Package", dict(DisplayName="星图",
        Description="星图桌面程序。", Version=component_version, ReleaseDate="2026-11-08",
        Default="true", Script="component.js", Dependencies=DATA_PACKAGE))
    package_tree = ET.parse(meta / "package.xml")
    interfaces = ET.SubElement(package_tree.getroot(), "UserInterfaces")
    ET.SubElement(interfaces, "UserInterface").text = "install-location.ui"
    ET.SubElement(interfaces, "UserInterface").text = "existing-update.ui"
    ET.SubElement(interfaces, "UserInterface").text = "maintenance-repair.ui"
    ET.indent(package_tree)
    package_tree.write(meta / "package.xml", encoding="utf-8", xml_declaration=True)
    data_meta = output / "packages" / DATA_PACKAGE / "meta"
    data_meta.mkdir(parents=True)
    data_script = (scripts / "data-component.js").read_text(encoding="utf-8")
    (data_meta / "data-component.js").write_text(data_script.replace("__SUPPORT_FILES__", json.dumps(support_files)), encoding="utf-8")
    write_xml(data_meta / "package.xml", "Package", dict(DisplayName="卸载清理",
        Description="彻底卸载时清理安装目录。", Version=component_version, Virtual="true",
        ReleaseDate="2026-11-08", Script="data-component.js"))
    write_xml(config / "config.xml", "Installer", dict(Name="星图安装器隔离试用 " + instance,
        Version="1.0.0", Title="星图（试用版）", Publisher="星图开发试用",
        TargetDir=str(output / "targets/trial"), MaintenanceToolName="trial-maintenance",
        RemoveTargetDir="true", AllowNonAsciiCharacters="true", AllowSpaceInPath="true",
        AllowRepositoriesForOfflineInstaller="false", SaveDefaultRepositories="false", PersistentLocalCache="false",
        LocalCacheDir=policy["localCacheDir"],
        ControlScript="controller.js", StyleSheet="trial.qss", WizardStyle="Modern",
        InstallerApplicationIcon="xingtu", InstallerWindowIcon="xingtu-window.png",
        WizardShowPageList="false", WizardDefaultWidth="680", WizardDefaultHeight="440"))
    # Include both IFW pages and Qt standard buttons. Explicit translations
    # also apply to the generated maintenance tool, independent of OS locale.
    tree = ET.parse(config / "config.xml")
    if args.release:
        for key, value in dict(Name="星图", Title="星图安装", Publisher="星图", Version=record["version"]["version"],
                               TargetDir="@HomeDir@/AppData/Local/Programs/星图").items():
            tree.getroot().find(key).text = value
    translations = ET.SubElement(tree.getroot(), "Translations")
    for name in ("ifw_zh_CN", "qt_zh_CN"):
        ET.SubElement(translations, "Translation").text = name
    ET.indent(tree)
    tree.write(config / "config.xml", encoding="utf-8", xml_declaration=True)
    default_setup_name = "星图-" + record["version"]["version"] + "-Setup.exe" if args.release else "Xingtu-QtIFW-Local-Trial-Setup.exe"
    setup = output / (args.setup_name.strip() if args.setup_name.strip() else default_setup_name)
    native_setup_record = None
    upgrade_files = []
    if args.upgrade_capable:
        native_setup_record = build_upgrade_support(output, output / "packages", config, args.ifw_bin)
        upgrade_root = output / "upgrade-support"
        upgrade_files = sorted(path.relative_to(upgrade_root).as_posix()
                               for path in upgrade_root.rglob("*") if path.is_file())
        standalone = (config / "controller.js").read_text(encoding="utf-8")
        standalone = standalone.replace("var nativeUpgradeFiles = [];",
                                        "var nativeUpgradeFiles = " + json.dumps(upgrade_files) + ";")
        (config / "controller.js").write_text(standalone, encoding="utf-8")
    resource = ET.Element("RCC")
    entries = ET.SubElement(resource, "qresource", prefix="/qtifw-trial")
    for name in support_files:
        ET.SubElement(entries, "file", alias=name).text = (helper_root / name).relative_to(output).as_posix()
    if upgrade_files:
        entries = ET.SubElement(resource, "qresource", prefix="/qtifw-upgrade")
        for name in upgrade_files:
            ET.SubElement(entries, "file", alias=name).text = (output / "upgrade-support" / name).relative_to(output).as_posix()
    ET.ElementTree(resource).write(qrc, encoding="utf-8", xml_declaration=True)
    base = administrator_installer_base(args.ifw_bin, output) if args.release else args.ifw_bin / "installerbase.exe"
    with (output / "binarycreator.log").open("wb") as log:
        subprocess.run([str(args.ifw_bin / "binarycreator.exe"), "--offline-only", "--compression", "9" if args.release else "3",
            "--resources", str(qrc), "-t", str(base),
            "-c", str(config / "config.xml"), "-p", str(output / "packages"), str(setup)],
            stdout=log, stderr=subprocess.STDOUT, check=True)
    if args.release:
        build.verify_administrator_manifest(setup)
    if build.source_identity(installer_source["commit"]) != installer_source:
        raise ValueError("Source changed during QtIFW build; preserve the candidate for inspection")
    result = dict(installerSource=installer_source["commit"], payloadSource=compiled,
        programFiles=len(inventory["files"]), instance=instance, root=str(output), setup=str(setup),
        bytes=setup.stat().st_size, sha256=build.sha256(setup), installed=False, published=False,
        portable=args.release, qtifwPackageVersion=component_version,
        compression=9 if args.release else 3, deduplication=deduplication, programCopies=program_copies,
        mapPackages=packages,
        runtimeEntry="Use --self-check or isolated --probe-output only; production IPC identity is unchanged")
    if args.upgrade_capable:
        result.update(nativeSetup=native_setup_record,
            bridgeMode="native-qtifw-offline-maintenance-handoff",
            setupType="QtIFW native offline Setup; no Inno wrapper or nested Setup")
    (output / "qtifw-build-record.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
