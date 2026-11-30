"""Qt presentation adapter. No capture, hotkey polling, Tk import or solver copy."""
from __future__ import annotations

from pathlib import Path
import json
import sys
import threading
from PySide6.QtCore import (QAbstractListModel, QObject, Property, QRunnable,
                            QThreadPool, Qt, Signal, Slot, QUrl)

from client_paths import RESOURCE_ROOT as ROOT, WORK_ROOT, runtime_paths, bundled_author_root
sys.path.insert(0, str(ROOT / "app"))
from season_context import SEASONS, season_label, is_retired_mode
from map_resource_context import load_browse_context
from season_map_resources import browse_modes
from star_map_import import inspect_package, install_package
from resource_transaction import assert_resources_ready, resource_read_lock


class WorkSignals(QObject):
    done = Signal(object, object)


class Work(QRunnable):
    def __init__(self, function):
        super().__init__()
        self.function = function
        self.signals = WorkSignals()

    def run(self):
        try:
            self.signals.done.emit(self.function(), None)
        except Exception as error:
            self.signals.done.emit(None, str(error))


class ResourceRows(QAbstractListModel):
    fields = ("key", "title", "mapId", "floor", "variant", "imageUrl", "available")

    def __init__(self):
        super().__init__()
        self.rows = []
        self.mutations = 0

    def roleNames(self):
        return {Qt.UserRole + index + 1: name.encode() for index, name in enumerate(self.fields)}

    def rowCount(self, parent=None):
        return len(self.rows) if parent is None or not parent.isValid() else 0

    def data(self, index, role):
        position = role - Qt.UserRole - 1
        if index.isValid() and 0 <= position < len(self.fields):
            return self.rows[index.row()][self.fields[position]]
        return None

    def reconcile(self, rows):
        """Stable keys; unchanged refresh has zero model signals / delegate churn."""
        wanted = {row["key"] for row in rows}
        for index in range(len(self.rows) - 1, -1, -1):
            if self.rows[index]["key"] not in wanted:
                self.beginRemoveRows(self.index(-1, -1), index, index)
                self.rows.pop(index)
                self.endRemoveRows()
                self.mutations += 1
        for index, row in enumerate(rows):
            current = next((i for i, item in enumerate(self.rows) if item["key"] == row["key"]), -1)
            if current < 0:
                self.beginInsertRows(self.index(-1, -1), index, index)
                self.rows.insert(index, row)
                self.endInsertRows()
                self.mutations += 1
            else:
                if current != index:
                    self.beginMoveRows(self.index(-1, -1), current, current,
                                       self.index(-1, -1), index if current > index else index + 1)
                    self.rows.insert(index, self.rows.pop(current))
                    self.endMoveRows()
                    self.mutations += 1
                changed = [Qt.UserRole + n + 1 for n, name in enumerate(self.fields)
                           if self.rows[index][name] != row[name]]
                if changed:
                    self.rows[index] = row
                    self.dataChanged.emit(self.index(index, 0), self.index(index, 0), changed)
                    self.mutations += 1


class GalleryProfiles(ResourceRows):
    fields = ('modelData',)

    def reconcile_profiles(self, profiles):
        rows = [dict(key='author:' + row['id'], modelData=dict(row, importCard=False)) for row in profiles]
        rows.append(dict(key='action:import', modelData=dict(importCard=True, id='', name='',
                         availableMaps=0, mapCount=0, previewUrl='')))
        self.reconcile(rows)


