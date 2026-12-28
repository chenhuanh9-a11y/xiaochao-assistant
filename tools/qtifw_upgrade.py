"""Offline QtIFW upgrade adapter; native components retain file ownership.

The native Setup invokes this adapter. The pending record prevents startup
after native update failure; old files are copied before QtIFW can undo them.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET

from resource_transaction import _safe, _assert_resource_transactions_ready, resource_write_lock, rename_no_replace
from resource_locations import installed_resource_root

PENDING = "work/pending-installer-upgrade.json"
PACKAGE = "org.xingtu.qtifw.realtrial"
DATA_PACKAGE = "org.xingtu.qtifw.trialdata"
PREVIOUS_VERSIONS = frozenset({"1.1.2", "1.1.3", "1.1.4", "1.1.5", "1.1.6", "1.1.7", "1.1.8", "1.1.9", "1.1.10"})


def _parse_semver(value):
    if not isinstance(value, str):
        return None
    parts = value.strip().split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def _admitted_upgrade_version(installed_version, target_version):
    if installed_version in PREVIOUS_VERSIONS or installed_version == target_version:
        return True
    inst = _parse_semver(installed_version)
    tgt = _parse_semver(target_version)
    return inst is not None and tgt is not None and (1, 1, 2) <= inst <= tgt
BRAND_MIGRATIONS = frozenset({"_internal/assets/brand/xingtu.ico", "_internal/assets/brand/xingtu-round.png"})
SAME_VERSION_REPAIR_VERSION = "1.1.8"
SAME_VERSION_REPAIR_SOURCE = "d8f195861f950ac809c3f4465493f3f42da671b1"
SAME_VERSION_REPAIR_SOURCES = frozenset({SAME_VERSION_REPAIR_SOURCE,
    "1925b5cb7b874c04f35f310ad51c99a51d5c56bd",
    "c16d45f46ea22c26f3b2ca942fb19a5a5fbdeec2",
    "fb27ee468a58e25018f42f8250fc182a4a1a0811"})


def _windows_io_path(path):
    """Add the Windows extended prefix when ordinary Win32 paths are near MAX_PATH.

    Keep lexical paths unchanged for normal operations. Long backup paths use
    ``\\\\?\\`` so their file I/O does not depend on LongPathsEnabled or the
    executable manifest. UNC paths use the corresponding extended UNC form.
    """
    path = Path(path)
    if os.name != "nt":
        return path
    value = os.fspath(path)
    if value.startswith("\\\\?\\"):
        return path
    absolute = os.path.abspath(value)
    # Leave enough headroom for callers that create a child under this path.
    if len(absolute) < 248:
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def _safe_io_path(path):
    """Reparse-check a path, using an extended spelling for long Windows I/O."""
    path = Path(path)
    # Do not let abspath normalization erase a lexical traversal before the
    # established reparse checks inspect it. Callers may still use _safe's
    # original short-path behavior for such inputs.
    if os.name == "nt" and ".." in path.parts:
        _safe(path)
        return path
    result = _windows_io_path(path)
    _safe(result)
    return result


def _component_version(policy):
    """QtIFW package version, separate from the public product version."""
    return policy.get("packageVersion", policy["targetVersion"]["version"])


def _installed_resource_root(target):
    """Use this installation's user-owned resources beside its executable."""
    root = _safe(installed_resource_root(Path(target) / "program"))
    if root.exists() and not root.is_dir():
        raise ValueError("upgrade-installed-resource-root-invalid")
    return root


def _installed_catalog_ready(root):
    # These are the independent catalog's own transaction markers. An admitted
    # native program marker never authorizes ignoring either resource writer.
    for name, code in (("pending-catalog.json", "resource-catalog-recovery-required"),
                       ("pending-removal.json", "resource-removal-recovery-required")):
        if _safe(root / "transactions" / name).exists():
            raise ValueError(code)


