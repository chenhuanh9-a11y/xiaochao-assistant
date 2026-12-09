"""Display preferences using the existing catalog and coordinate declarations."""
from functools import wraps
from pathlib import Path
from contextlib import nullcontext


COFFIN_CONTEXT = ("zhan10-coffin", "nightmare-01", "1")
COFFIN_VARIANTS = (("variant-01", "一号路线"), ("variant-02", "二号路线"))


def _display_resource_boundary(consumer):
    @wraps(consumer)
    def consume(*args, **kwargs):
        try:
            scope = getattr(args[0], 'qt_resource_read_scope', None) if args else None
            with scope() if callable(scope) else nullcontext():
                return consumer(*args, **kwargs)
        except (OSError, ValueError) as error:
            from client_providers import DisplayResourceChanged, _is_proven_display_resource_change
            if not isinstance(error, DisplayResourceChanged) and _is_proven_display_resource_change(error):
                raise DisplayResourceChanged(str(error)) from error
            raise
    return consume


def _coffin_binding(engine, map_id, floor, profile, variant_id):
    catalog = getattr(engine, "qt_catalog", None)
    author = catalog.profiles.get(profile) if catalog is not None else None
    if author is None or not author.aligned_overlay_eligible:
        return None, "当前资源未提供可显示的展十全棺路线"
    path = catalog.route_path(profile, map_id, str(floor), variant_id=variant_id, include_inactive=True)
    if path is None:
        return None, "此版本的当前楼层图片未安装"
    optional = getattr(engine, "qt_optional_displays", None)
    binding = optional.binding(profile, map_id, str(floor)) if optional is not None else None
    if binding is not None:
        # An optional binding authorizes its exact bitmap only. Never lend the
        # default bitmap's matrix to another catalog variant.
        if Path(path).resolve() != Path(binding["path"]).resolve():
            return None, "已安装显示声明对应另一版本图片"
        if not binding["usable"]:
            return None, "此版本的显示注册尚未确认"
        return dict(binding, optionalPixels=True), ""
    adapters = getattr(engine, "qt_adapters", None)
    # Original packs declare a profile/map/floor, covering catalog variants in
    # that coordinate system, without requiring the later optional sidecar.
    # Honor a narrower native variant declaration when present.
    row = (getattr(adapters, "profiles", {}).get(profile, {}).get("maps", {})
           .get(map_id, {}).get("floors", {}).get(str(floor), {}))
    declared_variant = (row.get("evidence", {}).get("binding", {}) or {}).get("variant")
    if declared_variant is not None and declared_variant != variant_id:
        return None, "原坐标声明对应另一版本"
    matrix = adapters.matrix_profile_to_canonical(profile, map_id, str(floor)) if adapters is not None else None
    source = adapters.matrix_profile_to_canonical("shared-structure", map_id, str(floor)) if adapters is not None else None
    if not row or matrix is None or source is None:
        return None, "缺少原有当前楼层坐标显示声明"
    return dict(path=path, matrix=matrix, usable=True, optionalPixels=False), ""


def coffin_variant_metadata(engine, mode, profile, map_id, floor, season="s0"):
    from season_context import normalize_season
    season = normalize_season(season)
    context = dict(season=season, mode=str(mode), profileId=str(profile), mapId=map_id,
                   floor=str(floor), resourceIdentity=str(id(engine)))
    result = dict(context=context, options=[], message="全棺版本适用于噩梦 · 展十全棺 · 一号地图一楼")
    if season != "s0" or mode != "nightmare" or (profile, map_id, str(floor)) != COFFIN_CONTEXT:
        return result
    catalog = getattr(engine, "qt_catalog", None)
    names = {row.id: row.display_name for row in catalog.variants(profile, map_id, include_inactive=True)} if catalog else {}
    for variant_id, name in COFFIN_VARIANTS:
        binding, reason = _coffin_binding(engine, map_id, floor, profile, variant_id)
        result["options"].append(dict(id=variant_id, name=names.get(variant_id, name),
                                      available=binding is not None, reason=reason))
    result["message"] = ("只影响本层路线显示；不改变识别位置或楼层" if any(row["available"] for row in result["options"])
                         else "当前全棺版本资源不可用；已保留原偏好")
    return result


