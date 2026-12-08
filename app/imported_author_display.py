"""Independent author display components bound to a selected native base.

This payload is distinct from the old V2 installation namespace. Shared V2
checks validate pixels, permissions, affines and references; no author bytes
become recognition, structure, floor or publisher authority.
"""
from dataclasses import dataclass
from pathlib import Path

from author_display_validation import (valid_display_shape, validate_display_affine,
    validate_display_authority, validate_display_image, validate_display_reference)
from generic_author_package import MAX_LAYERS, _label, is_generic_profile
from imported_native_base import NativeBaseBundle
from imported_resource_packages import FileRef, PackageView
from imported_resource_reader import ComponentResourceReader
from imported_author_dependencies import matches_display_base
import star_map_import as files


SCHEMA = 'xingtu-author-display-component-v1'
_FIELDS = {'schema', 'profileId', 'authorName', 'displayName', 'season', 'mode',
    'baseDependency', 'layers', 'identityAuthority', 'structureValidationAuthority',
    'crossFloorProjectionAllowed', 'currentFrameGeometryFitRequired'}
_LAYER_FIELDS = {'mapId', 'floor', 'displayPath', 'displayShapeHW',
    'matrixDisplayToReference', 'referenceResource', 'referenceShapeHW',
    'coordinateSpace', 'structureVersionKey', 'baseSnapshot', 'sourceVersion'}


def _reject(reason):
    message = 'imported-author-display-' + reason
    raise files.ImportRejected(message, code=message.split(':', 1)[0])


@dataclass(frozen=True)
class AuthorDisplayIdentity:
    profile_id: str
    season: str
    mode: str


@dataclass(frozen=True)
class AuthorDisplayLayer:
    map_id: str
    floor: str
    image: FileRef
    reference: FileRef
    display_shape_hw: tuple
    reference_shape_hw: tuple
    coordinate_space: str
    structure_version_key: str
    source_version: str
    base_snapshot: str
    matrix_display_to_reference: tuple
    encoding: str


@dataclass(frozen=True)
class AuthorDisplayGap:
    map_id: str
    floor: str
    reason: str


class ImportedAuthorDisplay:
    def __init__(self, view, base, reader, document, layers, gaps):
        self._view, self._root, self._ref = view, view.root, view.component_ref
        self._base, self._base_ref = base, base.component_ref
        self._reader = reader
        self._entrypoint = view.component['entrypoint']
        self._profile = document['profileId']
        self._author, self._name = document['authorName'], document['displayName']
        self._layers = {(layer.map_id, layer.floor):layer for layer in layers}
        self._gaps = tuple(gaps)

    def assert_current(self):
        self._base.assert_current()
        if (self._view.component_ref != self._ref or self._view.root != self._root
                or self._base.component_ref != self._base_ref):
            _reject('component-changed')

    def _metadata(self, value):
        self.assert_current()
        return value

    profile_id = property(lambda self:self._metadata(self._profile))
    author_name = property(lambda self:self._metadata(self._author))
    display_name = property(lambda self:self._metadata(self._name))
    component_ref = property(lambda self:self._metadata(self._ref))
    base_ref = property(lambda self:self._metadata(self._base_ref))
    layers = property(lambda self:self._metadata(tuple(self._layers.values())))
    gaps = property(lambda self:self._metadata(self._gaps))
    qualification = property(lambda self:self._metadata('user-provided-unreviewed'))

    def layer(self, map_id, floor):
        self.assert_current()
        return self._layers.get((str(map_id), str(floor)))

    def image_bytes(self, map_id, floor):
        layer = self.layer(map_id, floor)
        if layer is None:
            _reject('layer-unavailable')
        # Recheck the registration bytes as well as the selected bitmap before
        # a consumer can return even an already decoded image from its cache.
        self._reader.json(self._entrypoint)
        raw = self._reader(self._view.path(layer.image.path))
        self.assert_current()
        return raw

    def assert_layer_current(self, map_id, floor):
        layer = self.layer(map_id, floor)
        if layer is None:
            _reject('layer-unavailable')
        self._reader.json(self._entrypoint)
        self._view.path(layer.image.path)
        self.assert_current()

    def image_path(self, map_id, floor):
        layer = self.layer(map_id, floor)
        return self._view.path(layer.image.path) if layer is not None else None