@contextmanager
def _installed_resource_lease(target):
    from resource_transaction import resource_read_lock
    root = _installed_resource_root(target)
    if root.exists():
        with resource_read_lock(root):
            _installed_catalog_ready(root)
            yield
    else:
        # Program-only Setup does not create, seed, own or delete this plane.
        yield


def _native_start(command, **kwargs):
    """Make Windows loader failures return to this CLI instead of waiting on UI.

    Only the thread creating this child
    temporarily adds SEM_FAILCRITICALERRORS; no process/system setting changes.
    """
    if os.name != "nt":
        return subprocess.Popen(command, **kwargs)
    import ctypes
    from ctypes import wintypes as wt
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetThreadErrorMode.argtypes = []
    api.GetThreadErrorMode.restype = wt.DWORD
    api.SetThreadErrorMode.argtypes = [wt.DWORD, ctypes.POINTER(wt.DWORD)]
    api.SetThreadErrorMode.restype = wt.BOOL
    previous = api.GetThreadErrorMode()
    if not api.SetThreadErrorMode(previous | 1, None):
        raise ctypes.WinError(ctypes.get_last_error())
    child = None
    try:
        child = subprocess.Popen(command, **kwargs)
        return child
    finally:
        if not api.SetThreadErrorMode(previous, None):
            if child is not None:
                # The caller still owns its resource leases. Do not let it
                # publish a retryable failure while native work is alive.
                # Drain captured output as well, so pipe buffers cannot block
                # the owned child's natural exit.
                with child:
                    child.communicate()
            raise ValueError("native-launch-error-mode-restoration-failed")


def _read(path):
    path = _safe_io_path(Path(path))
    if not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("upgrade-record-unavailable:" + path.name)
    return json.loads(path.read_bytes())


