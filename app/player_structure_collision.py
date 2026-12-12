"""Sweep a point through a SharedStructureReference's native structure canvas.

Both inputs already use the mask/wall coordinate system (x right, y down,
integer pixel centres). Callers with reference coordinates must apply their
reference-to-canvas bridge before invoking this module.
"""

from dataclasses import dataclass
from math import ceil, floor, inf, isfinite


@dataclass(frozen=True)
class MotionClip:
    position: tuple[float, float]
    wall_collision_unknown: bool
    collided: bool


def _cell(reference, x, y):
    clean = reference.clean_mask
    if not (0 <= y < clean.shape[0] and 0 <= x < clean.shape[1]):
        return None
    if reference.unknown_mask[y, x]:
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


def _inside(mask, x, y):
    ix, iy = floor(x + .5), floor(y + .5)
    return 0 <= iy < mask.shape[0] and 0 <= ix < mask.shape[1] and bool(mask[iy, ix])


def _nearby_turn(mask, x, y, dx, dy, cell):
    """An early/late turn may just miss a connected side passage."""
    if abs(dy) > abs(dx):
        point = _nearby_turn(mask.T, y, x, dy, dx, cell)
        return point[::-1] if point else None
    if not dx or abs(dy) > .5 * abs(dx) or _inside(mask, x+dx, y):
        return None
    # Only follow contiguous pixels along the current edge. A nearby parallel
    # hall across a gap is never a candidate. Opposite choices are ambiguous.
    reach, depth, width = round(.8*cell), round(cell/2), max(2, round(cell/4))
    ix, iy = floor(x+.5), floor(y+.5)
    if dx < 0:
        mask, ix = mask[:, ::-1], mask.shape[1]-1-ix
    if ix+depth >= mask.shape[1]:
        return None
    result = None
    for side in (-1, 1):
        rows = mask[iy::side][:reach+width, ix:ix+depth+1]
        clear = rows.all(axis=1)
        streak = 0
        for offset, open_row in enumerate(clear):
            if not rows[offset, 0]:
                break
            streak = streak+1 if open_row else 0
            if streak == width:
                if result is not None:
                    return None
                result = (x+dx, iy + side*(offset-width//2))
                break
    return result


def _guide_footprint(mask, start, delta, cell):
    """Keep a prediction on its connected floor outline. This is no wall proof."""
    x, y = start
    if not _inside(mask, x, y):
        # Do not snap an uncertain opening fix to an arbitrary nearby room.
        return x + delta[0], y + delta[1]
    steps = max(1, ceil(max(map(abs, delta))))
    dx, dy = delta[0] / steps, delta[1] / steps
    for _ in range(steps):
        next_x, next_y = x+dx, y+dy
        along_x = _inside(mask, next_x, y)
        along_y = _inside(mask, x, next_y)
        if (along_x or along_y) and _inside(mask, next_x, next_y):
            x, y = next_x, next_y
            continue
        turn = _nearby_turn(mask, x, y, dx, dy, cell)
        if turn is not None:
            x, y = turn
        elif along_x and (not along_y or abs(dx) >= abs(dy)):
            x = next_x
        elif along_y:
            y = next_y
        else:
            break
    return x, y


def clip_motion(reference, start_xy, delta_xy) -> MotionClip:
    """Clip mapped boundaries. Without coverage, return the unverified prediction."""
    start = tuple(map(float, start_xy))
    delta = tuple(map(float, delta_xy))
    if len(start) != 2 or len(delta) != 2 or not all(map(isfinite, start + delta)):
        raise ValueError("expected finite 2-D native canvas coordinates")
    has_mask = (reference is not None and reference.clean_mask is not None and reference.unknown_mask is not None
                and reference.clean_mask.ndim == 2 and reference.clean_mask.shape == reference.unknown_mask.shape)
    if has_mask:
        initial = _cell(reference, *(floor(p + 0.5) for p in start))
        if not initial:
            return MotionClip(start, initial is None, initial is False)
    elif (reference is not None and not reference.native_wall_segments
          and reference.metadata.get("sourceKind") == "game-rendered-shared-structure"
          and (reference.metadata.get("roles") or {}).get("clean") == "shared_mask"
          and reference.clean_mask is not None and reference.clean_mask.ndim == 2):
        cell = reference.cell_pixels
        if cell and cell >= 3:
            return MotionClip(_guide_footprint(reference.clean_mask, start, delta, cell), True, False)
    collided = False
    for _ in range(2):  # at most two distinct normal axes in this representation
        t, normals, unknown = _first_contact(reference, start, delta, has_mask)
        if t > 1:
            return MotionClip(tuple(p+d for p, d in zip(start, delta)), not has_mask, collided)
        before = max(0.0, t - 1e-7 / max(map(abs, delta)))
        start = tuple(p + before*d for p, d in zip(start, delta))
        if unknown:
            return MotionClip(start, True, collided)
        collided = True
        delta = tuple(0.0 if i in normals else (1-before)*d for i, d in enumerate(delta))
        if not any(delta):
            break
    return MotionClip(start, not has_mask, collided)
