"""Structure-package-backed route library for the Qt custom route editor & Route Plaza.

When a user installs a program-only build and imports a structure package for
any season/mode (S0, S1, or future S2/S3+), this library exposes that package's
maps and floors directly to CustomGalleryService, CustomGalleryDisplay, and
RoutePlazaService so users can draw walkable, wall-avoiding custom routes,
display them in live gameplay, and upload/download them via Route Plaza.
"""
from __future__ import annotations

import hashlib
import heapq
import io
import math
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from PIL import Image, ImageDraw

from custom_maps import DEFAULT_COLOR, RouteError, draw_route, marker_groups
import fourth_floor_routes as fourth
from map_display_names import format_map_display_name
from route_plaza_registration import (
    CLASSIC_S0, LEGACY_S0, S1_DISPLAY_REGISTRATION, S1_ROUTE_SIGNATURES,
    grid_artwork_point, normalized_artwork_point,
)
from route_scopes import RouteScope, package_map_entry_id, retired_route, structure_package_import_hint


_GRID_STEP = 4
_SNAP_RADIUS_PX = 28.0
_NEIGHBORS_8 = (
    (-1, 0, 1.0), (1, 0, 1.0), (0, -1, 1.0), (0, 1, 1.0),
    (-1, -1, 1.41421356), (1, -1, 1.41421356), (-1, 1, 1.41421356), (1, 1, 1.41421356),
)


def _read_cached_mask(path):
    try:
        pixels = np.frombuffer(path.read_bytes(), np.uint8)
        return cv2.imdecode(pixels, cv2.IMREAD_GRAYSCALE) if pixels.size else None
    except OSError:
        return None


def _write_cached_png(path, image, *, png_bytes=None):
    temporary = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
    tmp_path = Path(temporary.name)
    try:
        with temporary:
            if png_bytes is None:
                image.save(temporary, format="PNG", compress_level=1)
            else:
                temporary.write(png_bytes)
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _floor_label(floor_id: str) -> str:
    fid = str(floor_id)
    if fid == "B1":
        return "负一楼"
    if fid.startswith("-") and fid[1:].isdigit():
        return f"B{fid[1:]}"
    if fid.isdigit():
        return {"1": "一楼", "2": "二楼", "3": "三楼"}.get(fid, f"{fid}楼")
    return fid


def _simplify_polyline(points: list[tuple[float, float]], eps: float = 1.5) -> list[tuple[float, float]]:
    """Ramer-Douglas-Peucker simplification to keep corridor paths crisp."""
    if len(points) <= 2:
        return points
    x1, y1 = points[0]
    x2, y2 = points[-1]
    dx, dy = x2 - x1, y2 - y1
    denom = math.hypot(dx, dy)
    max_dist = -1.0
    split = 0
    for idx in range(1, len(points) - 1):
        px, py = points[idx]
        if denom < 1e-6:
            dist = math.hypot(px - x1, py - y1)
        else:
            dist = abs(dy * px - dx * py + x2 * y1 - y2 * x1) / denom
        if dist > max_dist:
            max_dist = dist
            split = idx
    if max_dist > eps:
        left = _simplify_polyline(points[: split + 1], eps)
        right = _simplify_polyline(points[split:], eps)
        return left[:-1] + right
    return [points[0], points[-1]]


