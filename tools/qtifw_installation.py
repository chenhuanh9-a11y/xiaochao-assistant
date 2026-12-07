"""Discovery and safe maintenance of registered, physically verified QtIFW roots.

Registry strings only nominate candidates. The existing upgrade admission checks
the owner, production profile, components and every owned program byte. Discovery
itself is read-only; explicit cleanup/repair helpers remove only verified stale
or duplicate Xingtu Uninstall registrations.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
GUID = re.compile(r"\{[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\}", re.I)

REASON_MESSAGES = {
    "conflicting-install-registration": "该目录存在多条重复或冲突的安装登记，且无法与磁盘上的程序版本核对",
    "registered-install-version-mismatch": "安装登记里的版本号与该目录中实际程序版本不一致",
    "registered-maintenance-path-mismatch": "安装登记指向的维护工具路径异常",
    "registered-installation-unavailable": "该目录已不存在或安装文件不完整",
    "unsupported-install-registration": "安装登记格式不受支持",
    "invalid-registered-install-location": "安装登记中的路径无效",
}


def describe_rejection(reason):
    """Translate internal registration rejection codes to plain Chinese."""
    code = str(reason or "")
    if code in REASON_MESSAGES:
        return REASON_MESSAGES[code]
    if "version" in code:
        return "该目录的程序版本信息异常或与当前安装包不兼容"
    if "owner" in code or "policy" in code or "inventory" in code:
        return "该目录的安装记录不完整或已损坏"
    return "该目录的安装登记存在异常，建议清理旧登记后继续"


def _semver_tuple(value):
    if not isinstance(value, str):
        return (-1, -1, -1)
    parts = value.strip().split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return (-1, -1, -1)
    return tuple(int(p) for p in parts)


def _date_key(value):
    text = re.sub(r"\D", "", str(value or ""))
    return text.ljust(8, "0")[:8] if text else "00000000"


def _disk_display_version(target):
    try:
        report = json.loads((Path(target) / "program/release-report.json").read_text(encoding="utf-8"))
        version = report.get("displayVersion")
        return str(version) if isinstance(version, str) and version else ""
    except (OSError, ValueError, TypeError):
        return ""


def registrations():
    """Inspect both Windows registry views; never open keys for writing."""
    if os.name != "nt":
        return []
    import winreg
    rows = []
    for hive, label in ((winreg.HKEY_CURRENT_USER, "HKCU"), (winreg.HKEY_LOCAL_MACHINE, "HKLM")):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, UNINSTALL, 0, winreg.KEY_READ | view) as parent:
                    for index in range(winreg.QueryInfoKey(parent)[0]):
                        name = winreg.EnumKey(parent, index)
                        try:
                            with winreg.OpenKey(parent, name, 0, winreg.KEY_READ | view) as key:
                                values = {}
                                for field in ("DisplayName", "Publisher", "DisplayVersion",
                                              "InstallLocation", "UninstallString", "InstallDate"):
                                    try:
                                        values[field] = winreg.QueryValueEx(key, field)[0]
                                    except FileNotFoundError:
                                        values[field] = ""
                                if values["DisplayName"] == "星图":
                                    rows.append(dict(values, guid=name, hive=label, view=view))
                        except FileNotFoundError:
                            continue  # A registration removed while enumerating is not evidence.
            except FileNotFoundError:
                continue
    return rows


def _normal(path):
    return os.path.normcase(os.path.abspath(str(path))).rstrip("\\/")


def _registered_target(row):
    if not GUID.fullmatch(str(row.get("guid", ""))) or row.get("Publisher") != "星图":
        raise ValueError("unsupported-install-registration")
    location = row.get("InstallLocation")
    if not isinstance(location, str) or not location or not Path(location).is_absolute():
        raise ValueError("invalid-registered-install-location")
    target = Path(location).absolute()
    # QtIFW writes this exact executable and switch. Do not infer an install
    # root from a download path or accept an arbitrary registry command.
    command = row.get("UninstallString", "").strip()
    match = re.fullmatch(r'"([^"\r\n]+)"\s+--start-uninstaller', command)
    if not match or _normal(match[1]) != _normal(target / "trial-maintenance.exe"):
        raise ValueError("registered-maintenance-path-mismatch")
    return target


def _dedupe_views(rows):
    """Collapse identical (hive, guid) exposed by both 64-bit and 32-bit views."""
    unique = {}
    for row in rows:
        key = (str(row.get("hive", "")), str(row.get("guid", "")).casefold())
        if key not in unique:
            unique[key] = dict(row)
        else:
            merged = unique[key]
            for field in ("DisplayVersion", "InstallDate", "InstallLocation", "UninstallString"):
                if not merged.get(field) and row.get(field):
                    merged[field] = row[field]
    return list(unique.values())


def _rank_registration(row, disk_version=""):
    version = str(row.get("DisplayVersion") or "")
    matches_disk = 1 if disk_version and version == disk_version else 0
    return (
        matches_disk,
        _semver_tuple(version),
        _date_key(row.get("InstallDate")),
        1 if row.get("hive") == "HKCU" else 0,
        str(row.get("guid", "")).casefold(),
    )


def _rejected_entry(target, reason, group_rows=()):
    versions = sorted({str(r.get("DisplayVersion") or "") for r in group_rows if r.get("DisplayVersion")})
    dates = sorted({str(r.get("InstallDate") or "") for r in group_rows if r.get("InstallDate")})
    guids = [str(r.get("guid") or "") for r in group_rows if r.get("guid")]
    return dict(
        target=str(target),
        reason=str(reason),
        message=describe_rejection(reason),
        versions=versions,
        dates=dates,
        guids=guids,
        count=max(len(group_rows), 1),
    )


def _delete_registry_key(hive_label, guid):
    if os.name != "nt":
        return False
    import winreg
    # Win32 DELETE standard access right (0x00010000); Python's winreg does not export DELETE.
    delete_right = getattr(winreg, "DELETE", 0x00010000)
    hive = winreg.HKEY_CURRENT_USER if hive_label == "HKCU" else winreg.HKEY_LOCAL_MACHINE
    removed = False
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(hive, UNINSTALL, 0, winreg.KEY_SET_VALUE | delete_right | view) as parent:
                winreg.DeleteKeyEx(parent, guid, view, 0)
                removed = True
        except FileNotFoundError:
            continue
    return removed


def cleanup_registrations(target, *, keep_guid=None, keep_hive=None, rows=None, delete_fn=None):
    """Remove stale/duplicate Xingtu Uninstall entries pointing to target.

    Only removes keys matching DisplayName=='星图', Publisher=='星图', valid
    GUID, and normalized InstallLocation == target (excluding keep_guid/hive).
    """
    rows = _dedupe_views(registrations() if rows is None else rows)
    delete = _delete_registry_key if delete_fn is None else delete_fn
    wanted = _normal(target)
    keep_norm = str(keep_guid).casefold() if keep_guid else ""
    removed, kept, errors = [], [], []
    for row in rows:
        guid = str(row.get("guid", ""))
        hive = str(row.get("hive", ""))
        if not GUID.fullmatch(guid) or row.get("Publisher") != "星图":
            continue
        location = row.get("InstallLocation")
        if not isinstance(location, str) or not location or not Path(location).is_absolute():
            continue
        if _normal(location) != wanted:
            continue
        if keep_norm and guid.casefold() == keep_norm and (not keep_hive or hive == keep_hive):
            kept.append(dict(guid=guid, hive=hive, version=row.get("DisplayVersion", ""),
                             installDate=row.get("InstallDate", ""), target=location))
            continue
        try:
            delete(hive, guid)
            removed.append(dict(guid=guid, hive=hive, version=row.get("DisplayVersion", ""),
                                installDate=row.get("InstallDate", ""), target=location))
        except OSError as error:
            errors.append(dict(guid=guid, hive=hive, target=location, error=str(error)))
    return dict(success=not errors, target=str(target), removed=removed, kept=kept, errors=errors)


def repair_registrations(*, target=None, rows=None, delete_fn=None):
    """Clean orphaned or duplicate Xingtu Uninstall registrations safely."""
    rows = _dedupe_views(registrations() if rows is None else rows)
    delete = _delete_registry_key if delete_fn is None else delete_fn
    wanted = _normal(target) if target else ""
    grouped = {}
    removed, kept, errors = [], [], []
    for row in rows:
        guid = str(row.get("guid", ""))
        hive = str(row.get("hive", ""))
        if not GUID.fullmatch(guid) or row.get("Publisher") != "星图":
            continue
        location = row.get("InstallLocation")
        if not isinstance(location, str) or not location or not Path(location).is_absolute():
            continue
        key = _normal(location)
        if wanted and key != wanted and Path(location).is_dir():
            continue
        grouped.setdefault(key, []).append(row)
    for key, group in grouped.items():
        path = Path(group[0]["InstallLocation"]).absolute()
        if not path.is_dir():
            for row in group:
                try:
                    delete(row["hive"], row["guid"])
                    removed.append(dict(guid=row["guid"], hive=row["hive"],
                                        version=row.get("DisplayVersion", ""),
                                        installDate=row.get("InstallDate", ""),
                                        target=str(path), reason="stale-missing-target"))
                except OSError as error:
                    errors.append(dict(guid=row["guid"], hive=row["hive"], target=str(path), error=str(error)))
            continue
        disk_version = _disk_display_version(path)
        ranked = sorted(group, key=lambda r: _rank_registration(r, disk_version), reverse=True)
        winner = ranked[0]
        kept.append(dict(guid=winner["guid"], hive=winner["hive"],
                         version=winner.get("DisplayVersion", ""),
                         installDate=winner.get("InstallDate", ""), target=str(path)))
        for stale in ranked[1:]:
            try:
                delete(stale["hive"], stale["guid"])
                removed.append(dict(guid=stale["guid"], hive=stale["hive"],
                                    version=stale.get("DisplayVersion", ""),
                                    installDate=stale.get("InstallDate", ""),
                                    target=str(path), reason="duplicate-registration-superseded"))
            except OSError as error:
                errors.append(dict(guid=stale["guid"], hive=stale["hive"], target=str(path), error=str(error)))
    return dict(success=not errors, removed=removed, kept=kept, errors=errors)


def discover(policy, *, rows=None, active=None):
    """Return one admissible root, or an explicit selection reason.

    Multiple Uninstall registrations pointing to the same existing root are
    merged by matching the verified on-disk version (and latest InstallDate),
    recording superseded GUIDs in staleRegistrations for automatic cleanup.
    """
    from qtifw_upgrade import check, _read, _old_install, pending
    rows = _dedupe_views(registrations() if rows is None else rows)
    candidates, rejected, stale_registrations, diagnostics = {}, [], [], []
    grouped = {}
    for row in rows:
        try:
            target = _registered_target(row)
        except (ValueError, OSError, KeyError) as error:
            location = str(row.get("InstallLocation", ""))
            diagnostics.append(dict(target=location, guid=row.get("guid", ""), hive=row.get("hive", ""),
                                    version=row.get("DisplayVersion", ""), installDate=row.get("InstallDate", ""),
                                    status="rejected", reason=str(error)))
            rejected.append(_rejected_entry(location, str(error), [row]))
            continue
        key = _normal(target)
        grouped.setdefault(key, (target, []))[1].append(row)

    for key, (target, group) in grouped.items():
        if not target.is_dir():
            for row in group:
                diagnostics.append(dict(target=str(target), guid=row.get("guid", ""), hive=row.get("hive", ""),
                                        version=row.get("DisplayVersion", ""), installDate=row.get("InstallDate", ""),
                                        status="stale-missing", reason="registered-installation-unavailable"))
            rejected.append(_rejected_entry(target, "registered-installation-unavailable", group))
            continue
        try:
            recovery = pending(policy, target) is not None
            if not recovery:
                _old_install(policy, target, verify_files=False)
            report = {} if recovery else _read(target / "program/release-report.json")
            disk_version = "" if recovery else str(report.get("displayVersion") or "")
            ranked = sorted(group, key=lambda r: _rank_registration(r, disk_version), reverse=True)
            chosen = ranked[0]
            if not recovery and disk_version != str(chosen.get("DisplayVersion") or ""):
                raise ValueError("registered-install-version-mismatch")
            diagnostics.append(dict(target=str(target), guid=chosen.get("guid", ""), hive=chosen.get("hive", ""),
                                    version=chosen.get("DisplayVersion", ""), installDate=chosen.get("InstallDate", ""),
                                    status="selected", reason="matched-on-disk-installation"))
            for stale in ranked[1:]:
                entry = dict(target=str(target), guid=stale.get("guid", ""), hive=stale.get("hive", ""),
                             version=stale.get("DisplayVersion", ""), installDate=stale.get("InstallDate", ""),
                             status="stale-duplicate", reason="duplicate-registration-superseded")
                stale_registrations.append(entry)
                diagnostics.append(entry)
            candidates[key] = dict(target=str(target), guid=chosen["guid"], hive=chosen["hive"],
                                   version=chosen.get("DisplayVersion"), installDate=chosen.get("InstallDate", ""),
                                   recovery=recovery)
        except (ValueError, OSError, KeyError) as error:
            for row in group:
                diagnostics.append(dict(target=str(target), guid=row.get("guid", ""), hive=row.get("hive", ""),
                                        version=row.get("DisplayVersion", ""), installDate=row.get("InstallDate", ""),
                                        status="rejected", reason=str(error)))
            rejected.append(_rejected_entry(target, str(error), group))

    values = list(candidates.values())
    selection = None
    shortlist = values
    if len(values) > 1:
        if active is None:
            from game_startup_win32 import Windows
            windows = Windows()
            active = lambda root: windows.main_state(Path(root) / "program") == "present"
        running = [row for row in values if active(row["target"])]
        if len(running) == 1:
            shortlist, selection = running, "running-production-installation"
        elif not running:
            def version(row):
                value = row.get("version", "")
                if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value):
                    raise ValueError("registered-install-version-invalid")
                return tuple(map(int, value.split(".")))
            highest = max(map(version, values))
            latest = [row for row in values if version(row) == highest]
            shortlist = latest
            if len(latest) == 1:
                selection = "latest-verified-production-release"
        else:
            shortlist = running
    # Hash only the authoritative running/latest shortlist. Historical lower
    # installations need not be read in full to update a unique newer release.
    # Nothing is returned as valid until the complete existing admission passes.
    verified = []
    for row in shortlist:
        try:
            if check(policy, Path(row["target"]))["mode"] != "update":
                raise ValueError("registered-installation-unavailable")
            verified.append(row)
        except (ValueError, OSError, KeyError) as error:
            diagnostics.append(dict(target=row["target"], guid=row.get("guid", ""), hive=row.get("hive", ""),
                                    version=row.get("version", ""), installDate=row.get("installDate", ""),
                                    status="rejected", reason=str(error)))
            rejected.append(_rejected_entry(row["target"], str(error), [row]))
    # Deduplicate rejected entries by normalized target path.
    deduped_rejected = []
    seen_rejected = set()
    for item in rejected:
        rkey = (_normal(item["target"]) if item["target"] else "", item["reason"])
        if rkey not in seen_rejected:
            seen_rejected.add(rkey)
            deduped_rejected.append(item)
    base_extra = dict(staleRegistrations=stale_registrations, diagnostics=diagnostics)
    if len(verified) == 1:
        result = dict(mode="update", **verified[0], candidates=verified, rejected=deduped_rejected, **base_extra)
        if selection:
            result["selection"] = selection
        return result
    if len(verified) > 1:
        return dict(mode="select", reason="multiple-valid-installations",
                    candidates=verified, rejected=deduped_rejected, **base_extra)
    if deduped_rejected:
        # Stale missing roots do not turn a genuinely fresh machine into an
        # error. Existing but malformed roots require an explicit decision.
        existing = [row for row in deduped_rejected if row["target"] and Path(row["target"]).exists()]
        if existing:
            return dict(mode="select", reason="registered-installation-needs-inspection",
                        candidates=[], rejected=existing, **base_extra)
    return dict(mode="fresh", candidates=[], rejected=deduped_rejected, **base_extra)