def selected_coffin_binding(engine, map_id, floor, profile, variant_id):
    if (profile, map_id, str(floor)) != COFFIN_CONTEXT:
        return None
    binding, _ = _coffin_binding(engine, map_id, floor, profile, variant_id)
    return binding


class _DisplaySelection:
    """Thin owner protocol for the original shared display-only policy."""
    def __init__(self, engine, profile, reference):
        from types import SimpleNamespace
        self.engine, self.pack = engine, engine.pack
        self.preferred_route_profile_id = profile
        self.author_route_catalog = getattr(engine, "qt_catalog", None)
        optional = getattr(engine, "qt_optional_displays", None)
        self.optional_author_displays = (SimpleNamespace(profiles=getattr(optional, "profiles", set()),
            binding=optional.binding) if optional is not None else None)
        self.author_coordinate_adapters = engine.qt_adapters
        self.difficult_native_context = getattr(engine, "qt_native_context", None)
        self.game_mode = engine.pack.mode
        self.reference = reference

    def _base_author_status(self, map_id, floor):
        preferred = self.preferred_route_profile_id
        catalog = self.author_route_catalog
        variants = catalog.variants(preferred, str(map_id), include_inactive=True) if catalog else ()
        declared = any(str(floor) in row.layers for row in variants)
        optional = self.optional_author_displays
        binding = optional.binding(preferred, map_id, floor) if optional else None
        if not declared and binding is None:
            return 'missing'
        if binding is not None and not binding.get('usable'):
            return 'registration-failed'
        return 'available'

    def _shared_structure_mode_enabled(self): return True
    def _custom_route_active(self, map_id, floor): return False
    def _custom_gallery_selected(self): return None
    def _shared_structure_reference(self, profile, map_id, floor): return self.reference

    def _shared_display_profile_id(self):
        from author_display_policy import SharedAuthorDisplayPolicy
        return SharedAuthorDisplayPolicy._shared_display_profile_id(self)

    def _legacy_difficult_display_profile(self, map_id, floor):
        from author_display_policy import SharedAuthorDisplayPolicy
        return SharedAuthorDisplayPolicy._legacy_difficult_display_profile(self, map_id, floor)

    def effective(self, map_id, floor):
        from author_display_policy import SharedAuthorDisplayPolicy
        return SharedAuthorDisplayPolicy._effective_route_profile(self, map_id, floor)


def _display_reference(engine, map_id, floor):
    """Original guarded provider read, shared by preparation and publication."""
    def check_current():
        check = getattr(engine, 'qt_assert_resource_current', None)
        if callable(check):
            check()

    check_current()
    reference = engine.qt_shared_provider("shared-structure", map_id, floor)
    if reference is None:
        raise ValueError("display-reference-unavailable")
    return reference, check_current


def _consume_owned_shared_display(engine, map_id, floor, consume):
    from client_providers import SharedReferenceProvider
    provider = getattr(engine, 'qt_shared_provider', None)
    if type(provider) is not SharedReferenceProvider:
        return NotImplemented
    return SharedReferenceProvider._consume_display_reference(provider, engine, map_id, floor, consume)


