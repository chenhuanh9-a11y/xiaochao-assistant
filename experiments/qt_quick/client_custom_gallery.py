"""Qt adapter for the existing gallery store and road planner; no game owner."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
import math
import numpy as np
import os
from pathlib import Path
import re
import sys
import tempfile
import threading

from PySide6.QtCore import QObject, Property, QRunnable, QThreadPool, QTimer, Qt, QUrl, Signal, Slot

from client_paths import APP_ROOT, runtime_paths, editor_library_usable, _no_links
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))
from route_scopes import SCOPES
import fourth_floor_routes as fourth
from scoped_route_library import ScopedRouteLibrary
from custom_maps import (BASE_THEMES, BASE_THEME_MAP, COLORS, DEFAULT_COLOR, DEFAULT_GALLERY_FILE,
                         DEFAULT_THEME, FLOORS, FLOOR_LABELS, GALLERY_MAX_BYTES, GALLERY_SCHEMA, HIGHLIGHT_COLORS,
                         LINE_WIDTHS, MAX_POINTS, ROUTE_STYLE, CustomMapLibrary, GalleryStore,
                         RouteError, encode_gallery, insertion_index, marker_groups, recolor_base_image,
                         shared_color_runs)
from route_length import (UNIT_SHORT_DESCRIPTION, empty_route_length, map_floor_ids,
                          map_reference_span, summarize_route_length)


def _sharing_note(maps):
    """Explain lossy fields without changing the local gallery or the archive."""
    has_fourth = has_local_style = False
    for entry in maps.values():
        has_fourth |= bool(entry.get("b4Drawing"))
        for point in entry.get("points", []):
            has_fourth |= point.get("floor") == "-4"
            has_local_style |= point.get("width") in ("thin", "thick") or bool(point.get("highlight"))
            if has_fourth and has_local_style:
                break
        if has_fourth and has_local_style:
            break
    lines = []
    if has_fourth:
        lines.append("B4 会分享彩色线条，矿车目标和完整跨层顺序不会随包保存。")
    if has_local_style:
        lines.append("自定义线宽和房间高亮仅保留在本机。")
    return " ".join(lines)


def _shared_opening_floor(gallery, map_id, current, available):
    """Open a shared map on one of its targets or its published B4 strokes."""
    if not (gallery.get("source") or gallery.get("originWorkId")):
        return current
    row = gallery.get("maps", {}).get(map_id, {})
    targets = [p["floor"] for p in row.get("points", []) if p.get("floor") in available]
    if row.get("b4Drawing") and "-4" in available:
        targets.append("-4")
    return current if not targets or current in targets else targets[0]


def _draft_opening_floor(current, floors, points, segments, graph):
    """Retain a visible waypoint or pass-through line when reopening a personal draft."""
    targets = [p["floor"] for p in points if p.get("floor") in floors]
    if not targets or current in targets:
        return current
    if any(graph.floor_lines([leg], current) for leg in segments):
        return current
    return targets[0]


def _outline_floors(library, graph):
    """Room anchors allow routing even when this map has no room polygons."""
    if not getattr(library, "has_true_rooms", False):
        return []
    return [fid for fid, area in graph.floors.items() if getattr(area, "has_true_rooms", True)]


class _Signals(QObject):
    done = Signal(object, object)


class _Job(QRunnable):
    def __init__(self, function):
        super().__init__()
        self.function = function
        self.signals = _Signals()

    def run(self):
        try:
            state, error = self.function()
        except Exception as error:
            self.signals.done.emit(None, str(error))
            return
        self.signals.done.emit(state, None if error is None else str(error))


def _file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


class CustomGalleryService(QObject):
    """All writes stay in the explicitly marked Qt sandbox, on one worker."""
    changed = Signal()
    galleriesChanged = Signal()
    scopeChanged = Signal()
    confirmationRequested = Signal(str, str)

    def __init__(self, sandbox, *, library=None, default_path=DEFAULT_GALLERY_FILE, resource_resolver=None):
        super().__init__()
        self._scope_id = "legacy-nightmare"
        self._scope_snapshots = {}
        self._resource_resolver = resource_resolver
        self.paths = runtime_paths(sandbox)
        self.sandbox = self.paths.installation_root
        self.path = self.paths.custom_galleries_path
        self.exports = self.sandbox / "exports"
        self.library = library or CustomMapLibrary(self.paths.editor_base_root)
        self._injected_library = library is not None
        self._legacy_library_root = self.library.root
        self._library_root = self.library.root
        self._committed_lock = threading.RLock()
        self._committed = {}
        self._sharing_notes = {}
        self._committed_generation = 0
        self._committed_library = self.library
        self.default_path = Path(default_path)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self._store = None
        self._data_error = ""
        self._digest = None
        self._job = None
        self._closed = False
        self._busy = False
        self._refresh_pending = False
        self._resource_generation = 0
        self._preview_revision = 0
        self._resource_refreshing = False
        self._plaza_pending = None
        self._pending = None
        self._gallery = "default"
        self._map = ""
        self._floor = "1"
        self._color = DEFAULT_COLOR
        self._line_width = "normal"
        self._start = False
        self._past, self._future = [], []
        self._status = ""
        self._route_reloaded = False
        self._use_handler = None
        self._in_use = ""
        self._editing = False
        self._map_metadata = []
        self._map_length_cache = OrderedDict()
        self._map_span_cache = {}
        self._card_job = None
        self._card_timer = QTimer(self)
        self._card_timer.setSingleShot(True)
        self._card_timer.timeout.connect(self._measure_next_card)
        self._state = dict(galleries=[], maps=[], floors=[], points=[], lines=[], markers=[], highlights=[],
                           routeLength=empty_route_length(), mapComparisons=[],
                           routeLengthUnitDescription=UNIT_SHORT_DESCRIPTION,
                           selectedGallery="default", selectedMap="", selectedFloor="1", readonly=True,
                           imageUrl="", imageWidth=0, imageHeight=0, planError="", firstGap=0, canUndo=False,
                           canRedo=False, available=False, libraryMessage="正在读取自定义图集")
        self._message = ""
        QTimer.singleShot(0, self.refresh)

    def _snapshot(self):
        from route_scopes import sync_dynamic_scopes_from_seasons
        sync_dynamic_scopes_from_seasons()
        scope = SCOPES[self._scope_id]
        return dict(deepcopy(self._state), scopeId=scope.id, season=scope.season, scenario=scope.scenario, mode=scope.mode,
                    runtimeMode=scope.runtime_mode,
                    scopeOptions=[dict(id=x.id, name=x.label, season=x.season, mode=x.mode, runtimeMode=x.runtime_mode) for x in SCOPES.values()], busy=self._busy, message=self._message,
                    pendingKind=self._pending["kind"] if self._pending else "",
                    color=self._color, colors=[dict(value=c, name=n) for c, n in COLORS],
                    lineWidth=self._line_width,
                    lineWidths=[dict(id=k, name=n, scale=s) for k, n, s in LINE_WIDTHS],
                    highlightColors=[dict(value=c, name=n) for c, n in HIGHLIGHT_COLORS],
                    themes=[dict(id=tid, name=name) for tid, name, _, _ in BASE_THEMES],
                    style=dict(ROUTE_STYLE),
                    newStart=self._start, editing=self._editing,
                    canUse=self._use_handler is not None and not self._data_error, inUse=self._in_use)

    snapshot = Property("QVariantMap", _snapshot, notify=changed)
    busy = Property(bool, lambda s: s._busy, notify=changed)
    message = Property(str, lambda s: s._message, notify=changed)
    pendingWrites = Property(bool, lambda s: s._plaza_pending is not None, notify=changed)

    def _export_directory_url(self):
        try:
            _no_links(self.exports)
            if self.exports.is_dir():
                return QUrl.fromLocalFile(str(self.exports))
        except (OSError, ValueError):
            pass
        return QUrl.fromLocalFile(str(self.sandbox))

    exportDirectoryUrl = Property(QUrl, _export_directory_url, notify=changed)

    def _load(self):
        previous_digest = self._digest
        previous_route = None
        if self._store is not None and self._gallery and self._map:
            try:
                previous_route = (self._gallery, self._map, self._store.route(self._gallery, self._map),
                                  self._store.fourth_drawing(self._gallery, self._map))
            except (OSError, ValueError, KeyError, TypeError):
                previous_route = None
        self._data_error = ""
        try:
            if self.path.exists():
                if self.path.is_symlink() or self.path.stat().st_size > GALLERY_MAX_BYTES:
                    raise ValueError("图库文件不可读取")
                data = json.loads(self.path.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict) or data.get("schema") != GALLERY_SCHEMA or not isinstance(data.get("galleries"), list):
                    raise ValueError("图库文件格式不兼容")
                if data.get("routeCatalogId") != (self._scope_id if self._scope_id != "legacy-nightmare" else None):
                    raise ValueError("图库文件的场景或难度不一致")
        except (OSError, ValueError) as error:
            self._data_error = f"{error}；原文件已保留，当前仅浏览地图。请备份并检查 custom-galleries.json 后刷新。"
        store_path = self.path / "read-only" if self._data_error else self.path
        self._store = GalleryStore(store_path, self.default_path if self._scope_id == "legacy-nightmare" else self.path.parent / "no-bundled-default.json",
            scope=SCOPES[self._scope_id] if self._scope_id != "legacy-nightmare" else None,
            legacy_path=(self.paths.settings_path.with_name("custom-routes.json") if self.paths.production
                         else self.sandbox / "qt-no-implicit-legacy-import.json"))
        self._data_error = self._data_error or self._store.load_error
        self.library = self._build_library_for_scope(self._scope_id, self._library_root)
        self._cache_map_metadata()
        self._digest = None if self._data_error else _file_digest(self.path)
        self._publish_committed()
        if previous_route is not None and previous_digest != self._digest:
            gid, mid, old_points, old_ink = previous_route
            try:
                new_points = self._store.route(gid, mid)
            except (OSError, ValueError, KeyError, TypeError):
                new_points = None
            if new_points != old_points or old_ink != self._store.fourth_drawing(gid, mid):
                # The undo stack still names the pre-reload route. Applying it
                # would overwrite the route that was just read from disk.
                self._past, self._future = [], []
                self._route_reloaded = True

    def _build_library_for_scope(self, scope_id, root):
        primary = (CustomMapLibrary(root) if scope_id == "legacy-nightmare"
                   else ScopedRouteLibrary(root, scope_id))
        if primary.available or self._resource_resolver is None or scope_id not in SCOPES:
            return primary
        from imported_structure_route_library import ImportedStructureRouteLibrary
        imported = ImportedStructureRouteLibrary(
            self._resource_resolver, SCOPES[scope_id], self.paths.work_root / "editor-structure-cache"
        )
        return imported if imported.available or imported.version else primary

    def _restore_scoped_snapshots(self):
        """Rebuild inactive scopes, discarding stale entries even if a reload fails."""
        from custom_maps import _clean_gallery
        root = self.paths.resource_root / "assets/android-route-editor"
        if not root.exists():
            from client_paths import RESOURCE_ROOT
            root = RESOURCE_ROOT / "assets/android-route-editor"
        restored = {}
        for scope in tuple(SCOPES.values()):
            if scope.id == self._scope_id:
                continue
            legacy = scope.id == "legacy-nightmare"
            path = (self.paths.custom_galleries_path if legacy else
                    self.paths.settings_path.parent / "route-galleries" / scope.id / "galleries.json")
            try:
                _no_links(path)
                digest = None
                rows = {"default": dict(id="default", name="默认路线", maps={})}
                if legacy and self.default_path.is_file():
                    default = _clean_gallery(json.loads(self.default_path.read_bytes()))
                    if default:
                        rows["default"] = dict(default, id="default")
                if path.exists():
                    if path.stat().st_size > GALLERY_MAX_BYTES:
                        continue
                    payload = path.read_bytes()
                    raw = json.loads(payload.decode("utf-8-sig"))
                    if (raw.get("schema") != GALLERY_SCHEMA or not isinstance(raw.get("galleries"), list)
                            or raw.get("routeCatalogId") != (None if legacy else scope.id)):
                        continue
                    digest = hashlib.sha256(payload).hexdigest()
                    for item in raw["galleries"]:
                        row = _clean_gallery(item, scope=None if legacy else scope)
                        if row and row["id"] != "default":
                            rows[row["id"]] = row
                library = self._build_library_for_scope(scope.id, self._legacy_library_root if legacy else root)
                restored[scope.id] = dict(library=library, galleries=rows, digest=digest, path=path,
                                          revision=0, error="")
            except (OSError, ValueError, TypeError, AttributeError):
                continue
        with self._committed_lock:
            if self._scope_id in self._scope_snapshots:
                restored[self._scope_id] = self._scope_snapshots[self._scope_id]
            self._scope_snapshots = restored

    def _cache_map_metadata(self):
        """Verify thumbnails once per library refresh, never per route write."""
        rows = []
        for mid, name in self.library.maps():
            row = dict(id=mid, name=name, thumbnailUrl="", thumbnailError="")
            try:
                if hasattr(self.library, "map_floors"):
                    floors = self.library.map_floors(mid)
                    floor = floors[0]
                elif isinstance(self.library, ScopedRouteLibrary):
                    floor = self.library.floor_ids[0]
                else:
                    graph = self.library.graph(mid)
                    floor_candidates = getattr(self.library, "floor_ids", FLOORS)
                    floor = next(f for f in floor_candidates if f in graph.floors)
                asset = self.library.floor(mid, floor)
                row["thumbnailUrl"] = QUrl.fromLocalFile(str(asset.image_path)).toString()
            except (OSError, ValueError, KeyError, TypeError, StopIteration) as error:
                row["thumbnailError"] = str(error)
            rows.append(row)
        self._map_metadata = rows
        self._map_length_cache.clear()
        self._map_span_cache.clear()

    def _map_reference_span(self, map_id, floors=None):
        key = (id(self.library), str(map_id))
        if key not in self._map_span_cache:
            self._map_span_cache[key] = map_reference_span(self.library, str(map_id), floors=floors)
        return self._map_span_cache[key]

    def _route_length_for_map(self, map_id, points, *, graph=None, segments=None, floors=None,
                              plan_error="", ink=None, cached_only=False):
        mid = str(map_id)
        pts = list(points or ())
        floor_labels = getattr(self.library, "floor_labels", FLOOR_LABELS)
        sig = json.dumps(pts, sort_keys=True, separators=(",", ":"))
        ink_hash = hashlib.sha256(json.dumps(ink, sort_keys=True).encode()).digest() if ink else None
        cache_key = (id(self.library), mid, sig, ink_hash)
        if not plan_error and segments is None and cache_key in self._map_length_cache:
            self._map_length_cache.move_to_end(cache_key)
            return self._map_length_cache[cache_key]
        if len(pts) < 2 and not ink and not plan_error and graph is None:
            floor_list = list(floors or ())
            ref_span = self._map_reference_span(mid, floors=floor_list) if floor_list else 0.0
            summary = summarize_route_length(
                None, (), floor_list, floor_labels, ref_span, points=pts, error=""
            )
            self._map_length_cache[cache_key] = summary
            while len(self._map_length_cache) > 256:
                self._map_length_cache.popitem(last=False)
            return summary
        if cached_only:
            return None
        try:
            if graph is None:
                graph = self.library.graph(mid)
            floor_list = list(floors) if floors else map_floor_ids(self.library, mid, graph=graph)
            err = str(plan_error or "")
            planned = segments
            if planned is None and not err:
                try:
                    planned = graph.plan(pts) if len(pts) >= 2 else []
                    if len(pts) >= 2:
                        err = getattr(graph, "plan_warning", "")
                    if ink:
                        planned = fourth.display_segments(self.library, mid, ink) + planned
                except RouteError as error:
                    planned = []
                    err = str(error)
            ref_span = self._map_reference_span(mid, floors=floor_list)
            summary = summarize_route_length(
                graph, planned or (), floor_list, floor_labels, ref_span, points=pts, error=err
            )
        except (OSError, ValueError, KeyError, TypeError, RouteError) as error:
            summary = empty_route_length(list(floors or ()), floor_labels, 0.0, error=str(error))
        self._map_length_cache[cache_key] = summary
        while len(self._map_length_cache) > 256:
            self._map_length_cache.popitem(last=False)
        return summary

    @staticmethod
    def _card_length(summary):
        if summary is None:
            return dict(routeLengthPending=True, routeLengthUnits=0.0, routeLengthText="估算中…",
                        routeLengthError=False, routeLengthFloorText="", routeLengthTooltip="")
        return dict(routeLengthPending=False, routeLengthUnits=summary["totalUnits"],
                    routeLengthText=summary["totalText"], routeLengthError=summary["error"],
                    routeLengthFloorText=summary["compactFloorText"], routeLengthTooltip=summary["tooltipText"])

    def _queue_card_lengths(self):
        if (not self._closed and not self._busy and not self._editing and self._card_job is None
                and any(row.get("routeLengthPending") for row in self._state["maps"])):
            self._card_timer.start(250)

    @Slot()
    def _measure_next_card(self):
        """Keep the gallery usable while the existing worker processes one idle card at a time."""
        if self._closed or self._busy or self._editing or self._card_job is not None:
            return
        state = self._state
        row = next((r for r in state["maps"] if r.get("routeLengthPending")), None)
        if row is None:
            return
        mid, gid = row["id"], state["selectedGallery"]

        def work():
            # A foreground selection or refresh may have overtaken this job.
            if self._closed or self._busy or self._state is not state:
                return None, None
            return self._route_length_for_map(mid, self._store.route(gid, mid),
                                              ink=self._store.fourth_drawing(gid, mid)), None

        def finished(summary, error):
            self._card_job = None
            if self._closed:
                return
            if not self._busy and self._state is state and (summary is not None or error is not None):
                if error is not None:
                    summary = empty_route_length(error=error or "路线规划待调整")
                row.update(self._card_length(summary))
                self.changed.emit()
            self._queue_card_lengths()

        job = self._card_job = _Job(work)
        job.signals.done.connect(finished, Qt.QueuedConnection)
        self.pool.start(job, -1)

    def _publish_committed(self):
        galleries = {gid: self._store.export(gid, include_source=True) for gid, _name, _ro in self._store.galleries()}
        notes = {gid: _sharing_note(gallery.get("maps", {})) for gid, gallery in galleries.items()
                 if gid != "default" and not gallery.get("source") and not gallery.get("originWorkId")}
        with self._committed_lock:
            def downloads(rows):
                return {gid: row for gid, row in rows.items() if row.get("source")}
            if downloads(self._committed) != downloads(galleries):
                self._preview_revision += 1
            self._committed = galleries
            self._sharing_notes = notes
            self._committed_generation += 1
            self._committed_library = self.library
            self._committed_digest = self._digest
            self._committed_revision = self._store.revision
            self._scope_snapshots[self._scope_id] = dict(library=self.library, galleries=deepcopy(galleries),
                digest=self._digest, path=self.path, revision=self._store.revision, error=self._data_error)

    def base_display_library(self):
        """Worker-safe immutable library snapshot for the original base renderer."""
        with self._committed_lock:
            return self._scope_snapshots.get("legacy-nightmare", {}).get("library", self._committed_library)

    def display_snapshot(self, gallery_id, map_id=None):
        """Pure worker-safe committed data; never exposes a mutating store/Qt property."""
        scope_id, gid = self.splitGalleryId(gallery_id)
        with self._committed_lock:
            saved = self._scope_snapshots.get(scope_id)
            if self._closed or self._resource_refreshing or saved is None or saved["error"]:
                return None
            row = saved["galleries"].get(gid)
            if row is None:
                return None
            route = row.get("maps", {}).get(str(map_id), {})
            result = dict(galleryId=str(gallery_id), galleryName=row["name"],
                points=deepcopy(route.get("points", [])), fourthDrawing=deepcopy(fourth.attachment(route)),
                theme=row.get("theme", DEFAULT_THEME),
                library=saved["library"], revision=saved["revision"], diskDigest=saved["digest"],
                scopeId=scope_id)
        if saved["path"].is_symlink() or _file_digest(saved["path"]) != result["diskDigest"]:
            return None
        return result

    @staticmethod
    def splitGalleryId(gallery_id):
        value = str(gallery_id)
        if "~" in value:
            scope_id, gid = value.split("~", 1)
            if scope_id in SCOPES and scope_id != "legacy-nightmare":
                return scope_id, gid
        return "legacy-nightmare", value

    @Slot(str, result=str)
    def profileGalleryId(self, gallery_id):
        return str(gallery_id) if self._scope_id == "legacy-nightmare" else self._scope_id + "~" + str(gallery_id)

    scopeId = Property(str, lambda s: s._scope_id, notify=scopeChanged)

    @Slot(str, str, result=bool)
    def selectContext(self, season, mode):
        from route_scopes import sync_dynamic_scopes_from_seasons
        sync_dynamic_scopes_from_seasons()
        target_season = str(season or "").strip().lower()
        target_mode = "difficult" if str(mode or "").strip().lower() in ("hard", "difficult") else "nightmare"
        for scope in SCOPES.values():
            if scope.season == target_season and scope.runtime_mode == target_mode:
                if scope.id == self._scope_id:
                    return True
                return bool(self.selectScope(scope.id))
        return False

    @Slot(str)
    def selectScope(self, scope_id, *, on_done=None):
        if scope_id not in SCOPES or scope_id == self._scope_id or self._busy or self._pending:
            return False
        def select():
            self._scope_id = scope_id
            self._resource_generation += 1
            self.path = (self.paths.custom_galleries_path if scope_id == "legacy-nightmare" else
                         self.paths.settings_path.parent / "route-galleries" / scope_id / "galleries.json")
            self._library_root = (self._legacy_library_root if scope_id == "legacy-nightmare" else
                                  self.paths.resource_root / "assets/android-route-editor")
            if scope_id != "legacy-nightmare" and not self._library_root.exists():
                from client_paths import RESOURCE_ROOT
                self._library_root = RESOURCE_ROOT / "assets/android-route-editor"
            self._gallery, self._map, self._floor = "default", "", SCOPES[scope_id].floors[0]
            self._editing = False
            self._past, self._future = [], []
            self._load()
        def finished(error):
            if not error:
                self.scopeChanged.emit()
            if on_done is not None:
                on_done(error)
        return self._run(select, on_done=finished)

    def _write(self, operation):
        if self._data_error:
            raise ValueError(self._data_error)
        if self.path.is_symlink() or not self.path.resolve().is_relative_to(self.sandbox):
            raise ValueError("图集路径不可写，原文件已保留")
        temporary = self.path.with_suffix(".tmp")
        if temporary.exists() or temporary.is_symlink():
            raise ValueError("图集暂存文件已存在，请检查后重试；原文件已保留")
        if _file_digest(self.path) != self._digest:
            self._load()
            raise ValueError("图集已被其他操作修改，请刷新后重试")
        try:
            result = operation()
            if result is False:
                raise OSError("图集保存失败")
            data = json.loads(self.path.read_text(encoding="utf-8"))
            expected = [{k: v for k, v in self._store.export(gid, include_source=True).items() if k != "schema"}
                        for gid, _name, _readonly in self._store.galleries() if gid != "default"]
            if data.get("schema") != GALLERY_SCHEMA or data.get("galleries") != expected:
                raise OSError("图集保存未完成，已恢复已保存内容")
            self._digest = _file_digest(self.path)
            self._publish_committed()
            return result
        except Exception:
            if temporary.is_file() and not temporary.is_symlink():
                temporary.unlink()
            self._load()
            raise

    def _state_for_selection(self, *, opening_card=False):
        store = self._store
        available = {row["id"] for row in self._map_metadata}
        galleries = []
        for gid, name, ro in store.galleries():
            saved = self._committed.get(gid, {})
            maps = saved.get("maps", {})
            galleries.append(dict(id=gid, name=name, readonly=ro, source=store.source(gid),
                                  sharingNote=self._sharing_notes.get(gid, ""),
                                  originWorkId=saved.get("originWorkId"), drawnCount=len(available & maps.keys())))
        if self._gallery not in [g["id"] for g in galleries]:
            self._gallery = galleries[0]["id"]
        drawn = available & store.drawn_maps(self._gallery)
        map_ids = [row["id"] for row in self._map_metadata]
        if self._map not in map_ids:
            self._map = map_ids[0] if map_ids else ""
        state = dict(galleries=galleries, maps=[], selectedGallery=self._gallery, selectedMap=self._map,
            galleryName=store.name(self._gallery), mapName=self.library.name(self._map),
            theme=store.theme(self._gallery),
            supportsTrueRooms=False, roomOutlineFloors=[],
            drawnCount=len(drawn), mapCount=len(self._map_metadata),
            selectedFloor=self._floor, floors=[], points=[], lines=[], markers=[], highlights=[], landmarks=[],
            routeLength=empty_route_length(), mapComparisons=[],
            routeLengthUnitDescription=UNIT_SHORT_DESCRIPTION,
            readonly=bool(self._data_error) or store.readonly(self._gallery),
            source=store.source(self._gallery), canDelete=not self._data_error and self._gallery != "default",
            imageUrl="", imageWidth=0, imageHeight=0, planError="", firstGap=0, available=self.library.available,
            libraryMessage=self.library.error, dataError=self._data_error, canUndo=bool(self._past), canRedo=bool(self._future))

        current_route_length = None
        # Even a single downloaded map can take seconds to solve on a cold
        # cache. Browsing and use need only the committed map list. Opening a
        # map still plans it, and single personal edits keep immediate feedback.
        defer_cards = len(drawn) > 1 or (bool(drawn) and bool(state["source"]))
        if self._map and (self._editing or not defer_cards):
            try:
                graph = self.library.graph(self._map)
            except (OSError, ValueError, KeyError, TypeError) as error:
                state.update(available=False, libraryMessage=f"地图资源无法读取：{error}")
            else:
                floors = [f for f in getattr(self.library, "floor_ids", FLOORS) if f in graph.floors]
                if self._floor not in floors:
                    self._floor = floors[0]
                outlines = _outline_floors(self.library, graph)
                state.update(supportsTrueRooms=bool(outlines), roomOutlineFloors=outlines)
                points = store.route(self._gallery, self._map)
                ink = store.fourth_drawing(self._gallery, self._map)
                state["hasFourthDrawing"] = bool(ink)
                segments = []
                try:
                    segments = graph.plan(points)
                    state["planError"] = getattr(graph, "plan_warning", "")
                    state["firstGap"] = getattr(graph, "first_gap", 0)
                    if ink:
                        segments = fourth.display_segments(self.library, self._map, ink) + segments
                except RouteError as error:
                    state["planError"] = str(error)
                # The existing plan is enough to distinguish an empty floor from one
                # that carries a connecting leg but no target. Never replan just to open.
                if (opening_card and not ink and not state["readonly"] and not state["source"]
                        and not self._committed.get(self._gallery, {}).get("originWorkId")):
                    self._floor = _draft_opening_floor(self._floor, floors, points, segments, graph)
                asset = self.library.floor(self._map, self._floor)
                fourth_planner = graph.fourth() if self._floor == "-4" and hasattr(graph, "fourth") else None
                state["hasMinecartTarget"] = bool(fourth_planner and fourth_planner.cart)
                inverse = asset.to_image
                def xy(point):
                    x, y, z = inverse @ [point[0], point[1], 1]
                    return dict(x=float(x / z), y=float(y / z))
                lines = []
                for segment in segments:
                    seg_end = segment.get("end", -1)
                    seg_lines = graph.floor_lines([segment], self._floor)
                    seg_widths = (graph.floor_line_width_scales([segment], self._floor)
                                  if hasattr(graph, "floor_line_width_scales") else [1.0] * len(seg_lines))
                    for i, (line, color) in enumerate(seg_lines):
                        lines.append(dict(
                            points=[xy(p) for p in line],
                            color=color,
                            widthScale=seg_widths[i] if i < len(seg_widths) else 1.0,
                            segmentEnd=seg_end,
                        ))
                raw_highlights = (graph.floor_highlights(points, self._floor)
                                  if hasattr(graph, "floor_highlights") else [])
                highlights = [dict(points=[xy(p) for p in poly], color=color)
                              for poly, color in raw_highlights if len(poly) >= 3]
                markers = [dict(**xy((x, y)), label=label) for x, y, label in marker_groups(points, self._floor, per_floor=True)]
                preview_path = self._themed_preview_path(asset, graph, self._floor, state["theme"])
                current_route_length = self._route_length_for_map(
                    self._map, points, graph=graph, segments=segments, floors=floors, plan_error=state["planError"], ink=ink
                )
                comparisons = []
                # These labels exist only in the editor. A newly downloaded
                # gallery must not plan hidden comparisons on the picker page.
                for g in galleries if self._editing else ():
                    gid = g["id"]
                    if gid == self._gallery:
                        continue
                    other_points = store.route(gid, self._map)
                    other_ink = store.fourth_drawing(gid, self._map)
                    if not other_points and not other_ink:
                        continue
                    other_len = self._route_length_for_map(self._map, other_points, graph=graph, floors=floors, ink=other_ink)
                    comparisons.append(dict(
                        galleryId=gid,
                        galleryName=g["name"],
                        totalUnits=other_len["totalUnits"],
                        totalText=other_len["totalText"],
                        compactFloorText=other_len["compactFloorText"],
                        error=other_len["error"],
                    ))
                state.update(
                    floors=[dict(id=f, name=getattr(self.library, "floor_labels", FLOOR_LABELS)[f]) for f in floors],
                    selectedFloor=self._floor,
                    imageUrl=QUrl.fromLocalFile(str(preview_path)).toString(),
                    imageWidth=int(asset.image_size[0]),
                    imageHeight=int(asset.image_size[1]),
                    points=points,
                    lines=lines,
                    sharedColors=shared_color_runs([
                        ([(p["x"], p["y"]) for p in line["points"]], line["color"], line["widthScale"])
                        for line in lines
                    ]),
                    markers=markers,
                    highlights=highlights,
                    landmarks=self._landmarks(self._map, self._floor),
                    routeLength=current_route_length,
                    mapComparisons=comparisons,
                )

        maps = []
        for row in self._map_metadata:
            mid = row["id"]
            is_drawn = mid in drawn
            if is_drawn:
                if mid == self._map and current_route_length is not None:
                    summary = current_route_length
                else:
                    summary = self._route_length_for_map(mid, store.route(self._gallery, mid),
                                                         ink=store.fourth_drawing(self._gallery, mid),
                                                         cached_only=defer_cards)
                maps.append(dict(row, drawn=True, **self._card_length(summary)))
            else:
                maps.append(dict(
                    row,
                    drawn=False,
                    routeLengthUnits=0.0,
                    routeLengthText="",
                    routeLengthError=False,
                    routeLengthFloorText="",
                    routeLengthTooltip="",
                ))
        state["maps"] = maps
        return state

    def _themed_preview_path(self, asset, graph, floor: str, theme: str) -> Path:
        src = Path(asset.image_path)
        if not theme or theme == DEFAULT_THEME or theme not in BASE_THEME_MAP or not src.is_file():
            return src
        try:
            st = src.stat()
            key_raw = f"v4|{src}|{st.st_size}|{st.st_mtime_ns}|{self._scope_id}|{self._map}|{floor}|{theme}"
            digest = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()[:16]
            cache_dir = self.paths.work_root / "editor-theme-cache"
            out_path = cache_dir / f"{digest}_{theme}.png"
            if out_path.is_file():
                return out_path
            cache_dir.mkdir(parents=True, exist_ok=True)
            import cv2
            import numpy as np
            from PIL import Image
            with Image.open(src) as opened:
                img = opened.convert("RGBA")
            rmask = None
            floor_obj = getattr(graph, "floors", {}).get(str(floor))
            if floor_obj is not None and hasattr(floor_obj, "room_mask_canvas"):
                to_img = np.asarray(getattr(asset, "to_image", np.eye(3)), dtype=np.float64)
                if np.allclose(to_img, np.eye(3), atol=1e-4):
                    rmask = floor_obj.room_mask_canvas((img.height, img.width))
                else:
                    native_size = getattr(asset, "native_size", None)
                    if native_size is not None and len(native_size) == 2:
                        nw, nh = int(native_size[0]), int(native_size[1])
                    else:
                        nw, nh = img.width, img.height
                    native_rmask = floor_obj.room_mask_canvas((nh, nw))
                    if native_rmask is not None:
                        rmask = cv2.warpPerspective(
                            native_rmask, to_img, (img.width, img.height), flags=cv2.INTER_NEAREST
                        )
            if rmask is None:
                return src
            wmask = (
                self.library.walkable_mask_canvas(self._map, floor)
                if hasattr(self.library, "walkable_mask_canvas")
                else None
            )
            doors = (
                floor_obj.door_openings((img.height, img.width))
                if floor_obj is not None and hasattr(floor_obj, "door_openings")
                else []
            )
            recolored = recolor_base_image(
                img, rmask, theme, walkable_mask=wmask, doors=doors
            )
            tmp_path = out_path.with_suffix(".tmp.png")
            recolored.save(tmp_path)
            os.replace(tmp_path, out_path)
            return out_path
        except Exception:
            return src

    def _landmarks(self, map_id, floor):
        """S1 room names/minecarts on the editor art; display only, never saved or exported."""
        binding = getattr(self.library, "landmark_binding", None)
        if not callable(binding):
            return []
        try:
            from map_landmarks import editor_items
            value = binding(map_id, floor)
            return editor_items(map_id, floor, value) if value else []
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def _run(self, function, message="", *, galleries_changed=False, on_done=None, initialize=True,
             opening_card=False):
        if self._closed or self._busy or self._pending:
            return False
        self._busy = True
        self.changed.emit()
        def work():
            self._status = ""
            self._route_reloaded = False
            error = None
            try:
                if initialize and self._store is None:
                    self._load()
                function()
            except Exception as exc:
                error = exc
            state = None
            if self._store is not None:
                try:
                    state = self._state_for_selection(opening_card=opening_card and error is None)
                except Exception as exc:
                    if error is None:
                        error = exc
            return state, error
        job = self._job = _Job(work)
        def done(state, error):
            self._job = None
            self._busy = False
            if self._closed:
                return
            if state is not None:
                self._state = state
            note = self._status
            self._status = ""
            reloaded = self._route_reloaded
            self._route_reloaded = False
            if error:
                self._message = str(error)
            elif note:
                self._message = self._data_error or note
            else:
                self._message = self._data_error or message
            self.changed.emit()
            if (galleries_changed and not error and not note) or reloaded:
                self.galleriesChanged.emit()
            if on_done is not None:
                on_done(error)
            if self._refresh_pending:
                self._refresh_pending = False
                self.refresh()
            else:
                self._drain_plaza()
            self._queue_card_lengths()
        job.signals.done.connect(done, Qt.QueuedConnection)
        self.pool.start(job)
        return True

    @Slot()
    def refresh(self):
        # Revoke prepared downloads immediately, even if a writer delays reload.
        self._resource_generation += 1
        self._resource_refreshing = True
        if self._busy or self._pending:
            self._refresh_pending = True
            self.changed.emit()
            return
        def reload():
            if not self._injected_library and self._scope_id == "legacy-nightmare":
                paths = runtime_paths(self.sandbox)
                root = next((candidate for candidate in paths.editor_base_candidates
                             if editor_library_usable(candidate)), paths.editor_base_root)
                self.library = CustomMapLibrary(root)
                self._library_root = self.library.root
                self._legacy_library_root = self.library.root
            self._load()
            self._restore_scoped_snapshots()
        def refreshed(_error):
            if _error:
                with self._committed_lock:
                    self._scope_snapshots.clear()
            self._resource_refreshing = self._refresh_pending
            self.changed.emit()

        if not self._run(reload, on_done=refreshed, initialize=False):
            refreshed(None)

    @Slot(str)
    def selectGallery(self, gid):
        def select():
            if self._store.name(gid) is None:
                raise ValueError("图集已不存在")
            self._gallery = gid
            self._editing = False
            self._past, self._future = [], []
        self._run(select)

    @Slot(str)
    def selectMap(self, mid):
        def select():
            if not self.library.has(mid):
                raise ValueError("地图资源不可用")
            # Only a map-card/choice action may switch away from a stale
            # empty floor. Explicit floor changes and refreshes stay untouched.
            available = (self.library.map_floors(mid) if hasattr(self.library, "map_floors")
                         else getattr(self.library, "floor_ids", FLOORS))
            self._floor = _shared_opening_floor(self._committed.get(self._gallery, {}), mid, self._floor, available)
            self._map = mid
            self._editing = True
            self._past, self._future = [], []
        self._run(select, opening_card=not self._editing)

    @Slot()
    def browseGalleries(self):
        if not self._busy and not self._pending:
            self._editing = False
            self.changed.emit()
            self._queue_card_lengths()

    @Slot(str)
    def selectFloor(self, floor):
        self._run(lambda: setattr(self, "_floor", str(floor)))

    @Slot(str)
    def createGallery(self, name):
        def create():
            self._gallery = self._write(lambda: self._store.create(name))
            self._past, self._future = [], []
        self._run(create,
                  "图集已创建", galleries_changed=True)

    @Slot(str)
    def copyGallery(self, name):
        def copy():
            self._gallery = self._write(lambda: self._store.create(name, self._gallery))
            self._past, self._future = [], []
        self._run(copy,
                  "副本已创建，可以编辑", galleries_changed=True)

    @Slot(str)
    def renameGallery(self, name):
        self._run(lambda: self._write(lambda: self._store.rename(self._gallery, name)),
                  "图集已重命名", galleries_changed=True)

    @Slot()
    def requestDeleteGallery(self):
        if self._busy or self._pending or not self._state.get("canDelete"):
            return
        self._pending = dict(kind="delete", gallery=self._gallery, digest=self._digest)
        self.changed.emit()
        self.confirmationRequested.emit("删除图集", "删除后，该图集的所有路线都会移除。")

    def _remember(self, points, ink):
        self._past.append(dict(gallery=self._gallery, map=self._map, points=points, ink=ink))
        del self._past[:-128]
        self._future = []

    def _edit(self, points, *, history=True, ink=None):
        if self._store.readonly(self._gallery) or not self._map:
            raise ValueError("默认图集只读，请先创建副本")
        previous = self._store.route(self._gallery, self._map)
        # Save a large immutable drawing in history only when this edit actually replaces it.
        previous_ink = self._store.fourth_drawing(self._gallery, self._map) if ink is not None else None
        self._write(lambda: self._store.set_route(self._gallery, self._map, points, ink=ink))
        if history:
            self._remember(previous, previous_ink)

    @staticmethod
    def _same_target(left, right):
        return bool(left) and bool(right) and all(
            left.get(key) == right.get(key) for key in ("floor", "kind", "room", "x", "y"))

    @staticmethod
    def _drop_leading_break(points):
        """The first target is the route start. A start flag there is ignored by
        the planner, but moves with the point and would split the route."""
        if points:
            points[0].pop("start", None)

    @Slot(str)
    def setColor(self, color):
        if not self._busy and not self._pending and color in [row[0] for row in COLORS]:
            self._color = color
            self.changed.emit()

    @Slot(str)
    def setLineWidth(self, width):
        if not self._busy and not self._pending and width in [row[0] for row in LINE_WIDTHS]:
            self._line_width = width
            self.changed.emit()

    @Slot(str)
    def setTheme(self, theme_id):
        if theme_id not in BASE_THEME_MAP:
            return
        def edit():
            if self._store.readonly(self._gallery):
                raise ValueError("默认图集只读，请先创建副本")
            self._write(lambda: self._store.set_theme(self._gallery, theme_id))
        self._run(edit, "底图风格已保存", galleries_changed=True)

    @Slot(int, str)
    def setPointHighlight(self, index, color):
        def edit():
            points = self._store.route(self._gallery, self._map)
            if not 0 <= index < len(points):
                raise ValueError("目标已不存在")
            value = str(color or "").strip().upper()
            if value:
                if points[index]["floor"] not in _outline_floors(self.library, self.library.graph(self._map)):
                    raise ValueError("这层地图缺少房间轮廓，无法高亮。")
                points[index]["highlight"] = value
            else:
                points[index].pop("highlight", None)
            self._edit(points)
        self._run(edit, "房间高亮已保存", galleries_changed=True)

    @Slot(int)
    def splitGap(self, index):
        """Only split a reported gap, preserving the authored targets on both sides."""
        state = self._state
        if (not self._editing or state["readonly"] or index < 1 or state.get("firstGap") != index
                or not state.get("planError")):
            return

        def split():
            points = self._store.route(self._gallery, self._map)
            if (self._state is not state or not self._editing or self._gallery != state["selectedGallery"]
                    or self._map != state["selectedMap"] or points != state["points"]
                    or index >= len(points) or points[index].get("start")):
                raise ValueError("路线已变化，请重新确认分段位置")
            points[index]["start"] = True
            self._edit(points)
            self._start = False

        self._run(split, f"已从第{index + 1}点另起一段", galleries_changed=True)

    @Slot()
    def toggleNewStart(self):
        if self._busy or self._pending:
            return
        self._start = not self._start
        self.changed.emit()

    @Slot(float, float)
    @Slot(float, float, float)
    def addPoint(self, image_x, image_y, pixels_per_image_unit=0):
        self._add_point(image_x, image_y, pixels_per_image_unit)

    @Slot()
    def addMinecart(self):
        if self._floor == "-4" and self._state.get("hasMinecartTarget") and self._state.get("points"):
            self._add_point(0, 0, 0, minecart=True)

    def _add_point(self, image_x, image_y, pixels_per_image_unit, *, minecart=False):
        def edit():
            points = self._store.route(self._gallery, self._map)
            if len(points) >= getattr(self.library, "max_points", MAX_POINTS):
                raise ValueError(f"一张地图最多 {getattr(self.library, 'max_points', MAX_POINTS)} 个目标")
            asset = self.library.floor(self._map, self._floor)
            graph = self.library.graph(self._map)
            android_editing = getattr(graph, "uses_android_editing", lambda floor: False)(self._floor)
            x, y = image_x, image_y
            if not minecart and self._floor == "-4" and android_editing and graph.fourth():
                # room-guide.js rounds taps to image pixels before testing the grid.
                # Fractions at a door can otherwise select the neighboring corridor.
                width, height = asset.image_size
                if not (0 <= x <= width and 0 <= y <= height):
                    raise RouteError("B4 目标超出地图")
                x = min(width - 1, math.floor(x + 0.5))
                y = min(height - 1, math.floor(y + 0.5))
            u, v, z = asset.to_native @ [x, y, 1]
            if minecart:
                planner = graph.fourth() if self._floor == "-4" else None
                if not planner or not planner.cart:
                    raise RouteError("当前楼层没有可用的矿车位置")
                target = planner.pick(*planner.cart["target"], room=planner.cart["room"])
            elif android_editing:
                scale = pixels_per_image_unit / math.sqrt(abs(float(np.linalg.det(asset.to_native)))) if pixels_per_image_unit else None
                target = graph.pick(self._floor, float(u / z), float(v / z), pixels_per_native_unit=scale)
            else:
                target = graph.pick(self._floor, float(u / z), float(v / z))
            if target is None:
                raise ValueError("请点击房间内部或可走的道路")
            target["color"] = self._color
            if self._line_width in ("thin", "thick"):
                target["width"] = self._line_width
            if self._start and points:
                target["start"] = True
            if android_editing:
                previous = points[-1] if points else None
                if previous and not self._start:
                    if not graph.can_connect_floors(previous["floor"], target["floor"]):
                        raise RouteError("这两层之间没有已确认的通路，请先分段")
                    if self._same_target(previous, target):
                        self._status = "这里已经是路线上的目标"
                        return
                # Android visits are sequential, including roads and stairs.
                # Never insert a new via point into a nearby earlier segment.
                points.append(target)
                self._edit(points)
                self._start = False
                return
            try:
                segments = graph.plan(points)
            except RouteError:
                segments = []
            index = len(points) if self._start else insertion_index(points, segments, graph, target)
            neighbors = []
            if not self._start:
                if index:
                    neighbors.append(points[index - 1])
                if index < len(points):
                    neighbors.append(points[index])
            matches = [point for point in neighbors if self._same_target(point, target)]
            if matches:
                if any(point.get("color") != target["color"] for point in matches):
                    for point in matches:
                        point["color"] = target["color"]
                    self._edit(points)
                else:
                    self._status = "这里已经是路线上的目标"
                return
            points.insert(index, target)
            self._edit(points)
            self._start = False
        self._run(edit, "路线已自动保存", galleries_changed=True)

    @Slot(int)
    def removePoint(self, index):
        def edit():
            points = self._store.route(self._gallery, self._map)
            if not 0 <= index < len(points):
                raise ValueError("目标已不存在")
            if points[index].get("start") and index + 1 < len(points):
                points[index + 1]["start"] = True
            del points[index]
            if points:
                points[0].pop("start", None)
            self._edit(points)
        self._run(edit, "目标已删除", galleries_changed=True)

    @Slot(int, int)
    def movePoint(self, index, delta):
        def edit():
            points = self._store.route(self._gallery, self._map)
            destination = index + delta
            if delta not in (-1, 1) or not 0 <= index < len(points) or not 0 <= destination < len(points):
                raise ValueError("无法移动这个目标")
            self._drop_leading_break(points)
            points[index], points[destination] = points[destination], points[index]
            self._drop_leading_break(points)
            self._edit(points)
        self._run(edit, "目标顺序已保存", galleries_changed=True)

    def _restore_history(self, stack, other, empty_message):
        if not stack:
            self._status = empty_message
            return
        entry = stack[-1]
        if entry.get("gallery") != self._gallery or entry.get("map") != self._map:
            self._past, self._future = [], []
            self._status = empty_message
            return
        current = self._store.route(self._gallery, self._map)
        ink = self._store.fourth_drawing(self._gallery, self._map) if entry.get("ink") is not None else None
        self._edit(entry["points"], history=False, ink=entry.get("ink"))
        stack.pop()
        other.append(dict(gallery=self._gallery, map=self._map, points=current, ink=ink))
        del other[:-128]

    @Slot()
    def undo(self):
        self._run(lambda: self._restore_history(self._past, self._future, "没有可撤销的修改"),
                  "已撤销", galleries_changed=True)

    @Slot()
    def redo(self):
        self._run(lambda: self._restore_history(self._future, self._past, "没有可重做的修改"),
                  "已重做", galleries_changed=True)

    @Slot()
    def requestClearRoute(self):
        if (self._busy or self._pending or self._state.get("readonly")
                or not (self._state.get("points") or self._state.get("hasFourthDrawing"))):
            return
        self._pending = dict(kind="clear", gallery=self._gallery, map=self._map, digest=self._digest)
        self.changed.emit()
        self.confirmationRequested.emit("清空路线", "清空当前地图所有楼层的路线和目标？此操作可以撤销。")

    @Slot(str)
    def importGallery(self, value):
        path = Path(QUrl(value).toLocalFile() if value.startswith("file:") else value)
        def load():
            _no_links(path)
            if not path.is_file() or path.stat().st_size > 64 * 1024 * 1024:
                raise ValueError("请选择不超过 64 MiB 的图集文件")
            if path.suffix.lower() in (".xingtu-gallery", ".zip"):
                import route_plaza
                scope = SCOPES[self._scope_id]
                manifest = route_plaza.read_local_manifest(path.read_bytes(), scope)
                maps, report = route_plaza.convert_manifest(self.library, manifest)
                if (not maps or report["droppedPoints"] or report.get("versionMismatchMaps")
                        or report["missingMaps"] != report.get("retiredMaps", 0)):
                    raise ValueError("路线包与地图资料不完整兼容，未导入")
                payload = dict(schema=GALLERY_SCHEMA, name=manifest.get("title", "导入路线"), maps=maps,
                               originWorkId=manifest.get("sourceWorkId") or manifest.get("workId"))
                if scope.id != "legacy-nightmare":
                    payload.update(routeCatalogId=scope.id, scenario=scope.scenario, mode=scope.mode)
            else:
                if path.stat().st_size > GALLERY_MAX_BYTES:
                    raise ValueError("图集 JSON 不能超过 4 MiB")
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
                fourth.check_local_gallery(self.library, payload)
            self._gallery = self._write(lambda: self._store.import_gallery(payload))
            self._past, self._future = [], []
        self._run(load, "图集已导入", galleries_changed=True)

    def _export_path(self, name):
        name = str(name).strip()
        if not re.fullmatch(r"[^\\/:*?\"<>|\x00-\x1f]{1,80}\.(?:json|xingtu-gallery)", name, re.I) or name in (".json", "..json"):
            raise ValueError("请使用有效的 .json 或 .xingtu-gallery 文件名")
        return self._validate_export_path(self.exports / name)

    def _validate_export_path(self, target):
        target = Path(target)
        _no_links(target)
        if not target.is_absolute() or target.suffix.lower() not in (".json", ".xingtu-gallery"):
            raise ValueError("请选择本地 .json 或 .xingtu-gallery 文件")
        if not self.paths.production and not target.resolve().is_relative_to(self.sandbox):
            raise ValueError("导出路径必须位于当前测试数据目录")
        if target.exists() and not target.is_file():
            raise ValueError("导出目标必须是文件")
        return target

    @Slot(str)
    def exportGallery(self, name):
        if self._closed or self._busy or self._pending:
            return
        try:
            path = self._export_path(name)
        except (OSError, ValueError) as error:
            self._message = str(error); self.changed.emit(); return
        self._request_export(path)

    @Slot(str)
    def exportGalleryTo(self, file_url):
        if self._closed or self._busy or self._pending:
            return
        try:
            url = QUrl(file_url)
            if not url.isLocalFile():
                raise ValueError("请选择本地 .json 或 .xingtu-gallery 文件")
            path = self._validate_export_path(Path(url.toLocalFile()))
        except (OSError, ValueError) as error:
            self._message = str(error); self.changed.emit(); return
        self._request_export(path)

    def _request_export(self, path):
        try:
            if path.exists():
                self._pending = dict(kind="export", path=str(path), digest=_file_digest(path), gallery=self._gallery)
                self.changed.emit()
                self.confirmationRequested.emit("覆盖导出文件", f"覆盖 {path.name}？")
            else:
                self._export(path, self._gallery)
        except (OSError, ValueError) as error:
            self._message = f"导出未开始：{error}"
            self.changed.emit()

    def _export(self, path, gid):
        self._run(lambda: self._write_export(path, gid), f"已导出到 {path}")

    def _write_export(self, path, gid, *, overwrite=False, expected=None):
        import map_package_upgrade as files
        from resource_transaction import hardlinks_unsupported
        from star_map_import import _rollback_published

        path = self._validate_export_path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        gallery = self._store.export(gid)
        if path.suffix.lower() == ".xingtu-gallery":
            import uuid
            import route_submission
            # File exchange remains available for personal use, including a
            # downloaded work. This does not authorize publishing a derivative.
            origin = gallery.get("originWorkId")
            personal = dict(gallery, id="local-export", originWorkId=None, source=None, readonly=False)
            maps = route_submission.prepare_maps(self.library, personal)
            draft = dict(id=str(uuid.uuid4()), work_id=str(uuid.uuid4()), revision=1,
                         status="draft", content_kind="nightmare-routes", packages=[],
                         scenario=SCOPES[self._scope_id].scenario)
            data = route_submission.build_package(draft, gid, maps, gallery["name"], "星辰",
                                                   scope_id=self._scope_id, source_work_id=origin).archive
        else:
            data = encode_gallery(gallery)
        row = dict(path=path.name, bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        temporary = None
        identity = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                             prefix=".gallery-export-", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                created = os.fstat(handle.fileno())
                if not created.st_ino:
                    raise ValueError("当前文件系统无法验证导出文件身份")
                identity = (created.st_dev, created.st_ino)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            self._validate_export_path(path)
            if overwrite:
                if _file_digest(path) != expected:
                    raise ValueError("导出文件已变化，请重新确认")
                os.replace(temporary, path)
            else:
                # Publish a complete file without replacing a destination that
                # appeared after the chooser/inspection. Bind the original
                # created object, never recapture a possibly replaced path.
                if not files._matches(temporary, row, list(identity)):
                    raise ValueError("导出临时文件已变化，请重试")
                try:
                    os.link(temporary, path)
                except OSError as error:
                    if not hardlinks_unsupported(error):
                        raise
                    files._move_owned(temporary, path, row, list(identity), linkless=True)
                if not files._matches(path, row, list(identity)):
                    raise ValueError("导出文件已变化，请检查目标文件后重试")
        finally:
            if temporary is not None and identity is not None:
                # A move consumes the name; another writer may already have
                # reused it, even with identical bytes. Never unlink by name.
                _rollback_published(temporary, identity, row["sha256"])

    @Slot(bool)
    def confirmOperation(self, accepted):
        pending, self._pending = self._pending, None
        if self._refresh_pending and not self._busy:
            self._refresh_pending = False
            self.refresh()
            return
        self.changed.emit()
        if not accepted or pending is None:
            return
        def confirm():
            if pending["kind"] == "export":
                path = self._validate_export_path(Path(pending["path"]))
                if _file_digest(path) != pending["digest"]:
                    raise ValueError("导出文件已变化，请重新确认")
                self._write_export(path, pending["gallery"], overwrite=True, expected=pending["digest"])
            else:
                if _file_digest(self.path) != pending["digest"] or pending["gallery"] != self._gallery:
                    raise ValueError("图集已变化，请重新确认")
                if pending["kind"] == "delete":
                    if pending["gallery"] == self._in_use:
                        raise ValueError("请先停用此图集，再删除")
                    self._write(lambda: self._store.delete(pending["gallery"]))
                    self._gallery = "default"
                    self._past, self._future = [], []
                elif pending["kind"] == "clear" and pending["map"] == self._map:
                    self._edit([], ink={})
        self._run(confirm, "操作已完成", galleries_changed=pending["kind"] != "export")

    def setUseHandler(self, callback):
        self._use_handler = callback
        self.changed.emit()

    def plazaSources(self):
        """Read only the committed snapshots; each store belongs to its worker."""
        with self._committed_lock:
            return {(scope_id, row["source"]["workId"]): dict(row["source"], galleryId=gid)
                    for scope_id, saved in self._scope_snapshots.items() if not saved["error"]
                    for gid, row in saved["galleries"].items() if row.get("source")}

    def plazaPreviewInput(self, scope_id, work_id, version_id):
        """Capture resource identity and the exact downloaded revision without changing editor selection."""
        with self._committed_lock:
            saved = self._scope_snapshots.get(scope_id, {})
            generation = self.plazaPreviewGeneration()
            exact = next((row for row in saved.get("galleries", {}).values()
                          if row.get("source", {}).get("workId") == work_id
                          and row["source"].get("versionId") == version_id), None)
            maps = deepcopy(exact["maps"]) if exact is not None and not saved.get("error") else None
        if scope_id == "legacy-nightmare":
            root = self._legacy_library_root
        else:
            root = self.paths.resource_root / "assets/android-route-editor"
            if not root.exists():
                from client_paths import RESOURCE_ROOT
                root = RESOURCE_ROOT / "assets/android-route-editor"
        return root, generation, maps

    def plazaPreviewCurrent(self, resource_generation):
        return resource_generation is not None and resource_generation == self.plazaPreviewGeneration()

    def plazaPreviewGeneration(self):
        return None if self._closed or self._resource_refreshing else (self._resource_generation, self._preview_revision)

    def submissionChoices(self):
        """UI snapshot only; never read the writer's mutable GalleryStore."""
        return [dict(id=row["id"], name=row["name"], generation=self._committed_generation,
                     sharingNote=row.get("sharingNote", ""))
                for row in self._state["galleries"]
                if row["id"] != "default" and not row.get("readonly") and not row.get("source") and not row.get("originWorkId")]

    def submissionSnapshot(self, gallery_id, generation=None):
        if self._closed or self._busy or self._pending or self._refresh_pending or self._data_error:
            raise ValueError("自定义图库正忙或资源已变化，请完成当前操作后重试")
        if not any(row["id"] == gallery_id for row in self.submissionChoices()):
            raise ValueError("请选择自己的可编辑图库")
        with self._committed_lock:
            if generation is not None and generation != self._committed_generation:
                raise ValueError("图库已变化，请重新选择后再投稿")
            gallery = deepcopy(self._committed.get(gallery_id))
            library = self._committed_library
        if gallery is None:
            raise ValueError("图库已变化，请重新选择")
        return library, self._resource_generation, gallery

    def submissionContextCurrent(self, context):
        library, generation, gallery = context
        with self._committed_lock:
            current = self._committed.get(gallery["id"])
        return (self.plazaContextCurrent((library, generation)) and current == gallery)

    def submissionDiskCurrent(self, context):
        """Worker-only external-write guard; never hash the file on the UI thread."""
        with self._committed_lock:
            digest = self._committed_digest
        return (self.submissionContextCurrent(context) and not self.path.is_symlink()
                and _file_digest(self.path) == digest)

    def plazaInstallContext(self):
        """UI-thread capture; the read-only library survives selection changes."""
        if self._closed or self._pending:
            return None
        return self.library, self._resource_generation

    def plazaContextCurrent(self, context):
        library, generation = context
        return (not self._closed and not self._resource_refreshing and not self._refresh_pending
                and generation == self._resource_generation and library is self.library)

    def installPlaza(self, prepared, context, cancelled, done):
        """Queue one prepared save; network work belongs to the plaza pool."""
        if self._closed or self._pending or self._plaza_pending is not None:
            return False
        self._plaza_pending = (prepared, context, cancelled, done)
        self.changed.emit()
        self._drain_plaza()
        return True

    def _drain_plaza(self):
        if self._closed or self._busy or self._pending or self._plaza_pending is None:
            return
        from account_service import AccountError
        prepared, context, cancelled, done = self._plaza_pending
        self._plaza_pending = None
        result = {}
        def install():
            if cancelled() or not self.plazaContextCurrent(context):
                raise AccountError("已取消下载，未导入路线")
            from route_plaza import check_update
            name, maps, source, report = prepared
            check_update(self._store, source, report)
            gid = self._write(lambda: self._store.install_plaza(name, maps, source))
            result.update(gallery=gid, report=report)
        self._run(install, "路线已下载，可在自定义图库中选用", galleries_changed=True,
                  on_done=lambda error: done(result, error))

    def setActiveGallery(self, gid):
        scope_id, local_id = self.splitGalleryId(gid)
        target = local_id if gid and scope_id == self._scope_id else ""
        if target == self._in_use:
            return
        self._in_use = target
        self.changed.emit()

    @Slot()
    def useGallery(self):
        if self._busy or self._pending or self._use_handler is None or self._data_error:
            return
        target = "" if self._in_use == self._gallery else self._gallery
        try:
            receipt = self._use_handler(self.profileGalleryId(target) if target else "")
            self._message = str(receipt.get("message", ""))
            if receipt.get("success") and receipt.get("applied") is True:
                self._in_use = target
        except Exception as error:
            self._message = f"图集未启用：{error}"
        self.changed.emit()

    def shutdown(self):
        self._closed = True
        self._card_timer.stop()
        self._plaza_pending = None
        self.pool.waitForDone()
