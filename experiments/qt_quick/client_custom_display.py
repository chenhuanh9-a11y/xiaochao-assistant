"""Existing custom art/routes as a display source, never identity or pose input."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import sys
import threading

import cv2
import numpy as np

from client_paths import APP_ROOT
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))
from custom_maps import (RouteError, gallery_of, profile_id as custom_profile_id,
                         mask_sha256, render_game_layer)
from shared_structure_reference import SharedStructureReference
from season_context import normalize_season, season_label
from route_scopes import SCOPES


def _route_hash(state, floor):
    points = state["points"]
    if str(floor) == "-4" and state.get("fourthDrawing"):
        points = [points, state["fourthDrawing"]]
    return hashlib.sha256(json.dumps(points, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False).encode("utf-8")).hexdigest()


class CustomGalleryDisplay:
    def __init__(self, service):
        self.service = service
        self._lock = threading.RLock()
        self._layers = {}
        self._point_numbers = False
        self._numbers_generation = 0
        self._last_error = ""
        from base_map_display import BaseMapDisplay
        self._base_display = BaseMapDisplay()

    @property
    def last_error(self):
        with self._lock:
            return self._last_error

    def eligibility(self, gallery_id, mode, season="s0"):
        """Prepare a preference request; this does not apply it or mark it active."""
        from route_scopes import sync_dynamic_scopes_from_seasons
        sync_dynamic_scopes_from_seasons()
        normalize_season(season)
        if not any((s.season, s.runtime_mode) == (season, mode) for s in SCOPES.values()):
            return dict(allowed=False, reason=f"season-resources-unavailable:{season}",
                        message=f"{season_label(season)} 自定义路线资源尚不可用")
        scope_id = str(gallery_id).partition("~")[0] if "~" in str(gallery_id) else "legacy-nightmare"
        scope = SCOPES.get(scope_id)
        if scope is None:
            return dict(allowed=False, reason="custom-gallery-scope-mismatch", message="图库不属于当前场景或难度")
        if (scope.season, scope.runtime_mode) != (season, mode):
            return dict(allowed=False, reason="custom-gallery-scope-mismatch",
                        message=f"请在主页面的“本局”选择「{scope.label}」，再回到这里点“在游戏中使用”。")
        try:
            state = self.service.display_snapshot(str(gallery_id))
            if state is None:
                return dict(allowed=False, message="图集不存在、正在准备或已被其他操作修改")
            scope = getattr(state["library"], "scope", None)
            if scope is not None:
                if (scope.season, scope.runtime_mode) != (season, mode):
                    return dict(allowed=False, message="请在主页面切换到「" + scope.label + "」后使用此图库")
            elif season != "s0" or mode != "nightmare":
                return dict(allowed=False, reason=f"season-resources-unavailable:{season}",
                            message=f"此图库用于{SCOPES['legacy-nightmare'].label}")
            if not state["library"].available:
                return dict(allowed=False, message=state["library"].error or "自定义地图资源未安装")
            return dict(allowed=True, galleryId=state["galleryId"],
                        profileId=custom_profile_id(state["galleryId"]), message="图集可用，等待应用设置")
        except (OSError, ValueError, TypeError, KeyError) as error:
            return dict(allowed=False, message=f"图集不可用：{error}")

    def use_request(self, gallery_id, mode, season="s0", *, fallback_profile=None):
        from route_scopes import sync_dynamic_scopes_from_seasons
        sync_dynamic_scopes_from_seasons()
        normalize_season(season)
        if not any((s.season, s.runtime_mode) == (season, mode) for s in SCOPES.values()):
            return dict(success=False, applied=False, reason=f"season-resources-unavailable:{season}",
                        message=f"{season_label(season)} 自定义路线资源尚不可用")
        if fallback_profile is None:
            fallback_profile = "wang-qingxin" if season == "s0" else "shared-structure"
        if not gallery_id:
            return dict(success=True, applied=False, galleryId="", profileId=fallback_profile,
                        message="正在恢复作者路线")
        result = self.eligibility(gallery_id, mode, season)
        return dict(result, success=result["allowed"], applied=False)

    def active_gallery(self, profile, mode, season="s0"):
        gallery_id = gallery_of(profile)
        return gallery_id if gallery_id and self.eligibility(gallery_id, mode, season)["allowed"] else ""

    def invalidate(self):
        with self._lock:
            self._layers.clear()
        self._base_display.clear()

    def set_point_numbers(self, enabled):
        """UI-owned saved preference; workers use a locked, versioned snapshot."""
        with self._lock:
            if self._point_numbers == enabled:
                return
            self._point_numbers = enabled
            self._numbers_generation += 1
            self._layers.clear()

    def base_layer(self, map_id, floor, reference, mode, season="s0"):
        """Original no-route base pixels; caller owns missing-author eligibility."""
        if normalize_season(season) != "s0" or mode != "nightmare":
            return None
        library = self.service.base_display_library()
        result = self._base_display.resolve(library, str(map_id), str(floor), reference)
        if result.layer is None or library is not self.service.base_display_library():
            return None
        layer = result.layer
        return dict(pixels=layer["routeSource"], matrixDisplayToReference=layer["matrixDisplayToReference"],
            resourceIdentity=layer["displayResourceKey"], displayKind=layer["displayKind"],
            displayLabel=layer["displayLabel"], routeProfileId="shared-structure", pixelFormat="BGRA")

    def layer(self, profile, map_id, floor, reference, mode, season="s0"):
        """Return BGRA for the runtime's existing single BGRA→RGBA conversion."""
        gallery_id = gallery_of(profile)
        if gallery_id is None:
            return None
        try:
            if not isinstance(reference, SharedStructureReference):
                raise ValueError("custom-gallery-typed-reference-required")
            binding = reference.metadata.get("binding")
            if (not isinstance(binding, dict) or str(binding.get("mapId")) != str(map_id)
                    or str(binding.get("floor")) != str(floor)):
                raise ValueError("custom-gallery-reference-binding-mismatch")
            state = self.service.display_snapshot(gallery_id, str(map_id))
            if state is None:
                raise ValueError("custom-gallery-unavailable-or-changed")
            library = state["library"]
            scope = getattr(library, "scope", None)
            if scope is not None:
                if (scope.season, scope.runtime_mode) != (season, mode):
                    raise ValueError("custom-gallery-scope-mismatch")
            elif season != "s0" or mode != "nightmare":
                raise ValueError("custom-gallery-nightmare-only")
            if not library.available or not library.has(map_id):
                raise ValueError(library.error or "custom-map-unavailable")
            # The production contract checks BOTH native shape and exact clean
            # mask digest before any custom image can become a display layer.
            library.validate_reference(map_id, str(floor), reference.clean_mask)
            manifest_hash = (
                library.manifest_digest()
                if hasattr(library, "manifest_digest")
                else hashlib.sha256((library.root / "manifest.json").read_bytes()).hexdigest()
            )
            route_hash = _route_hash(state, floor)
            theme = state.get("theme", "original")
            with self._lock:
                point_numbers, numbers_generation = self._point_numbers, self._numbers_generation
            reference_hash = mask_sha256(reference.clean_mask)
            identity = dict(season=season, kind="custom-gallery", galleryId=gallery_id, libraryVersion=library.version,
                libraryManifestSha256=manifest_hash, routeSha256=route_hash, theme=theme,
                pointNumbers=point_numbers, mapId=str(map_id), floor=str(floor), referencePath=str(reference.path),
                referenceBinding=deepcopy(binding), referenceMaskSha256=reference_hash,
                structureVersionKey=reference.metadata.get("structureVersionKey"))
            key = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            with self._lock:
                cached = self._layers.get(key)
            if cached is None:
                extra = {"ink": state["fourthDrawing"]} if str(floor) == "-4" and state.get("fourthDrawing") else {}
                pixels = (library.render_layer(str(map_id), str(floor), reference, state["points"],
                                               point_numbers=point_numbers, theme=theme, **extra)
                          if scope is not None else render_game_layer(library, str(map_id), str(floor), state["points"],
                                                                      point_numbers=point_numbers, theme=theme))
                if (pixels.dtype != np.uint8 or pixels.ndim != 3 or pixels.shape[2] != 4
                        or tuple(pixels.shape[:2]) != tuple(reference.shape)):
                    raise ValueError("custom-gallery-native-canvas-mismatch")
                pixels = np.ascontiguousarray(pixels)
                pixels.setflags(write=False)
                identity["displayPixelsSha256"] = hashlib.sha256(pixels.tobytes()).hexdigest()
                cached = dict(pixels=pixels, matrixDisplayToReference=np.eye(3), resourceIdentity=identity,
                    displayKind="custom-gallery", displayLabel=state["galleryName"],
                    routeProfileId=custom_profile_id(gallery_id), pixelFormat="BGRA")
            # A gallery save can finish while image rendering is in progress.
            # Such output is discarded even before the root revokes its epoch.
            current = self.service.display_snapshot(gallery_id, str(map_id))
            current_manifest_hash = (
                library.manifest_digest()
                if hasattr(library, "manifest_digest")
                else hashlib.sha256((library.root / "manifest.json").read_bytes()).hexdigest()
            )
            if (current is None or current["library"] is not library
                    or _route_hash(current, floor) != route_hash
                    or current.get("theme", "original") != theme
                    or current_manifest_hash != manifest_hash):
                raise ValueError("custom-gallery-changed-during-render")
            library.validate_reference(map_id, str(floor), reference.clean_mask)
            with self._lock:
                if numbers_generation != self._numbers_generation:
                    raise ValueError("custom-gallery-number-preference-changed")
                self._layers[key] = cached
                while len(self._layers) > 3:
                    self._layers.pop(next(iter(self._layers)))
                self._last_error = ""
            # Metadata is copied; immutable native pixels are shared with the
            # bounded display cache and never handed to a recognition kernel.
            return {name: value if name == "pixels" else deepcopy(value) for name, value in cached.items()}
        except (OSError, ValueError, TypeError, KeyError, cv2.error, RouteError) as error:
            with self._lock:
                self._last_error = str(error)
            return None  # Same explicit structural/author fallback as legacy.
