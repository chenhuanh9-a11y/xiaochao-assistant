"""Sweep a point through a SharedStructureReference's native structure canvas.

Both inputs already use the mask/wall coordinate system (x right, y down,
integer pixel centres). Callers with reference coordinates must apply their
reference-to-canvas bridge before invoking this module.
"""

from dataclasses import dataclass
from math import floor, inf, isfinite


@dataclass(frozen=True)
class MotionClip:
    position: tuple[float, float]
    wall_collision_unknown: bool
    collided: bool


def _cell(reference, x, y):
    clean = reference.clean_mask
    if not (0 <= y < clean.shape[0] and 0 <= x < clean.shape[1]):
        return None
    if reference.unknown_mask is not None and reference.unknown_mask[y, x]:
        return None
    return bool(clean[y, x])


def _first_contact(reference, start, delta, has_mask):
    """Return fraction, blocked normal axes and whether the boundary is unknown."""
    limit, normals = inf, set()
    for wall in getattr(reference, "native_wall_segments", None) or ():
        axis = wall["axis"]
        if delta[axis] == 0:
            continue
        t = (wall["normal"] - start[axis]) / delta[axis]
        if 0 <= t <= min(1, limit):
            along = start[1-axis] + t * delta[1-axis]
            if wall["lo"] <= along <= wall["hi"]:
                if t < limit:
                    normals.clear()
                limit = t
                normals.add(axis)

    if not has_mask:
        return limit, normals, False

    height, width = reference.clean_mask.shape
    for axis, last in enumerate((width - 1, height - 1)):
        endpoint = start[axis] + delta[axis]
        if endpoint < 0 or endpoint > last:
            boundary = 0 if endpoint < 0 else last
            t = (boundary - start[axis]) / delta[axis]
            if t <= limit:
                if t < limit:
                    normals.clear()
                limit = t
                normals.add(axis)

    # Visit every crossed cell face, including both neighbours at exact
    # corners. This prevents even a long integration step skipping a thin wall.
    cell = [floor(p + 0.5) for p in start]
    step = [1 if d > 0 else -1 for d in delta]
    at = [(cell[i] + step[i]*0.5 - start[i]) / d if d else inf
          for i, d in enumerate(delta)]
    while min(at) <= min(1, limit):
        t = min(at)
        axes = [i for i in (0, 1) if abs(at[i] - t) < 1e-12]
        blocked = set()
        for i in axes:
            adjacent = cell.copy()
            adjacent[i] += step[i]
            state = _cell(reference, *adjacent)
            if state is None:
                return t, set(), True
            if not state:
                blocked.add(i)
        if blocked:
            return t, blocked | (normals if limit == t else set()), False
        for i in axes:
            cell[i] += step[i]
            at[i] += 1 / abs(delta[i])
        if len(axes) == 2:
            state = _cell(reference, *cell)
            if not state:
                return t, set(axes), state is None
    return limit, normals, False


def clip_motion(reference, start_xy, delta_xy) -> MotionClip:
    """Clip mapped boundaries. Without coverage, return the unverified prediction."""
    start = tuple(map(float, start_xy))
    delta = tuple(map(float, delta_xy))
    if len(start) != 2 or len(delta) != 2 or not all(map(isfinite, start + delta)):
        raise ValueError("expected finite 2-D native canvas coordinates")
    has_mask = reference is not None and reference.clean_mask is not None and reference.clean_mask.ndim == 2
    incomplete = not has_mask or reference.unknown_mask is None
    if has_mask:
        h, w = reference.clean_mask.shape
        if reference.unknown_mask is not None and reference.unknown_mask.shape != (h, w):
            return MotionClip(start, True, False)
        if not (0 <= start[0] <= w-1 and 0 <= start[1] <= h-1):
            return MotionClip(start, True, False)
        initial = _cell(reference, *(floor(p + 0.5) for p in start))
        if not initial:
            return MotionClip(start, incomplete or initial is None, initial is False)
    collided = False
    for _ in range(2):  # at most two distinct normal axes in this representation
        t, normals, unknown = _first_contact(reference, start, delta, has_mask)
        if t > 1:
            return MotionClip(tuple(p+d for p, d in zip(start, delta)), incomplete, collided)
        before = max(0.0, t - 1e-7 / max(map(abs, delta)))
        start = tuple(p + before*d for p, d in zip(start, delta))
        if unknown:
            return MotionClip(start, True, collided)
        collided = True
        delta = tuple(0.0 if i in normals else (1-before)*d for i, d in enumerate(delta))
        if not any(delta):
            break
    return MotionClip(start, incomplete, collided)