def _owned_s1_display_reference(engine, map_id, floor):
    """Reuse the factory's actual admitted S1 reference, not an ordinary cache.

    The static payload records the coordinate reference source independently.
    Unknown readers and independent selection guards retain the original read.
    Original consumers receive these masks with detached JSON metadata below.
    """
    if getattr(engine, 'qt_season', None) != 's1':
        return NotImplemented
    if (getattr(engine, 'qt_s1_coordinate_recognition', None) is None
            or getattr(engine, 'qt_pose_static_payloads', None) is None):
        return NotImplemented
    from client_providers import DisplayResourceChanged, SharedReferenceProvider
    from client_s1_coordinate_recognition import PreparedS1CoordinateRecognition
    from structure_pose_inputs import (PoseInputsUnavailable, PreparedStructureStaticPayloads,
        _original_native_loaders)

    provider = getattr(engine, 'qt_shared_provider', None)
    coordinate = getattr(engine, 'qt_s1_coordinate_recognition', None)
    static = getattr(engine, 'qt_pose_static_payloads', None)
    if (type(provider) is not SharedReferenceProvider
            or type(coordinate) is not PreparedS1CoordinateRecognition
            or type(static) is not PreparedStructureStaticPayloads
            or static._coordinate is not coordinate or coordinate.engine is not engine):
        return NotImplemented
    if not provider._assert_managed_display_current(engine):
        return NotImplemented
    if not _original_native_loaders(static.common):
        return NotImplemented
    key, revision = (str(map_id), str(floor)), engine.qt_resource_revision
    reference = static.references.get(key)
    if reference is None:
        return NotImplemented

    def check_current():
        if (getattr(engine, 'qt_pose_static_payloads', None) is not static
                or getattr(engine, 'qt_s1_coordinate_recognition', None) is not coordinate
                or not _original_native_loaders(static.common)
                or coordinate.references.get(key) is not reference):
            raise DisplayResourceChanged('display-resource-owner-changed')
        try:
            static.assert_current(engine, revision, None)
        except PoseInputsUnavailable as error:
            raise DisplayResourceChanged(str(error)) from error
        provider._assert_managed_display_current(engine)

    check_current()
    # The existing material LRU accepts only its own immutable reference type.
    # Convert at most three actual source references; color buffers remain in
    # that same existing LRU, with no second color/material cache.
    from collections import OrderedDict
    from native_structure_display_material import freeze_native_reference
    with provider._lock:
        references = getattr(provider, '_s1_display_references', None)
        if references is None:
            references = provider._s1_display_references = OrderedDict()
        item = references.get(key)
        if item is None or item[0] is not reference:
            if item is not None:
                provider._display_materials.discard(item[1])
            owned = freeze_native_reference(reference, provider)
            retained = sum(array.nbytes for name in ('clean_mask', 'validation_mask', 'known_boundary', 'unknown_mask')
                if (array := getattr(owned, name)) is not None)
            item = reference, owned, retained
            references[key] = item
        references.move_to_end(key)
        while references and (len(references) > 3
                or sum(row[2] for row in references.values()) > provider._display_materials.max_bytes):
            _, removed = references.popitem(last=False)
            provider._display_materials.discard(removed[1])
        check_current()
        return item[1], check_current


def _with_landmarks(engine, map_id, floor, layer, reference):
    """S1 room names/minecarts drawn over the final display pixels.

    Display only: recognition, pose and route geometry never see these
    pixels. Bound to the reference's own canvas and clean-mask digest; any
    mismatch (or S0) returns the layer unchanged.
    """
    if getattr(engine, "qt_season", "s0") != "s1" or not isinstance(layer, dict):
        return layer
    try:
        from map_landmarks import decorate_bgra
        pixels = decorate_bgra(layer.get("pixels"), map_id, str(floor), getattr(reference, "clean_mask", None),
            layer.get("matrixDisplayToReference"),
            route=layer.get("displayKind") in ("custom-gallery", "author-route"))
    except (OSError, ValueError, TypeError, KeyError, ImportError):
        return layer
    return layer if pixels is layer.get("pixels") else dict(layer, pixels=pixels)


def _display_metadata(layer, preferred, *, author_status='none', fallback_reason=''):
    actual = 'shared-structure' if preferred.startswith('custom:') else layer['routeProfileId']
    return dict(layer, preferredProfileId=preferred, effectiveProfileId=actual,
        authorStatus=author_status, fallback=bool(preferred != actual and not preferred.startswith('custom:')),
        fallbackReason=fallback_reason)