class _WalkableFloor:
    """Lazy 8-connected walkable grid built from a floor's binary clean_mask,
    optionally enriched with true game room polygons."""

    def __init__(
        self,
        image_size: tuple[int, int],
        mask_path: Path | None,
        *,
        true_rooms: dict | None = None,
        nav_barriers: list | None = None,
    ):
        self.image_size = image_size
        self._mask_path = mask_path
        self._grid: np.ndarray | None = None
        self._penalty: np.ndarray | None = None
        self._step = _GRID_STEP
        self._true_rooms_raw = true_rooms if isinstance(true_rooms, dict) and true_rooms.get("rooms") else None
        self._nav_barriers = list(nav_barriers) if nav_barriers else []
        self._rooms: dict[str, dict] = {}
        self._room_polygons_np: list[tuple[str, np.ndarray]] = []
        self._rooms_ready = False

    @property
    def has_true_rooms(self) -> bool:
        return self._true_rooms_raw is not None

    def _ensure_grid(self):
        if self._grid is not None:
            return
        w, h = self.image_size
        gw = max(1, (w + self._step - 1) // self._step)
        gh = max(1, (h + self._step - 1) // self._step)
        mask = None
        if self._mask_path is not None and self._mask_path.is_file():
            raw = _read_cached_mask(self._mask_path)
            if raw is not None:
                mask = (raw > 16).astype(np.uint8)
        if mask is None:
            self._grid = np.ones((gh, gw), dtype=np.uint8)
            self._penalty = np.zeros((gh, gw), dtype=np.float32)
            return
        small = cv2.resize(mask, (gw, gh), interpolation=cv2.INTER_AREA)
        walkable = (small > 0).astype(np.uint8)
        if self._nav_barriers:
            # Carve non-door shared walls between adjacent rooms so A* never shortcuts through solid partitions.
            s = float(self._step)
            for seg in self._nav_barriers:
                if not isinstance(seg, (list, tuple)) or len(seg) != 4:
                    continue
                x1, y1, x2, y2 = (float(seg[0]), float(seg[1]), float(seg[2]), float(seg[3]))
                gx1 = max(0, min(gw - 1, int(round(x1 / s))))
                gy1 = max(0, min(gh - 1, int(round(y1 / s))))
                gx2 = max(0, min(gw - 1, int(round(x2 / s))))
                gy2 = max(0, min(gh - 1, int(round(y2 / s))))
                cv2.line(walkable, (gx1, gy1), (gx2, gy2), 0, thickness=2)
        dist = cv2.distanceTransform(walkable, cv2.DIST_L2, 3)
        # Prefer corridor centers: cells right against walls incur a soft penalty.
        penalty = np.where(walkable > 0, 2.2 / (dist + 0.6), 0.0).astype(np.float32)
        self._grid = walkable
        self._penalty = penalty

    def _clamp(self, x: float, y: float) -> tuple[float, float]:
        w, h = self.image_size
        return (min(max(float(x), 0.0), max(0.0, float(w - 1))),
                min(max(float(y), 0.0), max(0.0, float(h - 1))))

    def _cell(self, x: float, y: float) -> tuple[int, int]:
        """Map a pixel to the mask cell that contains it.

        ``round(n + 0.5)`` is not a stable inverse of a cell centre, so an odd
        cell's centre was planned from the next cell and could cross a wall.
        """
        self._ensure_grid()
        gh, gw = self._grid.shape
        cx, cy = self._clamp(x, y)
        return (min(gw - 1, int(math.floor(cx / self._step))),
                min(gh - 1, int(math.floor(cy / self._step))))

    def _center(self, gx: int, gy: int) -> tuple[float, float]:
        w, h = self.image_size
        step = self._step
        return (min(float(max(w - 1, 0)), gx * step + step * 0.5),
                min(float(max(h - 1, 0)), gy * step + step * 0.5))

    def snap(self, x: float, y: float) -> tuple[float, float] | None:
        self._ensure_grid()
        cx, cy = self._clamp(x, y)
        grid = self._grid
        gh, gw = grid.shape
        gx, gy = self._cell(cx, cy)
        if grid[gy, gx]:
            return cx, cy
        r = max(1, int(math.ceil(_SNAP_RADIUS_PX / self._step)))
        y0, y1 = max(0, gy - r), min(gh, gy + r + 1)
        x0, x1 = max(0, gx - r), min(gw, gx + r + 1)
        sub = grid[y0:y1, x0:x1]
        ys, xs = np.nonzero(sub)
        if len(ys) == 0:
            return None
        dy = (ys + y0) - gy
        dx = (xs + x0) - gx
        best = int(np.argmin(dx * dx + dy * dy))
        ny, nx = int(ys[best] + y0), int(xs[best] + x0)
        return self._center(nx, ny)

    def _anchor(self, point: tuple[float, float]):
        x, y = self._clamp(*point)
        gx, gy = self._cell(x, y)
        if self._grid[gy, gx]:
            return gx, gy, (x, y)
        snapped = self.snap(x, y)
        if snapped is None:
            return None
        gx, gy = self._cell(*snapped)
        if not self._grid[gy, gx]:
            return None
        return gx, gy, snapped

    def shortest_path(self, start: tuple[float, float], goal: tuple[float, float]) -> list[tuple[float, float]]:
        self._ensure_grid()
        grid = self._grid
        penalty = self._penalty
        gh, gw = grid.shape
        located_start, located_goal = self._anchor(start), self._anchor(goal)
        if located_start is None or located_goal is None:
            raise RouteError("这两个位置之间没有已确认的通路，请调整目标")
        sx, sy, start_xy = located_start
        tx, ty, goal_xy = located_goal
        if (sx, sy) == (tx, ty):
            return [start_xy, goal_xy]

        start_node = (sx, sy)
        goal_node = (tx, ty)
        open_heap: list[tuple[float, float, int, int]] = [(math.hypot(tx - sx, ty - sy), 0.0, sx, sy)]
        g_score: dict[tuple[int, int], float] = {start_node: 0.0}
        came_from: dict[tuple[int, int], tuple[int, int]] = {}
        closed: set[tuple[int, int]] = set()
        max_expansions = min(60000, gw * gh)
        expansions = 0

        while open_heap and expansions < max_expansions:
            _f, g, cx, cy = heapq.heappop(open_heap)
            node = (cx, cy)
            if node in closed:
                continue
            if node == goal_node:
                raw_pts = [goal_xy]
                cur = node
                while cur in came_from:
                    cur = came_from[cur]
                    if cur != start_node:
                        raw_pts.append(self._center(*cur))
                raw_pts.append(start_xy)
                raw_pts.reverse()
                eps = min(8.0, max(1.8, min(self.image_size) * 0.008))
                return _simplify_polyline(raw_pts, eps=eps)
            closed.add(node)
            expansions += 1
            for dx, dy, step_cost in _NEIGHBORS_8:
                nx, ny = cx + dx, cy + dy
                if nx < 0 or ny < 0 or nx >= gw or ny >= gh:
                    continue
                if not grid[ny, nx]:
                    continue
                # Prevent diagonal corner-cutting through walls.
                if dx != 0 and dy != 0 and (not grid[cy, nx] or not grid[ny, cx]):
                    continue
                nxt = (nx, ny)
                if nxt in closed:
                    continue
                # Slight preference for orthogonal travel keeps corridor lines straight.
                diag_bias = 0.08 if (dx != 0 and dy != 0) else 0.0
                ng = g + step_cost + diag_bias + float(penalty[ny, nx])
                if ng < g_score.get(nxt, math.inf):
                    g_score[nxt] = ng
                    came_from[nxt] = node
                    h = math.hypot(tx - nx, ty - ny)
                    heapq.heappush(open_heap, (ng + h, ng, nx, ny))
        if open_heap and expansions >= max_expansions:
            raise RouteError("这段路线过长，请增加中间目标后再试")
        raise RouteError("这两个位置之间没有已确认的通路，请调整目标")

    def _ensure_rooms(self):
        """Parse true game room polygons scaled to ``self.image_size``.

        When no true room data is available, rooms remain empty instead of
        guessing via morphological heuristics.
        """
        if self._rooms_ready:
            return
        self._rooms_ready = True
        self._rooms = {}
        self._room_polygons_np = []
        raw = self._true_rooms_raw
        if not raw:
            return
        src_w = float(raw.get("width") or self.image_size[0] or 1.0)
        src_h = float(raw.get("height") or self.image_size[1] or 1.0)
        sx = float(self.image_size[0]) / max(1.0, src_w)
        sy = float(self.image_size[1]) / max(1.0, src_h)
        w_lim = float(max(1, self.image_size[0] - 1))
        h_lim = float(max(1, self.image_size[1] - 1))
        for idx, item in enumerate(raw.get("rooms") or ()):
            if not isinstance(item, dict):
                continue
            pts = item.get("polygon")
            if not isinstance(pts, (list, tuple)) or len(pts) < 3:
                continue
            rid = str(item.get("id") or f"r-{idx}")
            poly = [
                (
                    max(0.0, min(w_lim, float(p[0]) * sx)),
                    max(0.0, min(h_lim, float(p[1]) * sy)),
                )
                for p in pts
                if isinstance(p, (list, tuple)) and len(p) >= 2
            ]
            if len(poly) < 3:
                continue
            center_raw = item.get("center")
            if isinstance(center_raw, (list, tuple)) and len(center_raw) >= 2:
                cx = max(0.0, min(w_lim, float(center_raw[0]) * sx))
                cy = max(0.0, min(h_lim, float(center_raw[1]) * sy))
            else:
                cx = sum(p[0] for p in poly) / len(poly)
                cy = sum(p[1] for p in poly) / len(poly)
            snapped = self.snap(cx, cy) or (cx, cy)
            self._rooms[rid] = dict(
                center=snapped,
                contour=poly,
                name=str(item.get("name") or ""),
                roomType=item.get("roomType"),
            )
            arr = np.asarray(poly, dtype=np.float32).reshape((-1, 1, 2))
            self._room_polygons_np.append((rid, arr))

    def _room_at(self, x: float, y: float) -> str | None:
        self._ensure_rooms()
        pt = (float(x), float(y))
        for rid, arr in self._room_polygons_np:
            if cv2.pointPolygonTest(arr, pt, False) >= 0:
                return rid
        return None

    def door_openings(self, shape_hw: tuple[int, int]) -> list[tuple[float, float, float]]:
        """Return real doorway openings [(x, y, radius), ...] scaled to ``shape_hw``."""
        raw = self._true_rooms_raw
        if not raw or not raw.get("doors"):
            return []
        src_w = float(raw.get("width") or self.image_size[0] or 1.0)
        src_h = float(raw.get("height") or self.image_size[1] or 1.0)
        h, w = int(shape_hw[0]), int(shape_hw[1])
        sx = float(w) / max(1.0, src_w)
        sy = float(h) / max(1.0, src_h)
        sr = 0.5 * (sx + sy)
        out = []
        for item in raw.get("doors") or ():
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                r = float(item[2]) if len(item) >= 3 else 22.0
                out.append((float(item[0]) * sx, float(item[1]) * sy, max(4.0, r * sr)))
        return out

    def room_mask_canvas(self, shape_hw: tuple[int, int]) -> np.ndarray | None:
        self._ensure_rooms()
        if not self._room_polygons_np:
            return None
        h, w = int(shape_hw[0]), int(shape_hw[1])
        sx = float(w) / max(1.0, float(self.image_size[0]))
        sy = float(h) / max(1.0, float(self.image_size[1]))
        mask = np.zeros((h, w), dtype=np.uint8)
        for _rid, arr in self._room_polygons_np:
            if abs(sx - 1.0) > 1e-4 or abs(sy - 1.0) > 1e-4:
                scaled = arr.copy()
                scaled[:, 0, 0] *= sx
                scaled[:, 0, 1] *= sy
                pts = np.round(scaled).astype(np.int32)
            else:
                pts = np.round(arr).astype(np.int32)
            cv2.fillPoly(mask, [pts], 255)
        return mask

    def pick_target(self, x: float, y: float) -> tuple[str, str | None, tuple[float, float]] | None:
        snapped = self.snap(x, y)
        if snapped is None:
            return None
        rid = self._room_at(snapped[0], snapped[1])
        if rid is not None:
            return ("room", rid, self._rooms[rid]["center"])
        return ("via", None, snapped)

    def room_contour_at(self, x: float, y: float, room: str | None = None) -> list[tuple[float, float]]:
        """Return the true game room contour polygon for ``room`` or containing ``(x, y)``."""
        self._ensure_rooms()
        if room and room in self._rooms and len(self._rooms[room]["contour"]) >= 3:
            return list(self._rooms[room]["contour"])
        rid = self._room_at(x, y)
        if rid and len(self._rooms[rid]["contour"]) >= 3:
            return list(self._rooms[rid]["contour"])
        return []


class _ImportedStructureGraph:
    """Walkable-mask A* route planner on a structure package's native canvas."""

    def __init__(self, library: ImportedStructureRouteLibrary, map_id: str):
        self.library = library
        self.map_id = map_id
        self.floor_order = library.map_floors(map_id)
        self.floors: dict[str, _WalkableFloor] = {}
        for fid in self.floor_order:
            row = library._maps[map_id]["floors"][fid]
            self.floors[fid] = _WalkableFloor(
                row["size"],
                row.get("mask_cache"),
                true_rooms=row.get("true_rooms"),
                nav_barriers=row.get("nav_barriers"),
            )
        # Optional cross-floor stair transitions declared by the structure package.
        self.stairs: list[dict] = list(library._maps[map_id].get("stairs") or ())
        self.template_id = map_id
        self.android_planner = None
        self._fourth_checked = False
        self._fourth = None
        self._android_planner_checked = False
        self._android_planner_lock = threading.RLock()
        self.navigation_digest = hashlib.sha256(
            f"imported-structure:{library.version}:{map_id}:{','.join(self.floor_order)}".encode("utf-8")
        ).hexdigest()

    def _verified_android_planner(self):
        with self._android_planner_lock:
            if not self._android_planner_checked:
                from android_native_route_planner import AndroidNativePlanner, resource_root
                try:
                    self.android_planner = AndroidNativePlanner(self, self.library.planner_resource_root or resource_root())
                except (OSError, RouteError, KeyError, ValueError):
                    # Existing packages and future maps without a binding retain
                    # their native graph. No source is inferred from appearance.
                    pass
                self._android_planner_checked = True
            return self.android_planner

    def fourth(self):
        with self._android_planner_lock:
            if not self._fourth_checked:
                from fourth_floor_planner import FourthPlanner
                self._fourth = FourthPlanner.open(self.library, self.map_id)
                self._fourth_checked = True
            return self._fourth

    def uses_android_editing(self, floor):
        if floor == "-4" and self.fourth():
            return True
        planner = self._verified_android_planner()
        return bool(planner and floor in planner.matrix)

    def can_connect_floors(self, previous, target):
        planner = self._verified_android_planner()
        if previous != target and "-4" in (previous, target) and self.fourth():
            leaving = previous == "-4"
            upper = target if leaving else previous
            return bool(planner and upper in planner.matrix and "-3" in planner.matrix
                        and next(self.fourth().ports(planner, leaving), None)
                        and planner.android.can_change_floor(*(("-3", upper) if leaving else (upper, "-3"))))
        if (planner and self.library.scope.id != "legacy-nightmare"
                and previous in planner.matrix and target in planner.matrix):
            return planner.android.can_change_floor(previous, target)
        return True

    def pick(self, floor: str, x: float, y: float, *, pixels_per_native_unit=None) -> dict:
        fid = str(floor)
        planner = self._verified_android_planner()
        if fid == "-4" and self.fourth():
            return self.fourth().pick(x, y)
        if planner and fid in planner.matrix:
            return planner.pick(fid, x, y, pixels_per_native_unit=pixels_per_native_unit)
        wf = self.floors.get(fid)
        if wf is None:
            raise RouteError("地图楼层不属于当前结构包")
        picked = wf.pick_target(x, y)
        if picked is None:
            raise RouteError("请点击地图内可通行区域")
        kind, room, (cx, cy) = picked
        return dict(floor=fid, x=round(cx, 2), y=round(cy, 2), kind=kind, room=room)

    def _cross_floor_segments(self, src_floor, src_pos, dst_floor, dst_pos, color, width, end_idx):
        """Route across floors via shortest stair sequence (supports 1-hop and multi-hop)."""
        if not self.stairs or src_floor not in self.floors or dst_floor not in self.floors:
            return []
        edges: dict[str, list[tuple[tuple[float, float], str, tuple[float, float]]]] = {}
        for st in self.stairs:
            a, b = st.get("from"), st.get("to")
            if not isinstance(a, dict) or not isinstance(b, dict):
                continue
            af, bf = str(a.get("floor", "")), str(b.get("floor", ""))
            if af not in self.floors or bf not in self.floors:
                continue
            ap = self.floors[af].snap(float(a["x"]), float(a["y"])) or (float(a["x"]), float(a["y"]))
            bp = self.floors[bf].snap(float(b["x"]), float(b["y"])) or (float(b["x"]), float(b["y"]))
            edges.setdefault(af, []).append((ap, bf, bp))
            if st.get("bidirectional", True):
                edges.setdefault(bf, []).append((bp, af, ap))

        pq: list[tuple[float, int, str, tuple[float, float], list]] = [(0.0, 0, src_floor, src_pos, [])]
        best_cost: dict[tuple[str, int, int], float] = {}
        counter = 0
        best_plan = None
        while pq:
            cost, _c, cur_fl, cur_pos, steps = heapq.heappop(pq)
            if best_plan is not None and cost >= best_plan[0]:
                break
            if cur_fl == dst_floor:
                total = cost + math.hypot(cur_pos[0] - dst_pos[0], cur_pos[1] - dst_pos[1])
                if best_plan is None or total < best_plan[0]:
                    best_plan = (total, steps + [(cur_fl, cur_pos, dst_pos)])
                continue
            if len(steps) >= 3:
                continue
            state_key = (cur_fl, int(round(cur_pos[0] / 10)), int(round(cur_pos[1] / 10)))
            if best_cost.get(state_key, float("inf")) <= cost:
                continue
            best_cost[state_key] = cost
            for sp, nxt_fl, dp in edges.get(cur_fl, ()):
                if any(s[0] == nxt_fl for s in steps) or nxt_fl == src_floor:
                    continue
                leg = math.hypot(cur_pos[0] - sp[0], cur_pos[1] - sp[1])
                counter += 1
                heapq.heappush(pq, (cost + leg + 120.0, counter, nxt_fl, dp, steps + [(cur_fl, cur_pos, sp)]))

        if best_plan is None:
            return []
        result = []
        for fl, p_start, p_end in best_plan[1]:
            path_pts = self.floors[fl].shortest_path(p_start, p_end)
            result.append(dict(floor=fl, color=color, width=width, points=path_pts, end=end_idx))
        return result

    def plan(self, points):
        planner = self._verified_android_planner()
        if planner:
            return planner.plan(points or [])
        return self._plan_native(points)

    @property
    def first_gap(self):
        """Destination index of the first unconnected leg in this worker's latest plan."""
        gaps = getattr(self.android_planner, "gaps", ())
        return gaps[0][0] if gaps else 0

    @property
    def plan_warning(self):
        planner = self.android_planner
        gaps = getattr(planner, "gaps", [])
        return f"第{gaps[0][0]}段：{gaps[0][1]}" if gaps else ""

    def _plan_native(self, points):
        segments = []
        prev = None
        for idx, pt in enumerate(points or ()):
            floor = str(pt.get("floor", ""))
            if floor not in self.floors:
                prev = None
                continue
            pos = (float(pt["x"]), float(pt["y"]))
            color = str(pt.get("color") or DEFAULT_COLOR)
            width = pt.get("width") or "normal"
            is_start = bool(pt.get("start", pt.get("newStart", False)))
            if prev is not None and not is_start:
                if prev[0] == floor:
                    if floor == "-4" and self.fourth():
                        path_pts = self.fourth().leg(prev[1], pos)
                    else:
                        path_pts = self.floors[floor].shortest_path(prev[1], pos)
                    segments.append(dict(floor=floor, color=color, width=width, points=path_pts, end=idx))
                elif "-4" in (prev[0], floor) and self.fourth():
                    raise RouteError("缺少对应的跨层导航，请先分段")
                else:
                    segments.extend(self._cross_floor_segments(prev[0], prev[1], floor, pos, color, width, idx))
            prev = (floor, pos)
        return segments

    @staticmethod
    def floor_lines(segments, floor):
        fid = str(floor)
        return [(list(seg.get("displayPoints", seg["points"])), seg["color"])
                for seg in segments if str(seg["floor"]) == fid]

    @staticmethod
    def floor_line_width_scales(segments, floor):
        from custom_maps import LINE_WIDTH_SCALES
        fid = str(floor)
        return [LINE_WIDTH_SCALES.get(seg.get("width"), 1.0) for seg in segments if str(seg["floor"]) == fid]

    def floor_highlights(self, points, floor):
        from custom_maps import _valid_color
        fid = str(floor)
        wf = self.floors.get(fid)
        if wf is None:
            return []
        polygons = []
        for pt in points or ():
            if str(pt.get("floor", "")) != fid:
                continue
            color = pt.get("highlight")
            if _valid_color(color):
                # Android room IDs are not native polygon IDs. Locate the
                # native contour geometrically instead of conflating namespaces.
                room = None if self.uses_android_editing(fid) else pt.get("room")
                poly = wf.room_contour_at(float(pt["x"]), float(pt["y"]), room=room)
                if len(poly) >= 3:
                    polygons.append((poly, color.upper()))
        return polygons

    def document(self, points):
        planner = self._verified_android_planner()
        if planner:
            document = planner.document(points)
            if document is not None:
                return document
        scope = self.library.scope
        cleaned = []
        for pt in points or ():
            floor = str(pt.get("floor", ""))
            if floor not in self.floors:
                continue
            cleaned.append(dict(
                floor=floor,
                x=round(float(pt["x"]), 2),
                y=round(float(pt["y"]), 2),
                color=str(pt.get("color") or DEFAULT_COLOR),
                start=bool(pt.get("start", pt.get("newStart", False))),
            ))
        if not cleaned:
            raise RouteError("当前地图还没有已保存的路线点")
        return dict(
            schemaVersion=scope.schema_version,
            templateId=self.template_id,
            scenario=scope.scenario,
            difficulty=scope.mode,
            sourceMapId=self.map_id,
            navigationSignature=self.navigation_digest,
            points=cleaned,
        )


class ImportedStructureRouteLibrary:
    """Route editor & display library backed by an active imported structure package."""

    def __init__(self, resolver, scope: RouteScope, cache_root: Path, *, planner_resource_root=None):
        self.resolver = resolver
        self.planner_resource_root = planner_resource_root
        self.scope = scope
        self.cache_root = Path(cache_root)
        self.root = self.cache_root
        self.floor_ids = tuple(scope.floors)
        self.floor_labels = dict(zip(scope.floors, scope.floor_labels))
        self.max_points = 512 if scope.id == "classic-hard" else 128
        self.version = ""
        self.error = ""
        self._maps = {}
        self._graphs = {}
        self._graph_lock = threading.RLock()
        self._has_true_rooms = False
        self._load_from_resolver()

    def manifest_digest(self) -> str:
        return hashlib.sha256(f"imported-structure:{self.version}".encode("utf-8")).hexdigest()

    def _load_from_resolver(self):
        if self.resolver is None:
            self.error = structure_package_import_hint(self.scope.label)
            return
        try:
            snapshot = self.resolver.snapshot()
            resources = snapshot.resolve_context(self.scope.season, self.scope.runtime_mode)
        except Exception as error:
            self.error = f"结构包读取失败：{error}"
            return
        if resources.base is None:
            self.error = structure_package_import_hint(self.scope.label)
            return
        try:
            from imported_original_base import require_original_base
            from imported_resource_packages import PackageView
            from shared_structure_reference import load_shared_structure

            comp_ref = resources.base.component_ref
            base_view = PackageView(self.resolver.root, comp_ref, assert_current=resources.assert_current)
            with base_view.read_scope():
                reader, context = require_original_base(
                    base_view, season=self.scope.season, mode=self.scope.runtime_mode
                )
                interfaces = context["runtimeInterfaces"]
                pack_doc = reader.json(interfaces["identityPack"])
                self.version = f"{comp_ref.package_id}:{comp_ref.resource_version}:{comp_ref.manifest_sha256[:12]}"

                neutral_layers = {}
                neutral_rel = interfaces.get("neutralDisplay")
                if neutral_rel:
                    try:
                        ndoc = reader.json(neutral_rel)
                        for row in ndoc.get("layers", ()):
                            key = (str(row.get("mapId", "")), str(row.get("floor", "")))
                            rel = row.get("resourcePath") or row.get("displayPath") or row.get("path")
                            if key[0] and key[1] and rel:
                                neutral_layers[key] = rel
                    except (OSError, ValueError, KeyError):
                        neutral_layers = {}

                typed_entries = {}
                typed_rel = interfaces.get("typedIndex")
                if typed_rel:
                    try:
                        tdoc = reader.json(typed_rel)
                        for row in tdoc.get("entries", ()):
                            key = (str(row.get("mapId", "")), str(row.get("floor", "")))
                            if key[0] and key[1] and row.get("resourcePath"):
                                typed_entries[key] = row
                    except (OSError, ValueError, KeyError):
                        typed_entries = {}

                raw_floors = tuple(map(str, pack_doc.get("floors", ()))) or self.floor_ids
                self.floor_ids = raw_floors
                self.floor_labels = {fl: self.floor_labels.get(fl, _floor_label(fl)) for fl in raw_floors}
                stairs_by_map: dict[str, list[dict]] = {}
                stairs_rel = interfaces.get("stairs")
                if stairs_rel:
                    try:
                        stairs_by_map = self._parse_stairs_doc(reader.json(stairs_rel))
                    except (OSError, ValueError, KeyError, TypeError):
                        stairs_by_map = {}
                if not stairs_by_map:
                    try:
                        import json as _json, sys as _sys
                        bundled_stairs = Path(getattr(_sys, "_MEIPASS", Path(__file__).resolve().parent)) / "s1_cross_floor_stairs.json"
                        if bundled_stairs.is_file():
                            sdoc = _json.loads(bundled_stairs.read_text(encoding="utf-8"))
                            season_stairs = (sdoc.get("seasons") or {}).get(self.scope.season, {}).get(self.scope.runtime_mode, {})
                            if isinstance(season_stairs, dict):
                                for k, v in season_stairs.items():
                                    if isinstance(v, list):
                                        stairs_by_map[str(k)] = v
                    except (OSError, ValueError, KeyError, TypeError):
                        stairs_by_map = {}

                rooms_by_map_floor: dict[tuple[str, str], dict] = {}
                rooms_rel = interfaces.get("roomPolygons")
                for candidate_rel in ([rooms_rel] if rooms_rel else []) + ["references/room-polygons.json"]:
                    if rooms_by_map_floor or not candidate_rel:
                        break
                    try:
                        rooms_by_map_floor = self._parse_room_polygons_doc(
                            reader.json(candidate_rel),
                            season=self.scope.season,
                            mode=self.scope.runtime_mode,
                        )
                    except (OSError, ValueError, KeyError, TypeError):
                        rooms_by_map_floor = {}
                if not rooms_by_map_floor:
                    try:
                        import gzip as _gzip, json as _json, sys as _sys
                        bundled_rooms = Path(getattr(_sys, "_MEIPASS", Path(__file__).resolve().parent)) / "s1_room_polygons.json.gz"
                        if bundled_rooms.is_file():
                            with _gzip.open(bundled_rooms, "rt", encoding="utf-8") as fh:
                                rdoc = _json.load(fh)
                            rooms_by_map_floor = self._parse_room_polygons_doc(
                                rdoc,
                                season=self.scope.season,
                                mode=self.scope.runtime_mode,
                            )
                    except (OSError, ValueError, KeyError, TypeError):
                        rooms_by_map_floor = {}
                self._has_true_rooms = bool(rooms_by_map_floor)

                barriers_by_map_floor: dict[tuple[str, str], list] = {}
                barriers_rel = interfaces.get("navBarriers")
                for candidate_rel in ([barriers_rel] if barriers_rel else []) + ["references/nav-barriers.json"]:
                    if barriers_by_map_floor or not candidate_rel:
                        break
                    try:
                        bdoc = reader.json(candidate_rel)
                        bmaps = bdoc.get("maps") if isinstance(bdoc, dict) else None
                        if isinstance(bmaps, dict):
                            for bmid, bfloors in bmaps.items():
                                if isinstance(bfloors, dict):
                                    for bfid, segs in bfloors.items():
                                        if isinstance(segs, list) and segs:
                                            barriers_by_map_floor[(str(bmid), str(bfid))] = segs
                    except (OSError, ValueError, KeyError, TypeError):
                        barriers_by_map_floor = {}

                version_dir = self.cache_root / f"{self.scope.season}_{self.scope.runtime_mode}_{comp_ref.manifest_sha256[:12]}"
                version_dir.mkdir(parents=True, exist_ok=True)
                self.root = version_dir

                for entry in pack_doc.get("maps", ()):
                    mid = str(entry.get("id", ""))
                    if not mid:
                        continue
                    name = format_map_display_name(
                        mid,
                        str(entry.get("name") or mid),
                        season=self.scope.season,
                        mode=self.scope.runtime_mode,
                    )
                    layers = entry.get("layers") or {}
                    floor_candidates = list(raw_floors)
                    for fl in layers:
                        if str(fl) not in floor_candidates:
                            floor_candidates.append(str(fl))
                    floor_entries = {}
                    for fid in floor_candidates:
                        display_rel = neutral_layers.get((mid, fid))
                        typed_row = typed_entries.get((mid, fid))
                        mask_rel = layers.get(fid)
                        if not display_rel and not typed_row and not mask_rel:
                            continue
                        img_path, size, mask_cache = self._materialize_display(
                            base_view,
                            reader,
                            load_shared_structure,
                            version_dir,
                            mid,
                            fid,
                            display_rel=display_rel,
                            typed_row=typed_row,
                            mask_rel=mask_rel,
                        )
                        if img_path is not None:
                            floor_entries[fid] = dict(
                                path=img_path,
                                size=size,
                                mask_rel=mask_rel,
                                mask_cache=mask_cache,
                                display_rel=display_rel,
                                true_rooms=rooms_by_map_floor.get((mid, fid)),
                                nav_barriers=barriers_by_map_floor.get((mid, fid)),
                            )
                    if floor_entries:
                        self._maps[mid] = dict(name=name, floors=floor_entries, stairs=stairs_by_map.get(mid, []))
            if not self._maps:
                self.error = f"「{self.scope.label}」结构包中没有可绘制的地图图层"
        except Exception as error:
            self._maps = {}
            self.error = f"结构包自定义画线初始化失败：{error}"

    @classmethod
    def _parse_stairs_doc(cls, doc) -> dict[str, list[dict]]:
        """Parse season-agnostic cross-floor stairs (supports both {from,to} and crossFloorRooms schemas)."""
        result: dict[str, list[dict]] = {}
        if not isinstance(doc, dict):
            return result
        raw_maps = doc.get("maps")
        if isinstance(raw_maps, dict):
            for k, v in raw_maps.items():
                if isinstance(v, list):
                    result[str(k)] = v
        elif isinstance(raw_maps, list):
            for item in raw_maps:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("mapId") or item.get("id") or "")
                if not mid:
                    continue
                if isinstance(item.get("stairs"), list):
                    result[mid] = item["stairs"]
                elif isinstance(item.get("crossFloorRooms"), list):
                    stairs = []
                    for room in item["crossFloorRooms"]:
                        ports = {
                            p["id"]: p
                            for p in room.get("ports", ())
                            if isinstance(p, dict) and p.get("insideCanvas") and p.get("imageXY")
                        }
                        for assoc in room.get("floorAssociations", ()):
                            ff = cls._normalize_imported_floor(assoc.get("fromFloor", ""))
                            tf = cls._normalize_imported_floor(assoc.get("toFloor", ""))
                            f_pts = [ports[pid]["imageXY"] for pid in assoc.get("fromPortIds", ()) if pid in ports]
                            t_pts = [ports[pid]["imageXY"] for pid in assoc.get("toPortIds", ()) if pid in ports]
                            if not f_pts or not t_pts:
                                continue
                            stairs.append(dict(
                                **{"from": dict(floor=ff, x=round(sum(p[0] for p in f_pts) / len(f_pts), 1),
                                                y=round(sum(p[1] for p in f_pts) / len(f_pts), 1)),
                                   "to": dict(floor=tf, x=round(sum(p[0] for p in t_pts) / len(t_pts), 1),
                                              y=round(sum(p[1] for p in t_pts) / len(t_pts), 1)),
                                   "label": room.get("annotation") or ""}
                            ))
                    if stairs:
                        result[mid] = stairs
        return result

    @staticmethod
    def _materialize_display(
        base_view,
        reader,
        load_shared_structure,
        target_dir: Path,
        mid: str,
        fid: str,
        *,
        display_rel,
        typed_row,
        mask_rel,
    ):
        safe_mid = mid.replace("/", "_").replace("\\", "_")
        safe_fid = fid.replace("/", "_").replace("\\", "_")
        out_path = target_dir / f"{safe_mid}__{safe_fid}.png"
        mask_cache = target_dir / f"{safe_mid}__{safe_fid}__mask.png"

        # Always extract binary walkable mask when available so A* pathfinding works
        # even when displaying a bundled rendered PNG!
        binary = None
        if not mask_cache.is_file():
            if typed_row and typed_row.get("resourcePath"):
                try:
                    ref = load_shared_structure(
                        base_view.path(typed_row["resourcePath"]),
                        resource_root=base_view.root,
                        expected_binding=dict(
                            profile=typed_row["profile"],
                            mapId=mid,
                            floor=fid,
                            variant=typed_row.get("variant", "variant-01"),
                        ),
                        read_resource=reader,
                    )
                    if ref is not None and ref.clean_mask is not None:
                        binary = (ref.clean_mask > 0).astype(np.uint8)
                except (OSError, ValueError, KeyError):
                    binary = None
            if binary is None and mask_rel:
                try:
                    raw = reader(base_view.path(mask_rel))
                    mask = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
                    if mask is not None:
                        if mask.ndim == 3:
                            alpha = mask[:, :, 3] if mask.shape[2] == 4 else cv2.cvtColor(mask, cv2.COLOR_BGR2GRAY)
                        else:
                            alpha = mask
                        binary = (alpha > 16).astype(np.uint8)
                except (OSError, ValueError, KeyError):
                    binary = None
            if binary is not None:
                _write_cached_png(mask_cache, Image.fromarray(binary * 255))

        if out_path.is_file():
            try:
                with Image.open(out_path) as img:
                    img.load()
                    return out_path, img.size, (mask_cache if mask_cache.is_file() else None)
            except (OSError, ValueError):
                try:
                    out_path.unlink()
                except OSError:
                    pass

        if display_rel:
            try:
                raw = reader(base_view.path(display_rel))
                with Image.open(io.BytesIO(raw)) as image:
                    image.load()
                    size = image.size
                    _write_cached_png(out_path, image, png_bytes=raw if image.format == "PNG" else None)
                return out_path, size, (mask_cache if mask_cache.is_file() else None)
            except (OSError, ValueError, KeyError):
                pass

        if binary is None and mask_cache.is_file():
            cached = _read_cached_mask(mask_cache)
            if cached is not None:
                binary = (cached > 16).astype(np.uint8)
        if binary is None:
            return None, (0, 0), None

        h, w = binary.shape[:2]
        edge = cv2.morphologyEx(binary, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0
        canvas = np.zeros((h, w, 4), dtype=np.uint8)
        canvas[binary > 0] = (58, 66, 82, 235)
        canvas[edge] = (176, 194, 218, 255)
        _write_cached_png(out_path, Image.fromarray(canvas, mode="RGBA"))
        return out_path, (int(w), int(h)), (mask_cache if mask_cache.is_file() else None)

    @staticmethod
    def _parse_room_polygons_doc(doc, *, season: str, mode: str) -> dict[tuple[str, str], dict]:
        """Parse ``xingtu-room-polygons-v1`` into {(map_id, floor): {width, height, rooms}}."""
        if not isinstance(doc, dict):
            return {}
        maps_dict = None
        if isinstance(doc.get("maps"), dict):
            maps_dict = doc["maps"]
        elif isinstance(doc.get("seasons"), dict):
            maps_dict = (doc["seasons"].get(str(season)) or {}).get(str(mode))
        if not isinstance(maps_dict, dict):
            return {}
        result: dict[tuple[str, str], dict] = {}
        for mid, floors in maps_dict.items():
            if not isinstance(floors, dict):
                continue
            for fid, fdata in floors.items():
                if isinstance(fdata, dict) and isinstance(fdata.get("rooms"), list) and fdata["rooms"]:
                    result[(str(mid), str(fid))] = fdata
        return result

    @property
    def has_true_rooms(self) -> bool:
        return bool(self._has_true_rooms)

    @property
    def available(self):
        return bool(self._maps)

    def maps(self):
        return [(mid, row["name"]) for mid, row in self._maps.items()]

    def has(self, mid):
        return str(mid) in self._maps

    def name(self, mid):
        return self._maps.get(str(mid), {}).get("name", "")

    def templates(self):
        return {mid: mid for mid in self._maps}

    def map_floors(self, mid):
        entry = self._maps.get(str(mid))
        if not entry:
            return ()
        return tuple(fl for fl in self.floor_ids if fl in entry["floors"]) or tuple(entry["floors"].keys())

    def floor(self, mid, floor):
        entry = self._maps.get(str(mid))
        fid = str(floor)
        if not entry or fid not in entry["floors"]:
            raise RouteError("地图楼层不属于当前结构包")
        row = entry["floors"][fid]
        return SimpleNamespace(
            image_path=row["path"],
            image_size=row["size"],
            to_native=np.eye(3),
            to_image=np.eye(3),
            metadata=dict(id=fid, width=row["size"][0], height=row["size"][1]),
        )

    def image(self, mid, floor):
        with Image.open(self.floor(mid, floor).image_path) as img:
            return img.convert("RGBA")

    def landmark_binding(self, mid, floor):
        """Native canvas and clean-mask digest for S1 map landmarks, or None."""
        row = self._maps.get(str(mid), {}).get("floors", {}).get(str(floor))
        if not row or not row.get("mask_cache"):
            return None
        key = (str(mid), str(floor), str(row["mask_cache"]))
        cache = self.__dict__.setdefault("_landmark_bindings", {})
        if key not in cache:
            mask = _read_cached_mask(row["mask_cache"])
            if mask is None or (mask.shape[1], mask.shape[0]) != tuple(row["size"]):
                cache[key] = None
            else:
                from map_landmarks import mask_sha256
                cache[key] = dict(width=int(mask.shape[1]), height=int(mask.shape[0]),
                                  maskSha256=mask_sha256(mask), toImage=np.eye(3))
        return cache[key]

    def graph(self, mid):
        key = str(mid)
        if key not in self._maps:
            raise RouteError("当前结构包中找不到该地图")
        # Preview and live display workers may request the same graph concurrently.
        with self._graph_lock:
            graph = self._graphs.pop(key, None)
            if graph is None:
                graph = _ImportedStructureGraph(self, key)
            self._graphs[key] = graph
            while len(self._graphs) > 3:
                self._graphs.pop(next(iter(self._graphs)))
            return graph

    def validate_reference(self, mid, floor, clean_mask):
        from map_landmarks import mask_sha256
        binding = self.landmark_binding(mid, floor)
        if (not binding or clean_mask is None
                or tuple(clean_mask.shape) != (binding["height"], binding["width"])
                or mask_sha256(clean_mask) != binding["maskSha256"]):
            raise RouteError("自定义地图与当前结构包不匹配")

    def icon_overlay(self, mid, floor):
        """Load optional lossless transparent icon overlay PNG for ``(mid, floor)``."""
        try:
            import io as _io, sys as _sys, zipfile as _zipfile
            zip_path = Path(getattr(_sys, "_MEIPASS", Path(__file__).resolve().parent)) / "s1_icon_overlays.zip"
            if not zip_path.is_file():
                return None
            member = f"{self.scope.season}/{self.scope.runtime_mode}/{mid}/{floor}.png"
            with _zipfile.ZipFile(zip_path, "r") as zf:
                if member not in zf.namelist():
                    return None
                raw = zf.read(member)
            with Image.open(_io.BytesIO(raw)) as img:
                return img.convert("RGBA")
        except (OSError, ValueError, KeyError):
            return None

    def walkable_mask_canvas(self, mid, floor):
        """Load cached binary walkable mask array for ``(mid, floor)`` when available."""
        row = (self._maps.get(str(mid)) or {}).get("floors", {}).get(str(floor))
        mask_cache = row.get("mask_cache") if isinstance(row, dict) else None
        if mask_cache is not None and Path(mask_cache).is_file():
            raw = _read_cached_mask(mask_cache)
            if raw is not None:
                return (raw > 16).astype(np.uint8) * 255
        return None

    def render_layer(self, mid, floor, reference, points, *, point_numbers=False, theme="original", ink=None):
        from custom_maps import DEFAULT_THEME, BASE_THEME_MAP, recolor_base_image
        self.validate_reference(mid, floor, reference.clean_mask)
        canvas = self.image(mid, floor)
        graph = self.graph(mid)
        if theme and theme != DEFAULT_THEME and theme in BASE_THEME_MAP:
            wf = graph.floors.get(str(floor))
            rmask = wf.room_mask_canvas((canvas.height, canvas.width)) if wf is not None else None
            if rmask is not None:
                wmask = self.walkable_mask_canvas(mid, floor)
                if wmask is None and reference.clean_mask is not None:
                    wmask = (np.asarray(reference.clean_mask) > 0).astype(np.uint8) * 255
                doors = wf.door_openings((canvas.height, canvas.width)) if hasattr(wf, "door_openings") else []
                canvas = recolor_base_image(
                    canvas, rmask, theme, walkable_mask=wmask, doors=doors
                )
        segments = graph.plan(points)
        if ink and str(floor) == "-4":
            segments = fourth.display_segments(self, mid, ink) + segments
        markers = marker_groups(points, str(floor), per_floor=True) if point_numbers else []
        draw_route(
            ImageDraw.Draw(canvas), lambda p: p, graph.floor_lines(segments, str(floor)), markers,
            width=6, pill=20, marker_offset=48 if point_numbers else 0, marker_bounds=canvas.size,
            width_scales=graph.floor_line_width_scales(segments, str(floor)),
            highlights=graph.floor_highlights(points, str(floor)),
        )
        height, width = reference.shape[:2]
        rgba = np.asarray(canvas)
        if rgba.shape[1] != width or rgba.shape[0] != height:
            rgba = cv2.resize(rgba, (width, height), interpolation=cv2.INTER_LINEAR)
        pixels = np.ascontiguousarray(rgba[:, :, [2, 1, 0, 3]])
        pixels[pixels[:, :, 3] == 0] = 0
        return pixels

    def package_maps(self, gallery, cancelled=lambda: False):
        maps = []
        for mid, row in (gallery.get("maps") or {}).items():
            if cancelled():
                raise RouteError("已停止投稿")
            if fourth.has_fourth(row):
                maps.append(fourth.package_entry(self, mid, row))
                continue
            if not row.get("points"):
                continue
            if not self.has(mid):
                raise RouteError(f"地图 {str(mid)[:48]} 未安装或已退役，无法完整打包。请导出 JSON 保留原路线")
            plan = self.graph(mid).document(row["points"])
            maps.append(dict(
                mapEntryId=package_map_entry_id(self.scope, mid, plan),
                displayName=self.name(mid),
                defaultFloor=plan["points"][0]["floor"],
                floors=[],
                routePlan=plan,
            ))
        if not 1 <= len(maps) <= self.scope.max_maps:
            raise RouteError("请选择含有已保存路线的图库")
        fourth.check_shared_size(maps)
        return maps

    @staticmethod
    def _normalize_imported_floor(raw_floor: str) -> str:
        val = str(raw_floor or "").strip()
        low = val.lower()
        if low == "minus-1":
            return "B1"
        if low.startswith("b") and low[1:].isdigit():
            return f"-{low[1:]}"
        return val

    def _route_coordinates(self, mid, template, plan, points):
        from android_route_grid_index import lookup_android_grid
        from route_plaza_navigation import NAVIGATION_VERSION, TEMPLATES

        signature = plan.get("navigationSignature")
        if template == mid and signature == self.graph(mid).navigation_digest:
            return "native", {}

        version = plan.get("navigationVersion", NAVIGATION_VERSION)
        if type(version) is not int or version != NAVIGATION_VERSION:
            raise RouteError("路线导航版本无法识别")

        route_floors = {self._point_floor(mid, point) for point in points}
        if self.scope.id == "classic-hard":
            source_id, artwork, navigation = CLASSIC_S0[template]
            drawn = plan.get("kind") == "drawn-route" and plan.get("version") == 1
            if drawn:
                planner = self.graph(mid)._verified_android_planner()
                if planner:
                    if planner.android.template.get("artworkSignature") != artwork:
                        raise RouteError("困难路线底图版本不匹配")
                    return "registered-drawing", planner.android.drawn_frames(plan)
            # Without a verified planner retain the old current-artwork-only
            # import. Historical transforms never use an unbound native graph.
            if (plan.get("artworkSignature") != artwork
                    or not drawn and (plan.get("kind") != "planned-route"
                                      or plan.get("version") != 2 or signature != navigation)):
                raise RouteError("困难路线底图版本不匹配")
            floors = {}
            for fid in route_floors:
                grid = lookup_android_grid(template, source_id, fid)
                if grid is None or tuple(grid[2:]) != tuple(self._maps[mid]["floors"][fid]["size"]):
                    raise RouteError("困难路线底图尺寸不匹配")
                floors[fid] = grid, None
            return ("drawn" if drawn else "cell"), floors

        if self.scope.id == "legacy-nightmare":
            metadata = TEMPLATES[template]
            if signature not in (metadata["navigationSignature"], *metadata["compatibleNavigationSignatures"]):
                raise RouteError("噩梦路线导航版本不匹配")
            _, _, registrations = LEGACY_S0[template]
            floors = {}
            for fid in route_floors:
                (height, width), mask, matrix = registrations[fid]
                binding = self.landmark_binding(mid, fid)
                if (not binding or binding["maskSha256"] != mask
                        or (binding["width"], binding["height"]) != (width, height)):
                    raise RouteError("噩梦路线结构绑定与当前底图不匹配")
                grid = metadata["floors"][fid]
                floors[fid] = (grid["cols"], grid["step"], grid["width"], grid["height"]), matrix
            return "cell", floors

        if self.scope.season == "s1":
            from map_landmarks import bound_entry

            from s1_android_route_registration import S1_CURRENT

            pair = signature, plan.get("floorAssociationSignature")
            current = S1_CURRENT.get(mid)
            if template == f"season-s1-{mid}" and current and pair == current[0]:
                floors = {}
                for fid in route_floors:
                    registration = current[1].get(fid)
                    if registration is None:
                        raise RouteError("磷光症路线楼层未提供已验证的安卓坐标绑定")
                    from android_native_route_planner import s1_floor_registration
                    validated = s1_floor_registration(self, mid, fid)
                    if validated is None:
                        raise RouteError("磷光症路线结构绑定与当前底图不匹配")
                    grid, matrix = validated
                    floors[fid] = grid, matrix
                return "cell", floors
            if template != f"season-s1-{mid}" or pair not in S1_ROUTE_SIGNATURES.get(mid, ()):
                raise RouteError("磷光症路线导航或楼层资料版本不匹配")
            floors = {}
            for fid in route_floors:
                grid = lookup_android_grid(template, mid, fid)
                image_size, android_mask, matrix = S1_DISPLAY_REGISTRATION[mid][fid]
                bound = bound_entry(mid, fid, self.landmark_binding(mid, fid))
                if (grid is None or grid[2:] != image_size or bound is None
                        or bound["androidLayerMaskSha256"] != android_mask):
                    raise RouteError("磷光症路线结构绑定与当前底图不匹配")
                floors[fid] = grid, matrix
            return "cell", floors

        raise RouteError("当前结构包缺少这套路线对应的安卓底图坐标绑定")

    def _point_floor(self, mid, point):
        raw = str(point.get("floor") or "").strip()
        floors = self._maps[mid]["floors"]
        if raw in floors:
            return raw
        normalized = self._normalize_imported_floor(raw)
        if normalized in floors:
            return normalized
        if "B1" in floors and normalized == "-1":
            return "B1"
        raise RouteError(f"路线点楼层 {raw or '未知'} 不属于当前结构包")

    def _route_map(self, entry, plan):
        template = str(plan.get("templateId") or "")
        declared = str(plan.get("sourceMapId") or "")
        if template in LEGACY_S0 and self.scope.id == "legacy-nightmare":
            mid, android_id, _ = LEGACY_S0[template]
        elif template in CLASSIC_S0 and self.scope.id == "classic-hard":
            android_id = CLASSIC_S0[template][0]
            mid = f"difficult-{android_id}"
        else:
            mid = declared or str(entry.get("mapEntryId") or template)
            android_id = mid
        if declared and declared not in (mid, android_id):
            raise RouteError("路线模板与地图编号不一致")
        return mid, template

    def _decode_imported_point(
        self,
        mid: str,
        pt: dict,
        *,
        default_color: str,
        coordinate_kind: str,
        floor_coordinates: dict,
    ) -> dict:
        if not isinstance(pt, dict):
            raise RouteError("路线点格式无效")
        fid = self._point_floor(mid, pt)
        w, h = self._maps[mid]["floors"][fid]["size"]
        if coordinate_kind == "native":
            x, y = pt.get("x"), pt.get("y")
        elif coordinate_kind == "drawn":
            x, y = normalized_artwork_point(pt, w, h)
        else:
            grid, matrix = floor_coordinates[fid]
            x, y = grid_artwork_point(pt.get("cell"), grid)
            if matrix is not None:
                a, b, c, d, e, f = matrix
                x, y = a * x + b * y + c, d * x + e * y + f
        if (type(x) not in (int, float) or type(y) not in (int, float)
                or not (0 <= x < w and 0 <= y < h)):
            raise RouteError("路线点超出结构图范围")

        wf = self.graph(mid).floors.get(fid)
        kind = str(pt.get("kind") or "via")
        room = pt.get("room")
        if coordinate_kind == "cell" and wf is not None:
            snapped = wf.snap(x, y)
            if snapped is None:
                raise RouteError("路线点附近没有可通行道路")
            x, y = snapped
            if kind == "room" and not room:
                room = wf._room_at(x, y)
        result = dict(
            floor=fid,
            x=round(x, 2),
            y=round(y, 2),
            kind=kind,
            room=room,
            color=str(pt.get("color") or default_color or DEFAULT_COLOR),
            start=bool(pt.get("start", pt.get("newStart", False))),
        )
        if pt.get("width") in ("thin", "thick"):
            result["width"] = pt["width"]
        if pt.get("highlight"):
            result["highlight"] = pt["highlight"]
        return result

    def import_maps(self, manifest):
        schema_version = manifest.get("schemaVersion")
        if self.scope.id == "legacy-nightmare" and schema_version == 3:
            if (manifest.get("mode") != "nightmare"
                    or manifest.get("routeCatalogId") not in (None, "", self.scope.id)
                    or manifest.get("scenario") not in (None, "", self.scope.scenario)):
                raise RouteError("路线包不属于当前场景或难度")
        elif (manifest.get("routeCatalogId"), manifest.get("scenario"), manifest.get("mode")) != (
                self.scope.id, self.scope.scenario, self.scope.mode):
            raise RouteError("路线包不属于当前场景或难度")
        maps = {}
        seen = set()
        report = dict(maps=0, missingMaps=0, droppedPoints=0,
                      versionMismatchMaps=0, legacyNavigationMaps=0)
        fourth.check_shared_size(manifest.get("maps") or ())
        for entry in manifest.get("maps") or ():
            plan = entry.get("routePlan") if isinstance(entry, dict) else None
            if not isinstance(plan, dict):
                raise RouteError("路线包缺少路线规划数据")
            mid, template = self._route_map(entry, plan)
            if mid in seen:
                raise RouteError("路线包地图重复")
            seen.add(mid)
            if not self.has(mid):
                report["missingMaps"] += 1
                if retired_route(self.scope, mid, plan):
                    report["retiredMaps"] = report.get("retiredMaps", 0) + 1
                continue
            if (plan.get("scenario", self.scope.scenario) != self.scope.scenario
                    or plan.get("difficulty", self.scope.mode) != self.scope.mode):
                raise RouteError("路线方案不属于当前场景或难度")
            default_color = str(plan.get("lineColor") or DEFAULT_COLOR)
            points = plan.get("points")
            ink = fourth.import_attachment(self, mid, entry, schema_version)
            if (not isinstance(points, list) or not (points or ink) or len(points) > self.max_points
                    or any(not isinstance(point, dict) for point in points)):
                raise RouteError("路线点格式或数量无效")
            try:
                kind, floors = self._route_coordinates(mid, template, plan, points)
                if ink and not fourth.matches(self, mid, ink["b4Drawing"]):
                    raise RouteError("B4 路线与当前结构包的底图不匹配")
            except (RouteError, KeyError) as error:
                report["versionMismatchMaps"] += 1
                report.setdefault("bindingError", str(error) if isinstance(error, RouteError) else
                                  "当前结构包缺少这张路线底图的坐标绑定")
                continue
            try:
                planner = self.graph(mid)._verified_android_planner() if kind in ("cell", "registered-drawing") else None
                if kind == "registered-drawing":
                    projected = planner.android.migrate_drawing(plan, floors)
                    decoded = [planner.to_native(point) for point in projected]
                elif planner and planner.matches_document(plan):
                    decoded = planner.decode_document(points, default_color)
                else:
                    decoded = [self._decode_imported_point(mid, point, default_color=default_color,
                                coordinate_kind=kind, floor_coordinates=floors) for point in points]
            except RouteError as error:
                report["droppedPoints"] += len(points)
                report.setdefault("pointError", str(error))
                continue
            maps[mid] = dict(points=decoded, **ink)
        report["maps"] = len(maps)
        return maps, report