class Backend(QObject):
    changed = Signal()
    viewChanging = Signal(str)
    viewChanged = Signal(str)
    confirmReplacement = Signal(str)
    overlayRequested = Signal()
    clickThroughRequested = Signal(bool)

    def __init__(self, sandbox, *, resource_resolver=None, gallery_images=None, defer_loading=False):
        super().__init__()
        self.paths = runtime_paths(sandbox)
        self.resource_resolver = resource_resolver
        self._context_available = None
        self.gallery_images = gallery_images
        self._defer_loading = bool(defer_loading)
        self._active, self._refresh_pending = not self._defer_loading, False
        self.sandbox = self.paths.installation_root
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self.model = ResourceRows()
        self.preview_model = ResourceRows()
        self.gallery_profiles = GalleryProfiles()
        self.context = None
        self._season = "s0"
        self._mode, self._profile, self._floor, self._query = "nightmare", "", "", ""
        self._busy, self._importing, self._message = False, False, "正在读取实验资源…"
        self._click_through = False
        self._selected = ""
        self._selection = {}
        self._profiles = []
        self.gallery_profiles.reconcile_profiles([])
        self._selections = {}
        self._mode_profiles = {}
        self._context_floors = {}
        self._cancel = threading.Event()
        self._generation = 0
        self._jobs = set()
        self._pending = None
        self._import_notice = ""
        self._shutting_down = False
        self.stale_results = 0
        self.refresh()

    season = Property(str, lambda s: s._season, notify=changed)
    seasonOptions = Property("QVariantList", lambda s: s._season_options(), notify=changed)
    mode = Property(str, lambda s: s._mode, notify=changed)
    profiles = Property("QVariantList", lambda s: s._profiles, notify=changed)
    galleryProfileModel = Property(QObject, lambda s: s.gallery_profiles, constant=True)
    profileId = Property(str, lambda s: s._profile, notify=changed)
    floor = Property(str, lambda s: s._floor, notify=changed)
    floorOptions = Property("QVariantList", lambda s: s._floor_options(), notify=changed)
    busy = Property(bool, lambda s: s._busy, notify=changed)
    importing = Property(bool, lambda s: s._importing, notify=changed)
    clickThrough = Property(bool, lambda s: s._click_through, notify=changed)
    message = Property(str, lambda s: s._message, notify=changed)
    hasError = Property(bool, lambda s: s._message.startswith(("资源读取失败", "导入失败")), notify=changed)
    selectedKey = Property(str, lambda s: s._selected, notify=changed)
    selectedRow = Property(int, lambda s: next((i for i, row in enumerate(s.model.rows)
                                               if row["key"] == s._selected), -1), notify=changed)
    selectedTitle = Property(str, lambda s: s._selection.get("title", "先选一张地图"), notify=changed)
    selectedImage = Property(str, lambda s: s._selection.get("imageUrl", ""), notify=changed)
    selectedFloor = Property(str, lambda s: s._selection.get("floor", ""), notify=changed)
    selectedFloorLabel = Property(str, lambda s: next((row["name"] for row in s._floor_options()
        if row["value"] == s._selection.get("floor") and row["value"]), ""), notify=changed)
    count = Property(int, lambda s: len(s.model.rows), notify=changed)
    # A map is one installed map identity with at least one available layer.
    # Floors and route variants stay browseable rows, but do not add maps.
    mapCount = Property(int, lambda s: len({row["mapId"] for row in s.model.rows if row["available"]}), notify=changed)
    previewModel = Property(QObject, lambda s: s.preview_model, constant=True)
    viewKey = Property(str, lambda s: f"{s._season}/{s._mode}/{s._profile}/{s._floor}/{s._query}", notify=changed)

    def _season_options(self):
        from season_context import season_options
        rows = season_options()
        if callable(self._context_available):
            filtered = []
            for row in rows:
                for mode, capability in row["capabilities"].items():
                    capability["available"] = bool(self._context_available(row["id"], mode))
                if any(capability["available"] for capability in row["capabilities"].values()):
                    filtered.append(row)
            return filtered
        return rows

    def _floor_options(self):
        if self.resource_resolver is not None:
            result = [dict(name='全部楼层', value='')]
            if self.context is not None and self.context.pack is not None:
                metadata = self.context.floor_metadata or {}
                result.extend(dict(name=metadata.get(str(floor), {}).get('label', str(floor)),
                    value=str(floor)) for floor in self.context.pack.floors)
            return result
        if self._season == "s0":
            return [dict(name=name, value=value) for name, value in
                    (("全部楼层", ""), ("1 楼", "1"), ("2 楼", "2"), ("B1 地下室", "B1"))]
        metadata = getattr(self.context, "floor_metadata", None) or {}
        return [dict(name="全部楼层", value="")] + [
            dict(name=metadata.get(f"source-height-{height}", {}).get("label", f"源高度 {height}"),
                 value=f"source-height-{height}") for height in (4, 3, 2, 1)]

    def _set_profiles(self, profiles):
        self._profiles = profiles
        self.gallery_profiles.reconcile_profiles(profiles)

    def _image_url(self, path):
        if self.resource_resolver is not None:
            return self.gallery_images.url(path) if self.gallery_images is not None else ''
        return self._preview_url(path, self.context.path_stamps, self._season)

    @Slot()
    def invalidateResources(self):
        """Revoke imported pixels immediately, preserving rows/selection keys."""
        if self.gallery_images is not None:
            self.gallery_images.clear()
            self._set_profiles([dict(profile, previewUrl='') for profile in self._profiles])
            for model in (self.model, self.preview_model):
                model.reconcile([dict(row, imageUrl='', available=False) for row in model.rows])
            self._selection = next((row for row in self.model.rows if row['key'] == self._selected), {})
        self.refresh()

    def _submit(self, function, callback):
        job = Work(function)
        self._jobs.add(job)
        def receive(result, error):
            self._jobs.discard(job)
            if not self._shutting_down:
                callback(result, error)
        job.signals.done.connect(receive, Qt.QueuedConnection)
        self.pool.start(job)

    @Slot()
    def refresh(self):
        if self._shutting_down:
            return
        self._cancel.set()
        self._cancel = cancel = threading.Event()
        self._generation += 1
        if self._defer_loading and not self._active:
            self._refresh_pending = True
            self._busy = False
            self.changed.emit()
            return
        self._refresh_pending = False
        generation, mode, season, initial_view = self._generation, self._mode, self._season, self.viewKey
        self._busy = True
        self._message = '正在读取地图资源…'
        self.changed.emit()
        def loaded(context, error):
            if generation != self._generation or (mode, season) != (self._mode, self._season):
                self.stale_results += 1
                return
            self._busy = False
            if self._defer_loading and not self._active:
                # The worker drains independently of page visibility. Keep no
                # hidden image/model result; resume reads the current snapshot.
                self._refresh_pending = True
                self.changed.emit()
                return
            if error or context.error:
                self.context = None
                self._set_profiles([])
                if self.gallery_images is not None:
                    self.gallery_images.clear()
                self.model.reconcile([])
                self.preview_model.reconcile([])
                self._selected, self._selection = "", {}
                self._message = f"资源读取失败：{error or context.error}"
            else:
                self.context = context
                if self.gallery_images is not None:
                    self.gallery_images.publish(getattr(context, 'assets', None))
                # Keep all declarations in the read context for package repair,
                # but only offer authors with actual local images in the gallery.
                from generic_author_package import is_generic_profile
                self._set_profiles([{"id": p.profile_id, "name": p.name, "packageId": p.package_id or "",
                                   "packageKey": (getattr(context, 'package_keys', None) or {}).get(p.profile_id, ""),
                                   "runtimeSelectable": season == "s0" or is_generic_profile(p.profile_id) or p.profile_id in {"s1-jiaye-handnotes", "s1-aichicu-routes", "s1-native-structure", "shared-structure"} or self.resource_resolver is not None,
                                   "runtimeProfileId": "shared-structure" if p.profile_id == "s1-native-structure" else p.profile_id,
                                   "available": p.available_layers,
                                   "availableMaps": p.available_maps, "mapCount": p.map_count,
                                   "userProvided": self.resource_resolver is not None and p.profile_id not in {"shared-structure", "s1-native-structure"},
                                   "previewUrl": self._image_url(p.first_preview[2])
                                       if p.first_preview else ""} for p in context.profiles
                                  if p.available_layers > 0])
                if self._profile not in {p["id"] for p in self._profiles}:
                    self._profile = next((p["id"] for p in self._profiles if p["available"]),
                                         self._profiles[0]["id"] if self._profiles else "")
                self._apply_rows()
                self._message = ('\n'.join(context.warnings) if not self._profiles and context.warnings else
                                f"{season.upper()} 图库 · 已读取 {self.mapCount} 份图"
                                 if season != "s0" else self._import_notice or f"已读取 {self.mapCount} 份图")
                if self.resource_resolver is not None and self._profiles:
                    notice = ('配准由作者提供，尚未复核。',) if any(p['userProvided'] for p in self._profiles) else ()
                    if context.warnings or notice:
                        self._message += '\n' + '\n'.join((*context.warnings, *notice))
            self.changed.emit()
            if self.viewKey != initial_view:
                self.viewChanged.emit(self.viewKey)
        def read():
            if self.resource_resolver is not None:
                from client_imported_browse import load_imported_browse_context
                return load_imported_browse_context(self.resource_resolver, mode, season=season,
                                                     cancelled=cancel.is_set)
            # The UI stays responsive while its worker waits for an author
            # transaction. Never cache the intermediate on-disk removal state.
            with resource_read_lock(self.sandbox, wait=True, cancelled=cancel.is_set):
                assert_resources_ready(self.sandbox)
                return load_browse_context(self.paths.resource_root, mode, season=season, cancelled=cancel.is_set,
                                           display_fallback_root=bundled_author_root())
        self._submit(read, loaded)

    @Slot(bool)
    def setActive(self, active):
        if self._shutting_down:
            return
        active = bool(active)
        if active == self._active:
            return
        self._active = active
        if active and self._refresh_pending:
            self.refresh()

    @staticmethod
    def _preview_url(path, stamps, season="s0"):
        stamp = stamps.get(Path(path))
        if not stamp:
            return ""
        url = QUrl.fromLocalFile(str(path))
        url.setQuery(f"v={'-'.join(map(str, stamp))}&season={season}")
        return url.toString()

    def _apply_rows(self):
        # A remembered floor can outlive a structure upgrade. Clear it only
        # after the imported pack has actually loaded, so an in-flight context
        # switch does not wipe the floor saved for the previous pack.
        if (self.resource_resolver is not None and self.context is not None
                and getattr(self.context, "pack", None) is not None and self._floor):
            floors = {str(floor) for floor in self.context.pack.floors}
            if self._floor not in floors:
                self._floor = ""
                self._context_floors[(self._season, self._mode)] = ""
        rows = []
        profile = next((p for p in self.context.profiles if p.profile_id == self._profile), None) if self.context else None
        if profile:
            for item in profile.maps:
                if self._query and self._query.casefold() not in (item.name + " " + item.id).casefold():
                    continue
                for variant in item.variants:
                    for floor, path in variant.layers.items():
                        if self._floor and str(floor) != self._floor:
                            continue
                        path = Path(path)
                        stamp = self.context.path_stamps.get(path)
                        # The S1 producer hash also binds the preview cache.
                        image_url = self._image_url(path)
                        rows.append(dict(key=f"{self._season}/{self._mode}/{self._profile}/{item.id}/{variant.id}/{floor}",
                                         title=item.name, mapId=item.id, floor=str(floor),
                                         variant=variant.name, imageUrl=image_url,
                                         available=bool(stamp)))
                        if self._season == "s1":
                            rows[-1].update(dict((getattr(self.context, "floor_metadata", None) or {}).get(str(floor), {})))
        self.model.reconcile(rows)
        previews, seen = [], set()
        for row in rows:
            if row["available"] and row["mapId"] not in seen:
                previews.append(row)
                seen.add(row["mapId"])
            if len(previews) == 3:
                break
        self.preview_model.reconcile(previews)
        match = next((r for r in rows if r["key"] == self._selected), None)
        if match:
            self._selection = match
        else:
            self._selection = {}
            self._selected = ""

    def _change(self, field, value):
        if getattr(self, field) == value:
            return
        self.viewChanging.emit(self.viewKey)
        self._selections[self.viewKey] = self._selected
        setattr(self, field, value)
        self._selected = self._selections.get(self.viewKey, "")
        self._apply_rows()
        if self._message.startswith("已读取"):
            self._message = f"已读取 {self.mapCount} 份图"
        self.changed.emit()
        self.viewChanged.emit(self.viewKey)

    @Slot(str)
    def setSeason(self, value):
        self.setContext(value, self._mode)

    @Slot(str, str)
    def setContext(self, season, mode):
        if season not in SEASONS or mode not in browse_modes(season) or is_retired_mode(mode, season=season):
            return
        if (season, mode) == (self._season, self._mode):
            return
        if self._context_available is not None and not self._context_available(season, mode):
            self._message = '请先导入此模式的基础结构包。'
            self.changed.emit()
            return
        # A combined selection is one transition, not a visit to an intermediate
        # season/difficulty. Preserve only the real view being left.
        self.viewChanging.emit(self.viewKey)
        self._selections[self.viewKey] = self._selected
        self._mode_profiles[(self._season, self._mode)] = self._profile
        self._context_floors[(self._season, self._mode)] = self._floor
        self._season, self._mode = season, mode
        self._floor = self._context_floors.get((season, mode), "")
        self.context = None
        self._set_profiles([])
        if self.gallery_images is not None:
            self.gallery_images.clear()
        self.model.reconcile([])
        self.preview_model.reconcile([])
        self._profile = self._mode_profiles.get((season, mode), "")
        self._selection = {}
        self._selected = self._selections.get(self.viewKey, "")
        self.refresh()
        self.changed.emit()
        self.viewChanged.emit(self.viewKey)

    @Slot(str)
    def setMode(self, value):
        self.setContext(self._season, value)

    def setContextAvailability(self, provider):
        if not callable(provider):
            raise TypeError('context availability must be callable')
        self._context_available = provider

    @Slot(str)
    def setProfile(self, value):
        if value in {p["id"] for p in self._profiles}:
            self._change("_profile", value)

    @Slot(str)
    def setFloor(self, value):
        if value in {row["value"] for row in self._floor_options()}:
            self._change("_floor", value)

    @Slot()
    def clearGallerySearch(self):
        """The production gallery has no search; discard any old hidden filter.

        Keep the separate laboratory browser's search API and view history.
        """
        self._change("_query", "")

    @Slot(str)
    def search(self, value):
        self._change("_query", value.strip())

    @Slot()
    def selectFirstLayer(self):
        """Match the old author-card preview's initial map selection."""
        if self._selected or not self.model.rows:
            return
        row = next((row for row in self.model.rows if row["available"]), self.model.rows[0])
        self.select(row["key"])

    @Slot(str)
    def select(self, key):
        if key == self._selected:
            return
        row = next((r for r in self.model.rows if r["key"] == key), None)
        if row:
            self._selected, self._selection = key, row
            self.changed.emit()

    @Slot()
    def showOverlay(self):
        self.overlayRequested.emit()

    @Slot(bool)
    def setClickThrough(self, enabled):
        self._click_through = enabled
        self.changed.emit()
        self.clickThroughRequested.emit(enabled)

    @Slot(str)
    def importArchive(self, value):
        if self._importing or self._pending:
            return
        if self._season != "s0":
            self._message = f"{season_label(self._season)} 资源待补齐，不能向该赛季导入 S0 图包"
            self.changed.emit()
            return
        path = Path(QUrl(value).toLocalFile())
        self._importing = True
        self._import_notice = ""
        self._message = "正在校验图包…"
        self.changed.emit()
        def inspected(result, error):
            if error:
                self._finish_import(None, error)
            elif result.get("replaceFiles"):
                self._pending = (path, result["archiveSha256"])
                self.confirmReplacement.emit(f"将覆盖实验副本中的 {len(result['replaceFiles'])} 个文件。继续？")
            else:
                self._install(path, result["archiveSha256"])
        self._submit(lambda: inspect_package(path, self.sandbox, season="s0"), inspected)

    @Slot(bool)
    def confirmImport(self, accepted):
        if self._pending:
            path, digest = self._pending
            self._pending = None
            if accepted:
                self._install(path, digest)
            else:
                self._importing = False
                self._message = "已取消覆盖"
                self.changed.emit()

    def _install(self, path, digest):
        self._submit(lambda: install_package(path, self.sandbox, season="s0", application_stopped=True,
                                            expected_archive_sha256=digest), self._finish_import)

    def _finish_import(self, result, error):
        self._importing = False
        self._message = f"导入失败：{error}" if error else "图包已导入实验副本"
        self._import_notice = self._message if not error else ""
        self.changed.emit()
        if not error:
            self.refresh()

    def shutdown(self):
        self._shutting_down = True
        self._cancel.set()
        if self.gallery_images is not None:
            self.gallery_images.clear()
        self.pool.clear()
        # Finish any import transaction before process exit; never abandon a writer.
        self.pool.waitForDone()