def _write(path, data):
    path = _safe_io_path(Path(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = _safe_io_path(path.with_name(path.name + "." + uuid.uuid4().hex + ".new"))
    with temporary.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _identity(target):
    info = target.stat()
    return [info.st_dev, info.st_ino]


def pending(policy, target):
    from qtifw_trial_helper import OWNER, scoped
    target = scoped(policy, target)
    path = _safe(target / "program" / PENDING)
    if not path.exists():
        return None
    record = _read(path)
    if (record.get("schema") != "xingtu-qtifw-upgrade-v1"
            or record.get("instance") != policy["instance"]
            or record.get("payloadSource") != policy["payloadSource"]
            or record.get("target") != str(target)
            or record.get("rootIdentity") != _identity(target)
            or record.get("stage") not in {"backing-up", "prepared", "native-in-progress", "native-complete"}):
        raise ValueError("upgrade-pending-context-mismatch")
    owner = _read(target / OWNER)
    current = (owner.get("instance"), owner.get("payloadSource"))
    previous = record["previousOwner"]
    if current not in {(previous["instance"], previous["payloadSource"]),
                       (policy["instance"], policy["payloadSource"])}:
        raise ValueError("upgrade-pending-owner-mismatch")
    backup = Path(record["backup"])
    if len(backup.parts) != 2 or backup.parts[0] != "recovery-files" or uuid.UUID(backup.parts[1]).hex != backup.parts[1]:
        raise ValueError("upgrade-backup-path-invalid")
    _safe(target / backup)
    return record


def accepts_previous_owner(policy, target, owner):
    if not policy.get("upgradeCapable"):
        return False
    record = pending(policy, target)
    return record is not None and owner == record["previousOwner"]


def _versions(target):
    path = _safe_io_path(target / "components.xml")
    if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("qtifw-component-record-unavailable")
    tree = ET.parse(path)
    return {p.findtext("Name"): p.findtext("Version") for p in tree.findall("Package")}


def _matches(path, row):
    path = _safe_io_path(path)
    if not path.exists():
        return False
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("program-object-not-exclusive-file")
    if info.st_size != row["bytes"]:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == row["sha256"]


def _brand_adoptions(policy, target, old):
    """Recognize only active brand copies declared by the verified old bundle."""
    from qtifw_trial_helper import owned_program
    collisions = {name: path for name, path, _ in owned_program(policy, target) if name not in old["files"]}
    if not collisions:
        return {}
    if collisions.keys() - BRAND_MIGRATIONS:
        raise ValueError("unowned-upgrade-program-collision:" + sorted(collisions.keys() - BRAND_MIGRATIONS)[0])
    from managed_base_resources import CANDIDATE, _manifest
    manifest_name = CANDIDATE + "/manifest.json"
    manifest_path = target / "program" / manifest_name
    if manifest_name not in old["files"] or not _matches(manifest_path, old["files"][manifest_name]):
        raise ValueError("unowned-upgrade-program-collision:" + sorted(collisions)[0])
    rows = {row["path"]: row for row in _manifest(manifest_path)["files"]}
    adopted = {}
    for name, active in collisions.items():
        row = rows.get(name)
        expected = {key: row[key] for key in ("bytes", "sha256")} if row else None
        candidate = CANDIDATE + "/payload/" + name
        if (expected is None or old["files"].get(candidate) != expected
                or not _matches(target / "program" / candidate, expected) or not _matches(active, expected)):
            raise ValueError("unowned-upgrade-program-collision:" + name)
        adopted[name] = expected
    return adopted


def _retry_program(policy, target, record):
    """A native marker permits only absent, old, or exact new program bytes."""
    from qtifw_trial_helper import owned_program
    old = record["previousPolicy"]
    adopted = record.get("adoptedBrandFiles", {})
    # Native UNDO may already have removed the old candidate. The checked
    # backup retains its manifest/payload proof and the adopted active copies.
    if _brand_adoptions(policy, target / record["backup"], old) != adopted:
        raise ValueError("upgrade-brand-backup-context-mismatch")
    previous = dict(old["files"], **adopted)
    combined = dict(previous, **policy["files"])
    for name, path, _ in owned_program(dict(files=combined), target):
        if not any(_matches(path, row) for row in (previous.get(name), policy["files"].get(name)) if row is not None):
            raise ValueError("upgrade-intermediate-program-byte-mismatch:" + name)


def _old_install(policy, target, *, verify_files=True):
    from qtifw_trial_helper import OWNER, bound_owner, verify_program
    old = _read(target / "_installer-support/_internal/qtifw-trial-policy.json")
    if not (old.get("portable") is True and old.get("fullUninstall") is True
            and old.get("allowNewTargets") is True and isinstance(old.get("files"), dict)):
        raise ValueError("unsupported-qtifw-installation")
    _, owner = bound_owner(old, target)
    profile = _read(target / "program/_internal/installation-profile.json")
    report = _read(target / "program/release-report.json")
    if (owner.get("phase") != "complete" or profile.get("product") != "星图"
            or profile.get("installerInstance", {}).get("id") != "production"
            or profile["installerInstance"].get("appId") != "D04394A0-DACE-4FF9-874D-3DCB43EE53D1"
            or profile.get("sourceCommit") != old.get("payloadSource")
            or report.get("sourceCommit") != old.get("payloadSource")
            or not _admitted_upgrade_version(report.get("displayVersion"), policy["targetVersion"]["displayVersion"])):
        raise ValueError("unsupported-upgrade-source")
    if report["displayVersion"] == policy["targetVersion"]["displayVersion"] and (old["payloadSource"] != policy["payloadSource"]
            or old["instance"] != policy["instance"]):
        # Admit only the recorded delivered 1.1.8 builds, after the same original
        # owner/profile/report/file checks as an ordinary native upgrade.
        if ((policy["targetVersion"]["version"], policy["targetVersion"]["displayVersion"])
                != (SAME_VERSION_REPAIR_VERSION, SAME_VERSION_REPAIR_VERSION)
                or old["payloadSource"] not in SAME_VERSION_REPAIR_SOURCES):
            raise ValueError("different-same-version-installation")
    maintenance = _safe(target / "trial-maintenance.exe")
    if not maintenance.is_file() or maintenance.stat().st_nlink != 1:
        raise ValueError("qtifw-maintenance-unavailable")
    versions = _versions(target)
    if not {PACKAGE, DATA_PACKAGE} <= versions.keys():
        raise ValueError("unsupported-qtifw-components")
    # Discovery can shortlist by verified owner/profile/component metadata.
    # Actual admission validates exclusive-file safety (no symlinks/hardlinks)
    # via owned_program, while allowing missing or AV-altered old program files
    # to be repaired cleanly by the incoming upgrade. User data under
    # program/work and installed resource catalogs remain strictly protected.
    if verify_files:
        try:
            verify_program(old, target)
        except ValueError as error:
            msg = str(error)
            if msg != "program-incomplete" and not msg.startswith("program-byte-mismatch:"):
                raise
    adopted = _brand_adoptions(policy, target, old) if verify_files else {}
    return old, owner, adopted


def check(policy, target):
    from qtifw_trial_helper import OWNER, check_target, scoped
    if not policy.get("upgradeCapable"):
        raise ValueError("upgrade-not-included")
    target = scoped(policy, target)
    _installed_catalog_ready(_installed_resource_root(target))
    if not _safe(target / OWNER).exists():
        check_target(policy, target)
        return dict(mode="fresh", target=str(target))
    record = pending(policy, target)
    if record is None:
        owner = _read(target / OWNER)
        if (owner.get("instance") == policy["instance"] and owner.get("payloadSource") == policy["payloadSource"]
                and owner.get("phase") == "installing" and not _safe(target / "trial-maintenance.exe").exists()):
            # Preserve the original same-Setup first-install recovery: native
            # prepare quarantines its partial files before extracting again.
            check_target(policy, target)
            return dict(mode="fresh", target=str(target), recovery=True)
        _old_install(policy, target)
    elif record["stage"] in {"backing-up", "prepared"}:
        # No native work has started: retry must retain the first admission's
        # old-byte and new-only collision protections, including late arrivals.
        previous_policy, previous_owner, adopted = _old_install(policy, target)
        if (previous_policy != record["previousPolicy"] or previous_owner != record["previousOwner"]
                or adopted != record.get("adoptedBrandFiles", {})):
            raise ValueError("upgrade-pre-native-source-changed")
    else:
        _retry_program(policy, target, record)
    return dict(mode="update", target=str(target), recovery=record is not None)


def _copy_checked(source, destination, expected=None):
    source, destination = _safe_io_path(source), _safe_io_path(destination)
    source_info = source.stat()
    if source_info.st_nlink != 1 or not stat.S_ISREG(source_info.st_mode):
        raise ValueError("upgrade-source-not-exclusive-file")
    if expected and source_info.st_size != expected["bytes"]:
        raise ValueError("upgrade-backup-source-changed")
    data = source.read_bytes()
    if expected and (len(data) != expected["bytes"] or hashlib.sha256(data).hexdigest() != expected["sha256"]):
        raise ValueError("upgrade-backup-source-changed")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if destination.read_bytes() != data:
            raise ValueError("upgrade-backup-conflict")
    else:
        # A temporary based on destination.name can exceed MAX_PATH even when
        # the final backup path fits. Keep it short and in the same directory
        # so the existing exclusive-create/no-replace publication stays atomic.
        temporary = _safe_io_path(destination.with_name(".qtifw-" + uuid.uuid4().hex + ".new"))
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        rename_no_replace(temporary, destination)
    if destination.read_bytes() != data:
        raise ValueError("upgrade-backup-verification-failed")


def _prepare(policy, target):
    from qtifw_trial_helper import OWNER
    record = pending(policy, target)
    if record is None:
        old, owner, adopted = _old_install(policy, target)
        from game_startup_watcher import control
        from game_startup_win32 import Windows
        state = control("--status", target / "program", Windows())
        if state not in {0, 10}:
            raise ValueError("upgrade-watcher-state-unavailable:" + str(state))
        record = dict(schema="xingtu-qtifw-upgrade-v1", instance=policy["instance"],
            payloadSource=policy["payloadSource"], target=str(target), rootIdentity=_identity(target),
            previousOwner=owner, previousPolicy=old, adoptedBrandFiles=adopted,
            backup="recovery-files/" + uuid.uuid4().hex,
            stage="backing-up", watcherWasEnabled=state == 10)
        _write(target / "program" / PENDING, record)
    if record["stage"] == "backing-up":
        backup = target / record["backup"]
        previous = dict(record["previousPolicy"]["files"], **record.get("adoptedBrandFiles", {}))
        for name, expected in previous.items():
            source = target / "program" / name
            if not _safe(source).exists():
                continue
            _copy_checked(source, backup / "program" / name)
        for name in (OWNER, "components.xml", "trial-maintenance.exe", "trial-maintenance.dat", "trial-maintenance.ini"):
            source = _safe(target / name)
            if source.is_file():
                _copy_checked(source, backup / name)
        record["stage"] = "prepared"
        _write(target / "program" / PENDING, record)
    return record


def _native_complete(policy, target, *, maintenance_check=False):
    from qtifw_trial_helper import verify_program
    verify_program(policy, target)
    wanted = _component_version(policy)
    versions = _versions(target)
    if any(versions.get(name) != wanted for name in (PACKAGE, DATA_PACKAGE)):
        raise ValueError("qtifw-update-component-version-incomplete")
    for name in ("trial-maintenance.exe", "trial-maintenance.dat"):
        if not _safe(target / name).is_file():
            raise ValueError("qtifw-update-maintenance-incomplete")
    if maintenance_check:
        env = dict(os.environ, XINGTU_QTIFW_VERIFY_MAINTENANCE="1")
        env.pop("XINGTU_QTIFW_UPGRADE_SUPPORT", None)
        env.pop("XINGTU_QTIFW_UPGRADE_BASE", None)
        env.pop("XINGTU_QTIFW_UPGRADE_RCC", None)
        record = pending(policy, target)
        if record is None:
            raise ValueError("upgrade-verification-pending-required")
        cache = _safe(target / record["backup"] / ("verify-cache-" + uuid.uuid4().hex))
        with _native_start([str(target / "trial-maintenance.exe"), "--cache-path", str(cache), "--reject-messages", "list"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0) as process:
            try:
                output, errors = process.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()  # Only this owned verification child, never the installed application.
                process.communicate()
                raise ValueError("qtifw-persisted-controller-verification-timeout")
        expected = "XINGTU_MAINTENANCE_SOURCE_VERIFIED: " + policy["instance"]
        if process.returncode != 0 or expected not in output + errors:
            raise ValueError("qtifw-persisted-controller-verification-failed")


def _finish(policy, target, record):
    from qtifw_trial_helper import write_owner
    _native_complete(policy, target, maintenance_check=True)
    record["stage"] = "native-complete"
    _write(target / "program" / PENDING, record)
    write_owner(target, dict(instance=policy["instance"], payloadSource=policy["payloadSource"],
        phase="complete", target=str(target)))
    if record["watcherWasEnabled"]:
        from game_startup_watcher import control
        from game_startup_win32 import Windows
        if control("--restore-after-upgrade", target / "program", Windows()) != 0:
            raise ValueError("upgrade-watcher-restoration-incomplete")
    _native_complete(policy, target)
    _write(target / record["backup"] / "upgrade-result.json", dict(success=True,
        sourceCommit=policy["payloadSource"], previousSource=record["previousPolicy"]["payloadSource"],
        target=str(target), userData="retained-in-place", backupRetained=True))
    # This is the adapter's own record under its held resource write lease.
    if pending(policy, target) != record:
        raise ValueError("upgrade-pending-changed-before-completion")
    _safe(target / "program" / PENDING).unlink()
    seed_packages = policy.get("seedResourcePackages") or []
    seed_result = None
    if seed_packages:
        from qtifw_trial_helper import _seed_resource_packages
        seed_result = _seed_resource_packages(target, seed_packages, replace_existing=True)
    _mark_upgraded_onboarding_complete(target)
    _cleanup_post_upgrade_registrations(target)
    result = dict(success=True, mode="update", target=str(target), backup=record["backup"],
                  programFiles=len(policy["files"]), userData="retained-in-place")
    if seed_result is not None:
        result["seedResources"] = seed_result
    return result


def _mark_upgraded_onboarding_complete(target):
    """Ensure overwrite/upgrade installs do not pop up the first-run onboarding guide."""
    candidates = [
        Path(target) / "program/work/nightmare-memory/ui-settings.json",
    ]
    legacy = Path(target) / "program/work/ui-settings.json"
    if legacy.is_file():
        candidates.append(legacy)
    for raw_path in candidates:
        try:
            settings_path = _safe(raw_path)
            if settings_path.is_file():
                data = json.loads(settings_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
            else:
                data = {}
            if data.get("onboardingCompleted") is True:
                continue
            data["onboardingCompleted"] = True
            _write(settings_path, data)
        except (OSError, ValueError, TypeError):
            pass


def _cleanup_post_upgrade_registrations(target):
    """Best-effort cleanup of redundant Uninstall registrations for this target after upgrade."""
    try:
        from qtifw_installation import repair_registrations
        repair_registrations(target=target)
    except Exception:
        pass


def _ensure_boot_tools(boot: Path):
    """Extract solid-compressed boot binaries on demand, preserving raw-file fallback."""
    expected = ("installerbase.exe", "devtool.exe")
    if all((boot / name).is_file() for name in expected):
        return
    archive = boot / "boot-tools.tar.xz"
    if not archive.is_file():
        return
    import tarfile
    with tarfile.open(archive, "r:xz") as tf:
        for member in tf.getmembers():
            if member.name not in expected or not member.isfile():
                raise ValueError("native-boot-tools-archive-invalid")
            target = _safe(boot / member.name)
            if target.is_file():
                continue
            source = tf.extractfile(member)
            if source is None:
                raise ValueError("native-boot-tools-archive-invalid")
            with source, target.open("wb") as sink:
                shutil.copyfileobj(source, sink)


def materialize_repository(support, setup):
    """Read native component archives from this Setup using QtIFW's devtool.

    The local repository keeps QtIFW's generated archive checksums; it validates
    the copied archive itself. No old installation is passed to devtool.
    """
    support, setup = _safe(Path(support).resolve()), _safe(Path(setup).resolve())
    if not setup.is_file() or setup.stat().st_nlink != 1:
        raise ValueError("native-setup-source-unavailable")
    boot = _safe(support / "boot")
    _ensure_boot_tools(boot)
    layout = _read(boot / "archive-layout.json")
    if not isinstance(layout, list) or not layout:
        raise ValueError("native-repository-layout-unavailable")
    dump = boot / ("archive-dump-" + uuid.uuid4().hex)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    with (boot / (dump.name + ".log")).open("xb") as log:
        process = _native_start([str(boot / "devtool.exe"), "dump", str(setup), str(dump)],
                               stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
        with process:
            if process.wait() != 0:
                raise ValueError("native-setup-archive-read-failed")
    for row in layout:
        package, archive, relative = row.get("package"), row.get("archive"), row.get("repository")
        if (package not in {PACKAGE, DATA_PACKAGE} or not isinstance(archive, str)
                or "/" in archive or "\\" in archive
                or not (archive.endswith("program.7z") or archive.endswith("_installer-support.7z"))
                or relative != package + "/" + archive):
            raise ValueError("native-repository-layout-invalid")
        source = _safe(dump / "metadata" / package / archive)
        destination = _safe(boot / "repository" / relative)
        if not source.is_file():
            raise ValueError("native-setup-program-archive-unavailable")
        _copy_checked(source, destination)
    return dict(materialized=True, archives=len(layout))


def run(policy, target, support=None, *, setup_source=None, interactive=False):
    from qtifw_trial_helper import scoped
    target = scoped(policy, target)
    # Read-only discovery preserves fresh Setup's original admission path.
    # Update admission is repeated under both leases in _run below.
    if check(policy, target)["mode"] == "fresh":
        raise ValueError("native-fresh-setup-required")
    # Discover the optional resource root only after the program lease. This
    # prevents an absent -> created root from being skipped between leases,
    # and shares the program -> resources order with runtime and uninstall.
    with resource_write_lock(target / "program"), _installed_resource_lease(target):
        if setup_source is not None:
            if check(policy, target)["mode"] != "update":
                raise ValueError("native-fresh-setup-required")
            materialize_repository(support or Path(sys.executable).parent, setup_source)
        return _run(policy, target, support, interactive=interactive)


def _run(policy, target, support=None, *, interactive=False):
    """Run native work under the caller's program and installed-resource leases."""
    from qtifw_trial_helper import receipt, scoped
    plan = check(policy, target)
    target = scoped(policy, target)
    support = Path(support or Path(sys.executable).parent).resolve()
    boot = _safe(support / "boot")
    _ensure_boot_tools(boot)
    env = dict(os.environ)
    env.pop("XINGTU_QTIFW_UPGRADE_SUPPORT", None)
    env.pop("XINGTU_QTIFW_UPGRADE_BASE", None)
    env.pop("XINGTU_QTIFW_UPGRADE_RCC", None)
    env.pop("XINGTU_QTIFW_VERIFY_MAINTENANCE", None)
    env.setdefault("QT_QPA_PLATFORM", "windows")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    automatic = ["--reject-messages", "--auto-answer",
        "installationErrorWithRetry=Cancel,installationError=Ok", "--confirm-command"]
    if plan["mode"] == "fresh":
        # Fresh installation belongs to the running QtIFW Setup. This adapter
        # must never recurse into a second installer or replace its database.
        raise ValueError("native-fresh-setup-required")
    program = target / "program"
    # The adapter has already validated its own physical-root/source-bound
    # native marker. It never bypasses another resource transaction.
    _assert_resource_transactions_ready(program)
    record = _prepare(policy, target)
    if record["stage"] in {"native-in-progress", "native-complete"}:
        try:
            _native_complete(policy, target)
        except (ValueError, OSError):
            pass
        else:
            return _finish(policy, target, record)
    session = target / record["backup"] / ("native-" + uuid.uuid4().hex)
    session.mkdir()
    base = session / "installerbase.exe"
    replacement = session / "update.rcc"
    shutil.copy2(boot / "installerbase.exe", base)
    shutil.copy2(boot / "update.rcc", replacement)
    env["XINGTU_QTIFW_UPGRADE_SUPPORT"] = str(support)
    env["XINGTU_QTIFW_UPGRADE_BASE"] = str(base)
    env["XINGTU_QTIFW_UPGRADE_RCC"] = str(replacement)
    receipt(policy, target, "select-data", dict(success=True, choice="keep", operation="none"))
    versions = _versions(target)
    command = ["update", PACKAGE, DATA_PACKAGE] if {PACKAGE, DATA_PACKAGE} <= versions.keys() else ["install", PACKAGE]
    previous_stage = record["stage"]
    record["stage"] = "native-in-progress"
    _write(program / PENDING, record)
    with (session / "native-update.log").open("xb") as log:
        try:
            mode = ["--start-updater"] if interactive else [*automatic, *command]
            process = _native_start([str(target / "trial-maintenance.exe"), "--script",
                str(boot / "upgrade-controller.js"), "--set-temp-repository", (boot / "repository").as_uri(),
                "--cache-path", str(session / "cache"),
                *mode], env=env, stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
        except OSError as error:
            # CreateProcess did not start: retain pre-native collision
            # checks on the next attempt rather than claiming native work.
            record["stage"] = previous_stage
            _write(program / PENDING, record)
            raise ValueError("native-update-failed:launch:" + str(error)) from error
        with process:
            code = process.wait()
    if code != 0:
        raise ValueError("native-update-failed:" + str(code))
    return _finish(policy, target, record)
