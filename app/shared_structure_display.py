"""Render the actual reference mask without granting identity or pose rights."""
from copy import deepcopy

import numpy as np

# A full-frame compare costs about as much as the channel-swap copy it would
# replace. Small layers are compared exactly; large layers use a stride sample.
_EXACT_SAMPLE_PIXELS = 64 * 64
_SAMPLE_STEP = 16


def structure_display_identity(reference):
    """Small source snapshot, detached from a provider's mutable metadata."""
    return dict(path=str(reference.path), binding=deepcopy(reference.metadata['binding']),
        structureVersionKey=reference.metadata.get('structureVersionKey'))


def structure_display_layer(reference):
    pixels = np.empty((*reference.shape, 4), np.uint8)
    occupied = reference.clean_mask != 0
    for channel, value in enumerate((218, 228, 238, 255)):
        np.multiply(occupied, np.uint8(value), out=pixels[..., channel])
    pixels.setflags(write=False)
    draft = reference.metadata.get('sourceClass') == 'legacy-clean-working-draft'
    return dict(pixels=pixels, matrixDisplayToReference=np.eye(3),
        resourceIdentity=structure_display_identity(reference),
        displayKind='shared-structure', displayLabel='历史结构草稿' if draft else '结构底图',
        routeProfileId='shared-structure')


def _permanently_readonly(array):
    """True only when every view is read-only and the backing store is bytes."""
    current = array
    for _ in range(8):
        if not isinstance(current, np.ndarray) or current.flags.writeable:
            return False
        base = current.base
        if isinstance(base, bytes):
            return True
        if not isinstance(base, np.ndarray):
            return False
        current = base
    return False


def _rgba_sample_matches(pixels, cached):
    height, width = cached.shape[:2]
    if height == 0 or width == 0:
        return False
    step = 1 if height * width <= _EXACT_SAMPLE_PIXELS else _SAMPLE_STEP
    if not np.array_equal(cached[::step, ::step], pixels[::step, ::step][..., [2, 1, 0, 3]]):
        return False
    return bool(np.array_equal(cached[-1, -1], pixels[-1, -1, [2, 1, 0, 3]]))


def readonly_display_rgba(layer):
    """Return non-writable RGBA pixels for a BGRA display layer.

    Native materials already store that channel swap in ``rgbaPixels``. Reuse
    the cached array when it is uint8, C-contiguous, the same shape, backed by
    immutable bytes, and a sample matches the swap. Author images, structural
    fallbacks, writable copies and mismatched samples are still copied.
    """
    pixels = np.asarray(layer["pixels"])
    cached = layer.get("rgbaPixels")
    if (isinstance(cached, np.ndarray) and cached.dtype == np.uint8 and pixels.dtype == np.uint8
            and cached.ndim == 3 and cached.shape == pixels.shape and cached.shape[2] == 4
            and cached.flags.c_contiguous and _permanently_readonly(cached)
            and _rgba_sample_matches(pixels, cached)):
        return cached
    rgba = np.ascontiguousarray(pixels[:, :, [2, 1, 0, 3]])
    rgba.setflags(write=False)
    return rgba