@_display_resource_boundary
def shared_structure_display_current(engine, map_id, floor, prepared):
    """Recheck the actual source without rebuilding its already owned pixels.

    binding_metadata describes the expected versions table. The actual guarded
    provider source is required: its cached metadata can differ. A formally
    managed, prepared native source is consumed from RAM in its current context.
    """
    from shared_structure_display import structure_display_identity
    identity = _consume_owned_shared_display(engine, map_id, floor, structure_display_identity)
    if identity is not NotImplemented:
        return identity == prepared['resourceIdentity']
    reference, check_current = _display_reference(engine, map_id, floor)
    identity = structure_display_identity(reference)
    check_current()
    return identity == prepared["resourceIdentity"]


@_display_resource_boundary
def prepare_display_layer(engine, map_id, floor, preferred, *, variant_id="variant-01", include_structure=False):
    """Original author -> custom/base (missing only) -> structural display chain.

    The selected preference is input-only. Every returned transform bridges
    display pixels into the existing typed reference; none reaches recognition.
    """
    import cv2
    import numpy as np
    from author_display_policy import shared_route_validation_spec
    from nightmare_candidate import imread_unicode
    from shared_structure_display import structure_display_layer

    def decorate(layer, reference):
        layer = _with_landmarks(engine, map_id, floor, layer, reference)
        return dict(layer, playerStructure=reference) if include_structure else layer

    if preferred == 'shared-structure':
        provider = getattr(engine, 'qt_shared_provider', None)
        layer = _consume_owned_shared_display(engine, map_id, floor,
            lambda reference: decorate(
                provider.native_display_layer(reference, variant_id=variant_id), reference))
        if layer is not NotImplemented:
            return _display_metadata(layer, preferred)
    owned = _owned_s1_display_reference(engine, map_id, floor) if preferred == '' else NotImplemented
    reference, check_current = (_display_reference(engine, map_id, floor)
        if owned is NotImplemented else owned)
    if owned is not NotImplemented:
        from dataclasses import replace
        from structure_pose_inputs import _reference_decode_metadata
        # Coordinate snapshots freeze JSON arrays/dicts. Original display
        # consumers require the loader's list/dict shape and may annotate it.
        # Keep their small mutable view separate from the owned material source.
        reference = replace(reference, metadata=_reference_decode_metadata(reference.metadata),
            native_wall_segments=_reference_decode_metadata(reference.native_wall_segments))

    def metadata(layer, *, author_status="none", fallback_reason=""):
        layer = decorate(layer, reference)
        check_current()
        return _display_metadata(layer, preferred, author_status=author_status, fallback_reason=fallback_reason)

    if preferred == "shared-structure":
        return metadata(structure_display_layer(reference))

    custom = getattr(engine, "qt_custom_display", None)
    if callable(custom):
        layer = custom(preferred, map_id, str(floor), reference)
        if layer is not None:
            return metadata(layer)
    if preferred.startswith("custom:"):
        # Legacy active snapped-route failures must not become a straight base
        # route or another author's pixels while keeping the custom selection.
        raise ValueError("custom-display-unavailable")

    owner = _DisplaySelection(engine, preferred, reference)
    optional = getattr(engine, "qt_optional_displays", None)
    effective = owner.effective(map_id, floor)
    coffin = (engine.pack.mode == "nightmare" and (preferred, map_id, str(floor)) == COFFIN_CONTEXT)
    binding = selected_coffin_binding(engine, map_id, floor, preferred, variant_id) if coffin else None
    if coffin:
        effective = preferred if binding is not None else "shared-structure"
    status = owner._base_author_status(map_id, floor)
    failure = "selected-author-layer-unavailable" if effective != preferred else ""
    catalog = owner.author_route_catalog
    versions = getattr(getattr(engine, "qt_shared_provider", None), "versions", {})
    matching = [value for key, value in versions.items() if key[1] == str(map_id) and key[3] == str(floor)]
    version = matching[0] if len(matching) == 1 else {}
    if not coffin:
        binding = optional.binding(effective, map_id, floor) if optional is not None else None
    owned_optional = effective in getattr(optional, 'profiles', ())
    available = (binding.get("usable") is True if binding is not None else
                 not owned_optional and not version.get("authorError"))
    if effective != "shared-structure":
        profile = catalog.profiles.get(effective) if catalog is not None else None
        path = (catalog.route_path(effective, map_id, str(floor),
            variant_id=variant_id if coffin else None, include_inactive=True) if catalog else None)
        source = engine.qt_adapters.matrix_profile_to_canonical("shared-structure", map_id, floor)
        display = engine.qt_adapters.matrix_profile_to_canonical(effective, map_id, floor)
        if (profile is not None and profile.aligned_overlay_eligible and available
                and path is not None and source is not None and display is not None):
            try:
                # Optional registrations own their exact bitmap; catalog
                # variants cannot borrow another image's display matrix.
                if binding is not None and Path(path).resolve() != Path(binding["path"]).resolve():
                    raise ValueError("author-binding-path-mismatch")
                pixels = (optional.pixels(path, "aligned-overlay")
                    if binding is not None and binding.get("optionalPixels", True)
                    else imread_unicode(path, cv2.IMREAD_UNCHANGED))
                if (pixels is None or pixels.dtype != np.uint8 or pixels.ndim != 3 or pixels.shape[2] != 4
                        or shared_route_validation_spec(owner, effective, map_id, floor, np.eye(3), pixels) is None):
                    raise ValueError("author-display-canvas-or-image-unavailable")
                return metadata(dict(pixels=pixels, matrixDisplayToReference=np.linalg.inv(source) @ display,
                    resourceIdentity=str(path), displayKind="author-route", displayLabel=effective,
                    referencePath=str(path), routeProfileId=effective,
                    variantId=variant_id if coffin else None), fallback_reason=failure)
            except (OSError, ValueError, KeyError, TypeError, cv2.error):
                check_current()
                failure = "author-display-load-or-bridge-error"
        elif not available:
            failure = "author-registration-or-version-unavailable"
        else:
            failure = failure or "author-display-binding-unavailable"

    if status == "missing":
        base = getattr(engine, "qt_base_display", None)
        # The old native difficult path does not use the nightmare base atlas.
        if engine.pack.mode == "nightmare" and owner.difficult_native_context is None and callable(base):
            layer = base(map_id, str(floor), reference)
            if layer is not None:
                return metadata(layer, author_status=status, fallback_reason="selected-author-layer-missing")
    elif status == "available":
        status = "load-error" if available else "registration-failed"
    native = getattr(engine, "qt_native_context", None)
    rendered = getattr(native, "rendered_display_layer", None)
    if getattr(engine, "qt_season", "s0") != "s0" and callable(rendered):
        result = rendered(map_id, str(floor), reference)
        if result.layer is not None:
            return metadata(result.layer, author_status=status, fallback_reason=failure)
        failure = result.reason or "s1-native-display-unavailable"
    if owned is NotImplemented:
        layer = structure_display_layer(reference)
    else:
        check_current()
        provider = engine.qt_shared_provider
        with provider._lock:
            check_current()
            layer = provider.native_display_layer(owned[0], variant_id=variant_id)
            check_current()
        layer['resourceIdentity'] = _reference_decode_metadata(layer['resourceIdentity'])
    layer['displayLabel'] += ("（作者路线版本不匹配）"
            if version.get("authorError") == "author-structure-version-or-base-snapshot-mismatch"
            else "（作者路线不可用）")
    return metadata(layer, author_status=status, fallback_reason=failure or "selected-author-layer-missing")