def _component_context(component, expected=None):
    contexts = component.get('contexts')
    if (component.get('type') != 'display' or component.get('schemaVersion') != 1
            or not isinstance(contexts, list) or len(contexts) != 1
            or (expected is not None and contexts != [expected])):
        _reject('component-context-invalid')
    return contexts[0]


def _identity(context, document):
    if not isinstance(document, dict) or document.get('schema') != SCHEMA:
        _reject('schema-invalid')
    if (not is_generic_profile(document.get('profileId'))
            or (document.get('season'), document.get('mode')) != (context['season'], context['mode'])):
        _reject('context-invalid')
    return AuthorDisplayIdentity(document['profileId'], context['season'], context['mode'])


def read_display_identity(view):
    """Read routing identity only; this grants no display or base permission.

    A replacement may repair old pixels or a stale base dependency. Its old
    profile/context must still come from the exact registered manifest/header.
    """
    if not isinstance(view, PackageView):
        _reject('validated-components-required')
    component = view.component
    context = _component_context(component)
    reader = ComponentResourceReader(view)
    identity = _identity(context, reader.json(component['entrypoint']))
    view.root
    return identity


def _decode(view, base, reference_provider, *, validate_images=True):
    if not isinstance(view, PackageView) or not isinstance(base, NativeBaseBundle):
        _reject('validated-components-required')
    base.assert_current()
    component = view.component
    wanted_context = dict(season=base.season, mode=base.mode)
    context = _component_context(component, wanted_context)
    if not base.ready or not callable(reference_provider):
        _reject('base-reference-unavailable')
    reader = ComponentResourceReader(view)
    document = reader.json(component['entrypoint'])
    if (not isinstance(document, dict) or set(document) - (_FIELDS | {'provenance'})
            or not _FIELDS <= set(document) or document.get('schema') != SCHEMA):
        _reject('schema-invalid')
    _identity(context, document)
    if (not _label(document['authorName'])
            or not _label(document['displayName'])
            or ('provenance' in document and not isinstance(document['provenance'], dict))):
        _reject('context-invalid')
    validate_display_authority(document, reject=_reject)
    base_view = base.reader.view
    base_context = {}
    try:
        base_context = base.reader.json(base_view.component['entrypoint'])
    except (OSError, ValueError, KeyError, TypeError):
        base_context = {}
    compatible_ids = tuple(base_context.get('compatibleBasePackageIds') or ())
    allow_partial_upgrade = bool(compatible_ids)
    alias = document['baseDependency']
    if (not isinstance(alias, str) or set(view.dependencies) != {alias}
            or not matches_display_base(view, base.component_ref, compatible_package_ids=compatible_ids)):
        _reject('base-dependency-mismatch')
    rows = document['layers']
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_LAYERS:
        _reject('layers-invalid')
    inventory = view.inventory
    owned = {component['entrypoint']}
    seen, layers, gaps = set(), [], []
    base_inventory = base_view.inventory
    image_validations = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != _LAYER_FIELDS:
            _reject('layer-fields-invalid')
        key = (row['mapId'], row['floor'])
        if any(not isinstance(value, str) for value in key) or key in seen:
            _reject('duplicate-or-foreign-layer')
        image = FileRef(view.component_ref, row['displayPath'])
        if key[0] not in base.pack.by_id or key[1] not in base.pack.floors:
            if allow_partial_upgrade and image.path in inventory:
                seen.add(key)
                owned.add(image.path)
                gaps.append(AuthorDisplayGap(*key, 'map-not-in-active-base'))
                continue
            _reject('duplicate-or-foreign-layer')
        seen.add(key)
        reference_file = FileRef(base.component_ref, row['referenceResource'])
        if reference_file.path not in base_inventory:
            if allow_partial_upgrade and image.path in inventory:
                owned.add(image.path)
                gaps.append(AuthorDisplayGap(*key, 'reference-resource-changed'))
                continue
            _reject('image-declaration-invalid')
        image_path, reference_path = view.path(image.path), base_view.path(reference_file.path)
        if (image.path not in inventory
                or not valid_display_shape(row['displayShapeHW'])
                or not valid_display_shape(row['referenceShapeHW'])):
            _reject('image-declaration-invalid')
        extension = Path(image.path).suffix.casefold().lstrip('.')
        encoding = 'jpeg' if extension == 'jpg' else extension
        validate_display_affine(row['matrixDisplayToReference'], reject=_reject)
        reference = reference_provider('shared-structure', *key)
        if (reference is None or reference.path.resolve() != reference_path.resolve()
                or reference.metadata.get('binding', {}).get('mapId') != key[0]
                or reference.metadata.get('binding', {}).get('floor') != key[1]
                or reference.metadata.get('binding', {}).get('variant') != 'variant-01'
                or reference.metadata.get('binding', {}).get('profile') != base.pack.identity_profiles[key[0]]):
            _reject('reference-file-mismatch')
        metadata = reference.metadata
        expected = dict(referenceResource=reference_file.path, referenceShapeHW=list(reference.shape),
            coordinateSpace=metadata.get('canvas', {}).get('coordinateSpace'),
            **{name:metadata.get(name) for name in ('structureVersionKey', 'baseSnapshot', 'sourceVersion')})
        if allow_partial_upgrade and row.get('structureVersionKey') != expected['structureVersionKey']:
            owned.add(image.path)
            gaps.append(AuthorDisplayGap(*key, 'structure-version-changed'))
            continue
        validate_display_reference(row, expected, reject=_reject, allow_source_version_upgrade=allow_partial_upgrade)
        base.reader(reference_path)
        if validate_images:
            raw = reader(image_path)
            image_validations.append((raw, encoding, row['displayShapeHW']))
        base.assert_current()
        view.root  # Do not admit a result decoded across a component change.
        owned.add(image.path)
        if metadata.get('sourceKind') != 'game-rendered-shared-structure':
            gaps.append(AuthorDisplayGap(*key, 'reference-role-unavailable'))
            continue
        layers.append(AuthorDisplayLayer(*key, image, reference_file,
            tuple(row['displayShapeHW']), tuple(reference.shape), expected['coordinateSpace'],
            expected['structureVersionKey'], expected['sourceVersion'], expected['baseSnapshot'],
            tuple(tuple(value for value in line) for line in row['matrixDisplayToReference']), encoding))
    if owned != set(inventory):
        _reject('unlisted-display-file')
    if image_validations:
        def _validate_one(item):
            raw_bytes, enc, shape_hw = item
            validate_display_image(raw_bytes, enc, shape_hw, reject=_reject)
        if len(image_validations) >= 2:
            import os as _os
            from concurrent.futures import ThreadPoolExecutor
            workers = min(8, max(4, _os.cpu_count() or 4), len(image_validations))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for _ in pool.map(_validate_one, image_validations):
                    pass
        else:
            _validate_one(image_validations[0])
        base.assert_current()
        view.root
    if allow_partial_upgrade and not layers:
        _reject('reference-file-mismatch')
    result = ImportedAuthorDisplay(view, base, reader, document, layers, gaps)
    result.assert_current()
    return result


def _checked_decode(view, base, reference_provider, *, validate_images):
    from PIL import Image
    try:
        return _decode(view, base, reference_provider, validate_images=validate_images)
    except files.ImportRejected:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError,
            Image.DecompressionBombError) as error:
        code = 'imported-author-display-invalid'
        raise files.ImportRejected(code, code=code) from error


def decode_author_display(view, base, reference_provider):
    return _checked_decode(view, base, reference_provider, validate_images=True)


def validate_author_base_compatibility(view, base, reference_provider):
    """Planning-only reference proof; pixels are checked during activation."""
    display = _checked_decode(view, base, reference_provider, validate_images=False)
    if not display.layers:
        _reject('reference-file-mismatch')
