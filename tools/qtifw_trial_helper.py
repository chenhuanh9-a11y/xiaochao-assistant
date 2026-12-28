"""QtIFW support with explicit fresh-target ownership and frozen inventories.

The original program inventory supplies file ownership. Interrupted first-install
files are quarantined, never deleted or treated as a general rollback engine.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import time
import uuid

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from resource_transaction import _safe, resource_write_lock, assert_resources_ready, rename_no_replace

OWNER = ".qtifw-trial-owner.json"


def write_owner(target, owner, *, new=False):
    marker = _safe(target / OWNER)
    temporary = _safe(target / (OWNER + "." + uuid.uuid4().hex + ".new"))
    with temporary.open("x", encoding="utf-8") as stream:
        json.dump(owner, stream)
        stream.flush()
        os.fsync(stream.fileno())
    if new:
        rename_no_replace(temporary, marker)
    else:
        temporary.replace(marker)


def scoped(policy, target):
    scope = None
    if not policy.get("portable"):
        scope = _safe(Path(policy["scope"]).absolute())
        token = _safe(scope / ".qtifw-trial-scope").read_text(encoding="ascii").strip()
        if token != policy["instance"]:
            raise ValueError("trial-scope-mismatch")
    supplied = Path(target)
    if not supplied.is_absolute():
        raise ValueError("absolute-install-directory-required")
    target = supplied.absolute()
    _safe(target)
    if ".." in target.parts or target == Path(target.anchor):
        raise ValueError("invalid-install-directory")
    if scope is not None:
        internal = target.is_relative_to(scope / "targets") and target != scope / "targets"
        if not internal and (not policy.get("allowNewTargets") or target.is_relative_to(scope)
                             or scope.is_relative_to(target)):
            raise ValueError("outside-trial-targets")
    if os.name == "nt" and (target.drive.startswith("\\\\") or
            os.path.isreserved(str(target)) or
            target.is_relative_to(Path(os.environ.get("SystemRoot", "C:/Windows")))):
        raise ValueError("system-or-network-directory-not-supported")
    return target


def _is_relocated_valid_install(target, owner):
    """Return True when a moved/renamed folder still holds a complete valid Xingtu install."""
    if owner.get("phase") != "complete":
        return False
    maintenance = _safe(target / "trial-maintenance.exe")
    report = _safe(target / "program/release-report.json")
    return (maintenance.is_file() and maintenance.stat().st_nlink == 1
            and report.is_file() and report.stat().st_nlink == 1)


def bound_owner(policy, target):
    target = scoped(policy, target)
    owner = json.loads(_safe(target / OWNER).read_text(encoding="utf-8"))
    if owner.get("instance") != policy["instance"] or owner.get("payloadSource") != policy["payloadSource"]:
        from qtifw_upgrade import accepts_previous_owner
        if not accepts_previous_owner(policy, target, owner):
            raise ValueError("trial-owner-mismatch")
    if policy.get("allowNewTargets") and os.path.normcase(owner.get("target", "")) != os.path.normcase(str(target)):
        if _is_relocated_valid_install(target, owner):
            owner = dict(owner, target=str(target))
        else:
            raise ValueError("trial-owner-target-mismatch")
    return target, owner


def owned_program(policy, target):
    """Validate all paths before any quarantine or native extraction starts."""
    result = []
    for name, row in policy["files"].items():
        relative = Path(name)
        if (not name or "\\" in name or ":" in name or relative.is_absolute()
                or any(p in {"..", "."} for p in relative.parts)
                or name.casefold().startswith("work/")):
            raise ValueError("invalid-program-inventory")
        path = _safe(target / "program" / relative)
        for parent in path.parents:
            if parent == target:
                break
            if parent.exists() and not parent.is_dir():
                raise ValueError("program-parent-not-directory")
        if path.exists():
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("program-object-not-exclusive-file")
            result.append((name, path, row))
    return result


def check_target(policy, target):
    """Read-only admission shared by the directory page and pre-extract path."""
    target = scoped(policy, target)
    for parent in target.parents:
        if any(_safe(parent / name).exists() for name in (OWNER, "unins000.exe", "星图.exe")):
            raise ValueError("inside-existing-installation")
    for prefix in (target, target / "program"):
        if any(_safe(prefix / name).exists() for name in ("unins000.exe", "unins000.dat")):
            raise ValueError("legacy-inno-migration-required")
    marker = _safe(target / OWNER)
    entries = owned_program(policy, target) if marker.exists() or not policy.get("allowNewTargets") else []
    if marker.exists():
        _, owner = bound_owner(policy, target)
        if (target / "trial-maintenance.exe").exists():
            raise ValueError("use-existing-maintenance-tool")
        if owner["phase"] != "installing" and entries:
            raise ValueError("completed-trial-without-maintenance-requires-inspection")
    else:
        if entries:
            raise ValueError("unowned-program-collision")
        if policy.get("allowNewTargets") and target.exists() and (
                not target.is_dir() or any(target.iterdir())):
            raise ValueError("install-directory-not-empty")
    return dict(checked=True, target=str(target))


def prepare(policy, target):
    check_target(policy, target)
    target = scoped(policy, target)
    entries = owned_program(policy, target)
    marker = _safe(target / OWNER)
    if marker.exists():
        _, owner = bound_owner(policy, target)
    else:
        target.mkdir(parents=True, exist_ok=True)
        owner = dict(instance=policy["instance"], payloadSource=policy["payloadSource"],
                     phase="installing", target=str(target))
        write_owner(target, owner, new=True)
    if owner["phase"] != "installing":
        owner["phase"] = "installing"
        write_owner(target, owner)
    # All present program files were absent before this marked first attempt.
    # Preserve them (including torn/changed files) outside the new component.
    moved = []
    if entries:
        destination = _safe(target / "recovery-files" / uuid.uuid4().hex)
        for name, path, _ in entries:
            output = _safe(destination / name)
            output.parent.mkdir(parents=True, exist_ok=True)
            if output.exists():
                raise ValueError("recovery-destination-exists")
            path.rename(output)
            moved.append(name)
    return dict(prepared=True, quarantined=moved, target=str(target))


def verify_program(policy, target):
    target, _ = bound_owner(policy, target)
    entries = owned_program(policy, target)
    if len(entries) != len(policy["files"]):
        raise ValueError("program-incomplete")
    for name, path, row in entries:
        if path.stat().st_size != row["bytes"] or hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError("program-byte-mismatch:" + name)
    return dict(verified=True, files=len(entries))


def _seed_resource_packages(target: Path, seed_packages: list, *, replace_existing: bool = False) -> dict:
    """Import bundled .xingtu-map base packages and activate bundled contexts.

    - Fresh install (replace_existing=False): activates missing contexts out-of-the-box.
    - Upgrade with bundled Setup (replace_existing=True): replaces existing base structure
      packages with the newly bundled versions and automatically removes superseded old
      base structure versions, while preserving user author route packs and custom routes.
    """
    if not seed_packages:
        return dict(seeded=0, activated=[], removedOld=0)
    import uuid
    import imported_resource_activation as activation
    import imported_resource_archive as archive
    import imported_resource_catalog as catalog
    import imported_resource_inventory as inventory_mod
    import imported_resource_removal as removal_mod

    resources_root = _safe(target / "program/resources")
    resources_root.mkdir(parents=True, exist_ok=True)
    seeded_refs = {}
    seeded_pkg_ids = set()
    for row in seed_packages:
        rel = row["path"]
        src = _safe(target / rel)
        if not src.is_file():
            continue
        if src.stat().st_size != row["bytes"] or hashlib.sha256(src.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError("seed-resource-byte-mismatch:" + str(row.get("packageId", rel)))
        try:
            summary = archive.save_archive(src, resources_root)
        except Exception as err:
            if getattr(err, "code", str(err)) == "resource-archive-version-conflict" and replace_existing:
                insp = archive.inspect_archive(src)
                resolver_tmp = catalog.ResourceResolver(resources_root)
                inv = inventory_mod.list_saved_versions(resolver_tmp, verify=False)
                existing_row = next(
                    (r for r in inv.rows if r["packageId"] == insp.package_id
                     and r["resourceVersion"] == insp.resource_version
                     and r.get("canInspectRemoval")),
                    None,
                )
                if existing_row is not None:
                    plan = removal_mod.inspect_saved_version_removal(
                        resolver_tmp, existing_row["packageId"],
                        existing_row["resourceVersion"], existing_row["manifestSha256"],
                    )
                    removal_mod.remove_saved_version(resolver_tmp, plan, validate_selection=lambda _: None)
                    summary = archive.save_archive(src, resources_root)
                else:
                    raise
            else:
                raise
        seeded_pkg_ids.add(summary.package_id)
        by_comp = {ref.component_id: ref for ref in summary.component_refs}
        base_ref = by_comp.get("base")
        ctrl_ref = by_comp.get("controls")
        if base_ref is not None and ctrl_ref is not None:
            for ctx_key in row.get("contexts", ()):
                seeded_refs[ctx_key] = (base_ref, ctrl_ref)
        try:
            src.unlink()
        except OSError:
            pass

    activated = []
    removed_old = 0
    if seeded_refs:
        catalog_path = resources_root / "catalog.json"
        if catalog_path.is_file():
            doc = json.loads(catalog_path.read_text(encoding="utf-8"))
        else:
            doc = dict(schema=catalog.SCHEMA, generation=str(uuid.uuid4()), contexts={}, displays=[])
        contexts = dict(doc.get("contexts") or {})
        changed = False
        for ctx_key, (base_ref, ctrl_ref) in sorted(seeded_refs.items()):
            existing = contexts.get(ctx_key) or {}
            new_base = dict(
                packageId=base_ref.package_id,
                resourceVersion=base_ref.resource_version,
                componentId=base_ref.component_id,
                manifestSha256=base_ref.manifest_sha256,
            )
            new_ctrl = dict(
                packageId=ctrl_ref.package_id,
                resourceVersion=ctrl_ref.resource_version,
                componentId=ctrl_ref.component_id,
                manifestSha256=ctrl_ref.manifest_sha256,
            )
            missing = existing.get("recognitionBase") is None or existing.get("controls") is None
            different = existing.get("recognitionBase") != new_base or existing.get("controls") != new_ctrl
            if missing or (replace_existing and different):
                contexts[ctx_key] = dict(
                    recognitionBase=new_base,
                    controls=new_ctrl,
                    reviewedGroups=existing.get("reviewedGroups"),
                )
                activated.append(ctx_key)
                changed = True
        if changed:
            new_doc = dict(
                schema=catalog.SCHEMA,
                generation=str(uuid.uuid4()),
                contexts=contexts,
                displays=list(doc.get("displays") or []),
            )
            with resource_write_lock(resources_root):
                snap = catalog.ResourceResolver(resources_root).snapshot()
                activation.activate_catalog_locked(
                    resources_root, new_doc,
                    expected_catalog_stamp=snap.catalog_stamp,
                    validate=lambda _: None,
                )
        if replace_existing and seeded_pkg_ids:
            # Automatically remove superseded old base structure versions for seeded packageIds
            # while leaving all newly seeded versions, active versions, and user author route packs untouched.
            seeded_versions = {(ref.package_id, ref.resource_version)
                               for pair in seeded_refs.values() for ref in pair}
            resolver_clean = catalog.ResourceResolver(resources_root)
            inv_after = inventory_mod.list_saved_versions(resolver_clean, verify=False)
            for row in inv_after.rows:
                if ((row.get("packageId"), row.get("resourceVersion")) not in seeded_versions
                        and row.get("status") != "selected"
                        and row.get("canInspectRemoval")
                        and row.get("packageId") in seeded_pkg_ids):
                    try:
                        plan = removal_mod.inspect_saved_version_removal(
                            resolver_clean, row["packageId"],
                            row["resourceVersion"], row["manifestSha256"],
                        )
                        if not plan.get("affectedContexts") and not plan.get("removedDisplays"):
                            outcome = removal_mod.remove_saved_version(
                                resolver_clean, plan, validate_selection=lambda _: None
                            )
                            if outcome.get("status") in {"version-removed", "version-partially-removed"}:
                                removed_old += 1
                    except Exception:
                        pass
    return dict(seeded=len(seeded_refs), activated=activated, removedOld=removed_old)


def verify(policy, target):
    result = verify_program(policy, target)
    target, owner = bound_owner(policy, target)
    seed_packages = policy.get("seedResourcePackages") or []
    if seed_packages:
        result["seedResources"] = _seed_resource_packages(target, seed_packages)
    owner["phase"] = "complete"
    write_owner(target, owner)
    return result


def data_files(policy, target):
    target, _ = bound_owner(policy, target)
    work = _safe(target / "program/work")
    result = []
    if work.exists():
        if not work.is_dir():
            raise ValueError("work-is-not-a-directory")
        for path in work.rglob("*"):
            _safe(path)
            info = path.stat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("data-object-not-exclusive-file")
            if path.relative_to(work).as_posix() != "map-packages/import.lock":
                result.append(path)
    return target, result


def clear_data(policy, target, choice):
    if choice not in {"keep", "clear"}:
        raise ValueError("explicit-data-choice-required")
    target, _ = bound_owner(policy, target)
    if choice == "keep":
        return dict(dataChoice="keep", cleared=0)
    program = _safe(target / "program")
    program.mkdir(exist_ok=True)
    # Same cooperative lock as startup/import. Never clear a running app's work.
    with resource_write_lock(program):
        assert_resources_ready(program)
        _, paths = data_files(policy, target)
        if len(paths) > 50000:
            raise ValueError("trial-data-limit")
        # Reuse existing same-handle Win32 deletion primitives. Open every file
        # before marking any; sharing conflicts/links reject the whole preflight.
        from failure_sampling import _open_delete_image, _mark_delete_image
        with ExitStack() as stack:
            handles = []
            for path in paths:
                fd = _open_delete_image(path)
                stack.callback(os.close, fd)
                current = os.fstat(fd)
                previous = path.stat()
                if (current.st_nlink != 1 or not stat.S_ISREG(current.st_mode)
                        or (current.st_dev, current.st_ino) != (previous.st_dev, previous.st_ino)):
                    raise ValueError("trial-data-changed")
                handles.append(fd)
            for fd in handles:
                _mark_delete_image(fd)
    return dict(dataChoice="clear", cleared=len(paths), lockFilePreserved=True)


def receipt(policy, target, name, value):
    target = scoped(policy, target)
    destination = _safe(target / ("trial-" + name + ".json"))
    destination.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    if name == "data" and not policy.get("portable"):
        # Native full uninstall removes TargetDir at exit; keep its result in
        # this trial's separate support scope for the finish page and evidence.
        # Portable installs read the target receipt before native final removal.
        external = _safe(Path(policy["scope"]) / "last-uninstall.json")
        external.write_text(json.dumps(dict(value, target=str(target)), ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("discover-installation", "cleanup-registrations", "repair-registrations", "hold-setup-instance", "close-background-start", "close-background-run", "bootstrap-check", "bootstrap-start", "bootstrap-status", "bootstrap-run", "check-target", "prepare", "verify-program", "verify", "disable-watcher", "inspect-data", "hold-uninstall", "select-data", "undo-data", "noop", "data", "pause", "fail"))
    parser.add_argument("target", type=Path, nargs="?")
    parser.add_argument("choice", nargs="?", default="keep")
    parser.add_argument("operation", nargs="?", default="none", choices=("none", "purge"))
    parser.add_argument("--result-file", type=Path)
    parser.add_argument("--setup-source", type=Path,
                        help="Current native Setup; only its component archives are read")
    parser.add_argument("--interactive", action="store_true", help="Show the native maintenance update progress")
    parser.add_argument("--process-id", type=int)
    parser.add_argument("--process-created")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--keep-guid", default="")
    parser.add_argument("--keep-hive", default="")
    args = parser.parse_args()
    if args.action not in {"discover-installation", "repair-registrations"} and args.target is None:
        parser.error("target is required for this action")
    policy = json.loads(Path(__file__).with_name("qtifw-trial-policy.json").read_text(encoding="utf-8"))
    try:
        if args.action == "hold-setup-instance":
            from qtifw_setup_instance import hold
            print(json.dumps(hold(policy, args.target), ensure_ascii=True))
            return 0
        if args.action == "close-background-run":
            from qtifw_process_control import close_background
            result = dict(close_background(policy, args.target, force=args.force), target=str(args.target.resolve()))
            if args.result_file:
                from qtifw_update_job import publish
                publish(policy, args.target, args.result_file, result)
            print(json.dumps(result, ensure_ascii=True))
            return 0
        if args.action == "discover-installation":
            from qtifw_installation import discover
            print(json.dumps(discover(policy), ensure_ascii=True))
            return 0
        if args.action == "cleanup-registrations":
            from qtifw_installation import cleanup_registrations
            result = cleanup_registrations(args.target, keep_guid=args.keep_guid or None,
                                           keep_hive=args.keep_hive or None)
            print(json.dumps(result, ensure_ascii=True))
            return 0
        if args.action == "repair-registrations":
            from qtifw_installation import repair_registrations
            result = repair_registrations(target=args.target)
            print(json.dumps(result, ensure_ascii=True))
            return 0
        if args.action in {"bootstrap-start", "bootstrap-status", "close-background-start"}:
            from qtifw_update_job import start, status
            if args.action == "close-background-start":
                if args.result_file is None:
                    raise ValueError("native-close-job-arguments-required")
                result = start(policy, args.target, args.result_file, operation="close", force=args.force)
            elif args.action == "bootstrap-start":
                if args.result_file is None or args.setup_source is None:
                    raise ValueError("native-update-job-arguments-required")
                result = start(policy, args.target, args.result_file,
                               setup_source=args.setup_source, interactive=args.interactive)
            else:
                if not args.process_id or not args.process_created:
                    raise ValueError("native-update-process-identity-required")
                result = status(args.process_id, args.process_created)
            print(json.dumps(result, ensure_ascii=True))
            return 0
        if args.action in {"bootstrap-check", "bootstrap-run"}:
            from qtifw_upgrade import check, run
            result = check(policy, args.target) if args.action == "bootstrap-check" else run(
                policy, args.target, setup_source=args.setup_source, interactive=args.interactive)
            if args.result_file:
                from qtifw_update_job import publish
                publish(policy, args.target, args.result_file, result)
            print(json.dumps(result, ensure_ascii=True))
            return 10 if args.action == "bootstrap-check" and result["mode"] == "update" else 0
        elif args.action == "check-target":
            # Browsing/validation must not create the target, marker or receipt.
            print(json.dumps(check_target(policy, args.target), ensure_ascii=True))
            return 0
        elif args.action == "prepare":
            result = prepare(policy, args.target)
        elif args.action == "verify-program":
            result = verify_program(policy, args.target)
        elif args.action == "verify":
            target, _ = bound_owner(policy, args.target)
            if not _safe(target / "trial-maintenance.exe").is_file():
                raise ValueError("maintenance-not-created")
            result = verify(policy, args.target)
        elif args.action == "select-data":
            bound_owner(policy, args.target)
            if args.choice not in {"keep", "clear"}:
                raise ValueError("explicit-data-choice-required")
            result = dict(choice=args.choice, operation=args.operation)
            if args.operation == "none":
                receipt(policy, args.target, "data", dict(success=False, status="not-requested"))
        elif args.action == "noop":
            bound_owner(policy, args.target)
            result = dict(armed=True)
        elif args.action == "disable-watcher":
            target, _ = bound_owner(policy, args.target)
            program = target / "program"
            from game_startup_watcher import control
            from game_startup_win32 import Windows
            code = control("--disable", program, Windows())
            if code != 0:
                raise ValueError("game-startup-disable-failed:" + str(code))
            result = dict(watcherDisabled=True)
        elif args.action in {"data", "undo-data"}:
            target, owner = bound_owner(policy, args.target)
            choice = args.choice
            if args.action == "undo-data":
                selected = json.loads(_safe(target / "trial-select-data.json").read_bytes())
                if selected.get("operation") != "purge":
                    print('{"skipped":"update-or-install-rollback"}')
                    return 0
                choice = selected["choice"]
            if owned_program(policy, target):
                raise ValueError("native-uninstall-not-complete")
            if policy.get("fullUninstall"):
                if choice != "clear":
                    raise ValueError("full-uninstall-requires-clear")
                result = dict(dataChoice="clear", status="scheduled", nativeRemovalScheduled=True)
            else:
                result = clear_data(policy, args.target, choice)
            receipt(policy, args.target, "data", dict(success=True, **result))
        elif args.action == "hold-uninstall":
            target, _ = bound_owner(policy, args.target)
            if not policy.get("fullUninstall"):
                raise ValueError("full-uninstall-policy-required")
            from qtifw_trial_lease import hold_uninstaller_lease
            result = hold_uninstaller_lease(target)
        elif args.action == "inspect-data":
            target, paths = data_files(policy, args.target)
            if policy.get("allowNewTargets"):
                for path in target.rglob("*"):
                    _safe(path)
                    info = path.stat()
                    if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                        raise ValueError("installation-object-not-exclusive-file")
            with resource_write_lock(target / "program"):
                assert_resources_ready(target / "program")
            result = dict(dataFiles=len(paths), scope="program/work only")
        else:
            target, _ = bound_owner(policy, args.target)
            if not policy.get("faultsAllowed"):
                raise ValueError("fault-injection-disabled")
            receipt(policy, target, "checkpoint", {"action": args.action})
            if args.action == "fail":
                return 47
            time.sleep(20)
            result = dict(pauseComplete=True)
        receipt(policy, args.target, args.action, dict(success=True, **result))
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except (ValueError, OSError, KeyError) as error:
        if args.result_file and args.action not in {"bootstrap-start", "bootstrap-status", "close-background-start"}:
            from qtifw_update_job import publish
            publish(policy, args.target, args.result_file, dict(success=False, reason=str(error)))
        if args.action in {"data", "undo-data", "verify", "verify-program"}:
            try:
                name = "data" if args.action in {"data", "undo-data"} else args.action
                receipt(policy, args.target, name, dict(success=False, status="incomplete", reason=str(error)))
            except (ValueError, OSError):
                pass  # Native log still records the original failure.
        print(json.dumps(dict(success=False, reason=str(error)), ensure_ascii=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
