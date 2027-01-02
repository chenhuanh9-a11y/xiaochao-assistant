"""Custom nightmare maps: the player's own art, game road data, saved routes.

Three things are combined per map floor:
- display: a legacy custom-map image (the maintainer's own art) plus a 3x3
  matrix from its pixels to the native structure canvas, found by
  registration when the package was built;
- planning: the game's road graph for that floor (tile-centre points, room
  ids, typed links through paired doors) in native pixels;
- cross-floor: verified stairs carried over from the legacy editor, also in
  native pixels, because the game data has no verified transfers yet.

Routes are saved as data (ordered targets with colours), never as images.
The in-game layer is the legacy image warped into the native canvas with the
route drawn on top, so the overlay's identity bridge aligns it like the
structure itself.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import sys
import threading
import tempfile
import time
import uuid

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

SCHEMA = "xingtu-custom-maps-v1"
GALLERY_SCHEMA = "xingtu-custom-gallery-v1"
FLOORS = ("B1", "1", "2")
FLOOR_LABELS = {"B1": "负一楼", "1": "一楼", "2": "二楼"}
COLORS = (
    ("#FF4D4F", "主红"),
    ("#63CAFF", "浅蓝"),
    ("#FFD54F", "黄色"),
    ("#C06CFF", "亮紫"),
    ("#FF6B81", "粉红"),
    ("#63E6BE", "绿色"),
    ("#FFFFFF", "白色"),
)
DEFAULT_COLOR = "#63CAFF"
LINE_WIDTHS = (
    ("thin", "细", 0.72),
    ("normal", "中", 1.0),
    ("thick", "粗", 1.45),
)
LINE_WIDTH_SCALES = {key: scale for key, _name, scale in LINE_WIDTHS}
HIGHLIGHT_COLORS = (
    ("", "无"),
    ("#FFD54F", "黄框"),
    ("#C06CFF", "紫框"),
    ("#FF4D4F", "红框"),
    ("#63CAFF", "蓝框"),
)
BASE_THEMES = (
    ("original", "无描边", None, None),
    ("outline-dark", "黑色描边", (18, 24, 34), (18, 24, 34)),
    ("outline-light", "白色描边", (245, 248, 255), (245, 248, 255)),
)
BASE_THEME_MAP = {tid: (room_rgb, hall_rgb) for tid, _name, room_rgb, hall_rgb in BASE_THEMES}
DEFAULT_THEME = "original"
ROUTE_STYLE = {
    "canvasBaseWidth": 4.2,
    "canvasOutlineScale": 1.7,
    "highlightOutlineWidth": 7.0,
    "highlightStrokeWidth": 4.2,
    "highlightFillAlpha": 0.12,
    "numberFontSize": 15,
    "numberFill": "#14334b",
    "numberBorder": "#ffe066",
    "numberText": "#ffe873",
    "outlineColor": "#0f1b28",
}
MAX_POINTS = 128
PICK_RADIUS = 45  # Native pixels: within one road tile (60 px) of a point.
PROFILE_PREFIX = "custom:"
DEFAULT_GALLERY_ID = "default"
LEGACY_SCHEMA = "xingtu-custom-routes-v1"
PLAZA_SOURCE_KEYS = ("workId", "versionId", "revision", "workRevision", "author", "title")

USER_ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
DEFAULT_LIBRARY_ROOT = Path(os.environ.get("XINGTU_CUSTOM_MAPS_ROOT", "") or USER_ROOT / "assets" / "custom-maps")
DEFAULT_GALLERY_FILE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "custom_default_gallery.json"


class RouteError(ValueError):
    pass


def _plaza_revision(source, key):
    value = source.get(key)
    return value if type(value) is int and value > 0 else 0


def _check_plaza_replacement(previous, incoming):
    """Compare publications, not the independently numbered mode packages.

    Old stores only remember the package. Until the first verified publication
    is saved, use its package counter to guard against obvious rollback.
    """
    old = _plaza_revision(previous, "workRevision")
    new = _plaza_revision(incoming, "workRevision")
    same = previous["versionId"] == incoming["versionId"]
    if old and new and new > old and not same:
        return  # The author may deliberately reuse an older mode package.
    if old and (new != old or not same):
        raise RouteError("广场版本较旧或无法确认版本，已保留本地路线。请刷新广场。")
    package = _plaza_revision(previous, "revision")
    replacement = _plaza_revision(incoming, "revision")
    if replacement < package or (same and package and replacement != package):
        raise RouteError("路线包较旧或与已下载的版本不一致，已保留本地路线。请刷新广场。")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def mask_sha256(mask) -> str:
    """Hash the binary native canvas, independent of strides and 1/255 values."""
    array = np.asarray(mask)
    if array.ndim != 2:
        raise ValueError("结构 mask 必须是二维数组")
    return hashlib.sha256(np.ascontiguousarray(array > 0, dtype=np.uint8).tobytes()).hexdigest()


def _rgb(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    return tuple(int(color[index:index + 2], 16) for index in (0, 2, 4))


def _valid_color(value) -> bool:
    return isinstance(value, str) and len(value) == 7 and value[0] == "#" and all(
        c in "0123456789abcdefABCDEF" for c in value[1:])


# Library ----------------------------------------------------------------------
@dataclass(frozen=True)
class FloorAsset:
    map_id: str
    floor: str
    image_path: Path
    image_size: tuple[int, int]
    to_native: np.ndarray  # 3x3, image pixels -> native pixels
    native_shape: tuple[int, int]
    topology_path: Path
    entrances: tuple[tuple[str, float, float], ...]  # label, image x, image y
    # The legacy template art the Android route cells and legacy stairs are defined on.
    # Same as the display image unless the package ships redrawn art.
    template_size: tuple[int, int] | None = None
    template_to_native: np.ndarray | None = None

    def __post_init__(self):
        if self.template_size is None:
            object.__setattr__(self, "template_size", self.image_size)
            object.__setattr__(self, "template_to_native", self.to_native)

    @property
    def to_image(self) -> np.ndarray:
        return np.linalg.inv(self.to_native)


class CustomMapLibrary:
    """Read-only access to an installed custom map package."""

    def __init__(self, root: Path = DEFAULT_LIBRARY_ROOT):
        self.root = Path(root)
        self.error = ""
        self.version = ""
        self._maps: dict[str, dict] = {}
        self._order: list[str] = []
        self._graphs: dict[str, MapGraph] = {}
        self._verified: set[Path] = set()
        self._images: dict[tuple, Image.Image] = {}
        self._lock = threading.RLock()
        self.art_includes_exits = False
        try:
            manifest = json.loads((self.root / "manifest.json").read_text("utf-8"))
            if manifest.get("schema") != SCHEMA:
                raise ValueError("自定义地图资源版本不受支持")
            self.version = str(manifest.get("version") or "")
            art = manifest.get("art")
            self.art_includes_exits = isinstance(art, dict) and art.get("includesExits") is True
            for row in manifest["maps"]:
                self._maps[row["mapId"]] = row
            self._order = [row["mapId"] for row in sorted(manifest["maps"], key=lambda r: r.get("templateNumber", 0))]
        except FileNotFoundError:
            self.error = "自定义地图资源未安装"
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.error = f"自定义地图资源无法读取：{error}"

    @property
    def available(self) -> bool:
        return not self.error and bool(self._maps)

    @property
    def has_true_rooms(self) -> bool:
        return self.available

    def maps(self) -> list[tuple[str, str]]:
        from map_display_names import format_map_display_name
        return [
            (map_id, format_map_display_name(map_id, self._maps[map_id]["name"], season="s0", mode="nightmare"))
            for map_id in self._order
        ]

    def templates(self) -> dict[str, str]:
        """Map id -> legacy Android template id, independent of display art."""
        return {mid: row["templateId"] for mid, row in self._maps.items() if isinstance(row.get("templateId"), str)}

    def submission_navigation(self, map_id) -> dict:
        """Authoritative Android cells/edges, separate from native editor roads."""
        binding = self._maps.get(str(map_id), {}).get("routeSubmission")
        if not isinstance(binding, dict):
            raise RouteError(f"地图 {self.name(map_id)} 缺少投稿导航资源，请更新自定义地图资源后重试")
        path = self._checked(binding["path"], binding["sha256"])
        if path.stat().st_size > 6 * 1024 * 1024:
            raise RouteError("投稿导航资源过大")
        return json.loads(path.read_text("utf-8"))

    def has(self, map_id) -> bool:
        return str(map_id) in self._maps

    def name(self, map_id) -> str:
        from map_display_names import format_map_display_name
        raw = self._maps.get(str(map_id), {}).get("name", str(map_id))
        return format_map_display_name(str(map_id), raw, season="s0", mode="nightmare")

    def _checked(self, relative: str, expected: str) -> Path:
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise ValueError("资源路径越界")
        if path not in self._verified:
            if _sha256(path) != expected:
                raise ValueError(f"资源文件校验失败：{relative}")
            self._verified.add(path)
        return path

    def floor(self, map_id, floor) -> FloorAsset:
        row = self._maps[str(map_id)]["floors"][str(floor)]
        template = row.get("template") if isinstance(row.get("template"), dict) else None
        return FloorAsset(
            map_id=str(map_id), floor=str(floor),
            image_path=self._checked(row["image"], row["imageSha256"]),
            image_size=tuple(row["imageSize"]), to_native=np.asarray(row["matrixImageToNative"], np.float64),
            native_shape=tuple(row["nativeShape"]),
            topology_path=self._checked(row["topology"], row["topologySha256"]),
            entrances=tuple((e["label"], float(e["x"]), float(e["y"])) for e in row.get("entrances", ())),
            template_size=tuple(template["imageSize"]) if template else None,
            template_to_native=np.asarray(template["matrixImageToNative"], np.float64) if template else None)

    def image(self, map_id, floor) -> Image.Image:
        key = (str(map_id), str(floor))
        with self._lock:
            image = self._images.get(key)
            if image is None:
                with Image.open(self.floor(map_id, floor).image_path) as source:
                    image = source.convert("RGBA")
                self._images[key] = image
                while len(self._images) > 6:
                    self._images.pop(next(iter(self._images)))
            return image

    def validate_reference(self, map_id, floor, clean_mask) -> None:
        """Fail closed when the current runtime geometry differs from registration."""
        row = self._maps[str(map_id)]["floors"][str(floor)]
        if tuple(np.asarray(clean_mask).shape) != tuple(row["nativeShape"]):
            raise ValueError("自定义地图与当前地图结构尺寸不一致")
        expected = row.get("maskSha256")
        if (not isinstance(expected, str) or len(expected) != 64
                or mask_sha256(clean_mask) != expected):
            raise ValueError("自定义地图与当前地图结构 mask 校验不一致，请更新资源包")

    def exit_icon(self) -> Image.Image | None:
        try:
            with Image.open(self.root / "exit-icon.png") as icon:
                return icon.convert("RGBA")
        except OSError:
            return None

    def graph(self, map_id) -> "MapGraph":
        map_id = str(map_id)
        with self._lock:
            graph = self._graphs.get(map_id)
            if graph is None:
                floors = {floor: FloorGraph.load(self.floor(map_id, floor).topology_path)
                          for floor in FLOORS if floor in self._maps[map_id]["floors"]}
                graph = self._graphs[map_id] = MapGraph(floors, self._maps[map_id].get("stairs", ()))
            return graph


# Road graph -------------------------------------------------------------------
class FloorGraph:
    def __init__(self, points, rooms, links):
        self.points = np.asarray(points, np.float64)
        self.rooms = list(rooms)
        self.neighbours: list[list[tuple[int, float]]] = [[] for _ in self.points]
        for a, b, _kind in links:
            cost = float(np.hypot(*(self.points[a] - self.points[b])))
            self.neighbours[a].append((b, cost))
            self.neighbours[b].append((a, cost))
        members: dict[str, list[int]] = {}
        for index, room in enumerate(self.rooms):
            members.setdefault(room, []).append(index)
        self.room_members = members
        self.room_anchor: dict[str, int] = {}
        self.is_room: dict[str, bool] = {}
        for room, indexes in members.items():
            block = self.points[indexes]
            span = (block.max(axis=0) - block.min(axis=0)) / 60 + 1
            # One tile wide is a corridor; a real room spans two tiles both ways.
            self.is_room[room] = bool(span.min() >= 2)
            centre = block.mean(axis=0)
            self.room_anchor[room] = indexes[int(np.argmin(np.hypot(*(block - centre).T)))]

    @classmethod
    def load(cls, path: Path) -> "FloorGraph":
        data = json.loads(Path(path).read_text("utf-8"))
        return cls(data["points"], data["pointRooms"], data["links"])

    def nearest(self, x, y, radius=PICK_RADIUS) -> int | None:
        if not len(self.points):
            return None
        distance = np.hypot(self.points[:, 0] - x, self.points[:, 1] - y)
        index = int(np.argmin(distance))
        return index if distance[index] <= radius else None

    def room_mask_canvas(self, shape_hw: tuple[int, int], *, pad: float = 14.0) -> np.ndarray:
        """Build a uint8 mask (255 inside rooms, 0 outside) on ``shape_hw`` for base recoloring."""
        h, w = int(shape_hw[0]), int(shape_hw[1])
        mask = np.zeros((h, w), dtype=np.uint8)
        for room, flag in self.is_room.items():
            if not flag:
                continue
            poly = self.room_contour(room, pad=pad)
            if poly and len(poly) >= 3:
                pts = np.round(np.asarray(poly, dtype=np.float32)).astype(np.int32).reshape((-1, 1, 2))
                cv2.fillPoly(mask, [pts], 255)
        return mask

    def room_contour(self, room: str, *, pad: float = 14.0) -> list[tuple[float, float]] | None:
        """Trace the actual room shape polygon from all graph nodes belonging to ``room``."""
        members = self.room_members.get(room)
        if not members:
            return None
        pts = self.points[members]
        if len(pts) < 3:
            cx, cy = float(np.mean(pts[:, 0])), float(np.mean(pts[:, 1]))
            r = max(24.0, pad * 2.0)
            return [(cx - r, cy - r), (cx + r, cy - r), (cx + r, cy + r), (cx - r, cy + r)]
        # Rasterize room nodes on a compact grid to preserve concave/L-shaped/octagonal silhouettes.
        step = 15.0
        min_x, min_y = float(np.min(pts[:, 0])) - pad - step * 3, float(np.min(pts[:, 1])) - pad - step * 3
        max_x, max_y = float(np.max(pts[:, 0])) + pad + step * 3, float(np.max(pts[:, 1])) + pad + step * 3
        gw = max(8, int(math.ceil((max_x - min_x) / step)) + 1)
        gh = max(8, int(math.ceil((max_y - min_y) / step)) + 1)
        mask = np.zeros((gh, gw), dtype=np.uint8)
        gx = np.clip(np.round((pts[:, 0] - min_x) / step).astype(np.int32), 0, gw - 1)
        gy = np.clip(np.round((pts[:, 1] - min_y) / step).astype(np.int32), 0, gh - 1)
        mask[gy, gx] = 255
        # Dilate by half a typical node pitch + pad, then close small holes.
        k_dil = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        mask = cv2.dilate(mask, k_dil, iterations=1)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k_dil)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return None
        largest = max(contours, key=cv2.contourArea)
        peri = cv2.arcLength(largest, True)
        approx = cv2.approxPolyDP(largest, max(1.0, 0.015 * peri), True)
        poly = [(float(pt[0][0] * step + min_x), float(pt[0][1] * step + min_y)) for pt in approx]
        return poly if len(poly) >= 3 else None


class MapGraph:
    """Three floors joined by stairs; nodes are (floor, point index)."""

    def __init__(self, floors: dict[str, FloorGraph], stairs):
        self.floors = floors
        self.links: dict[tuple[str, int], list[tuple[tuple[str, int], float]]] = {}
        for stair in stairs:
            ends = []
            for end in (stair["from"], stair["to"]):
                graph = floors.get(end["floor"])
                node = graph.nearest(end["x"], end["y"], radius=60) if graph is not None else None
                ends.append(None if node is None else (end["floor"], node))
            if None in ends or not stair.get("cost", 0) > 0:
                continue
            self.links.setdefault(ends[0], []).append((ends[1], float(stair["cost"])))
            if stair.get("bidirectional", True):
                self.links.setdefault(ends[1], []).append((ends[0], float(stair["cost"])))

    def pick(self, floor, x, y) -> dict | None:
        """Old editor rule: a click in a room targets the room; elsewhere a via point."""
        graph = self.floors.get(floor)
        node = graph.nearest(x, y) if graph is not None else None
        if node is None:
            return None
        room = graph.rooms[node]
        if graph.is_room.get(room):
            anchor = graph.room_anchor[room]
            px, py = graph.points[anchor]
            return dict(floor=floor, x=float(px), y=float(py), kind="room", room=room)
        px, py = graph.points[node]
        return dict(floor=floor, x=float(px), y=float(py), kind="via", room=None)

    def node(self, point) -> tuple[str, int]:
        graph = self.floors.get(point.get("floor"))
        if graph is None:
            raise RouteError("目标所在楼层不存在")
        if point.get("kind") == "room" and point.get("room") in graph.room_anchor:
            return point["floor"], graph.room_anchor[point["room"]]
        node = graph.nearest(point.get("x", -1e9), point.get("y", -1e9))
        if node is None:
            raise RouteError("目标不在可走区域内")
        return point["floor"], node

    def path(self, start: tuple[str, int], goal: tuple[str, int]) -> tuple[list[tuple[str, int]], float]:
        if start == goal:
            return [start], 0.0
        same_floor = start[0] == goal[0]
        target = self.floors[goal[0]].points[goal[1]]
        def heuristic(node):
            # Stairs may leave this floor and return near the goal for less
            # than its Euclidean distance. Dijkstra is admissible in that case.
            if self.links or not same_floor or node[0] != goal[0]:
                return 0.0
            return float(math.hypot(*(self.floors[node[0]].points[node[1]] - target)))
        best = {start: 0.0}
        parent = {}
        queue = [(heuristic(start), 0.0, start)]
        while queue:
            _, cost, node = heapq.heappop(queue)
            if node == goal:
                cells = [node]
                while cells[-1] != start:
                    cells.append(parent[cells[-1]])
                return cells[::-1], cost
            if cost > best.get(node, math.inf):
                continue
            floor, index = node
            steps = [((floor, nxt), step) for nxt, step in self.floors[floor].neighbours[index]]
            steps.extend(self.links.get(node, ()))
            for neighbour, step in steps:
                candidate = cost + step
                if candidate < best.get(neighbour, math.inf) - 1e-9:
                    best[neighbour] = candidate
                    parent[neighbour] = node
                    heapq.heappush(queue, (candidate + heuristic(neighbour), candidate, neighbour))
        if start[0] != goal[0] and not self.links:
            raise RouteError("这张图的跨层楼梯尚未核实，暂时只能规划同层路线")
        raise RouteError("这两个位置之间没有已确认的通路，请调整目标")

    def plan(self, points) -> list[dict]:
        """Segments between consecutive targets; a point marked start begins a new route."""
        if len(points) > MAX_POINTS:
            raise RouteError(f"一张地图最多添加 {MAX_POINTS} 个目标")
        segments = []
        for index in range(1, len(points)):
            if points[index].get("start"):
                continue
            try:
                cells, cost = self.path(self.node(points[index - 1]), self.node(points[index]))
            except RouteError as error:
                raise RouteError(f"第{index}段：{error}") from None
            segments.append(dict(start=index - 1, end=index, cells=cells, cost=cost,
                                 color=points[index].get("color") or DEFAULT_COLOR,
                                 width=points[index].get("width") or "normal"))
        return segments

    def floor_lines(self, segments, floor) -> list[tuple[list[tuple[float, float]], str]]:
        """Polylines on one floor (native pixels), simplified to remove grid zigzags."""
        lines = []
        for segment in segments:
            run = []
            for node in segment["cells"] + [(None, None)]:
                if node[0] == floor:
                    run.append(tuple(self.floors[floor].points[node[1]]))
                    continue
                if len(run) >= 2:
                    lines.append((_simplify_polyline(run), segment["color"]))
                run = []
        return lines

    def floor_line_width_scales(self, segments, floor) -> list[float]:
        """Per-polyline width multiplier matching ``floor_lines(segments, floor)`` order."""
        scales = []
        for segment in segments:
            run = 0
            scale = LINE_WIDTH_SCALES.get(segment.get("width"), 1.0)
            for node in segment["cells"] + [(None, None)]:
                if node[0] == floor:
                    run += 1
                    continue
                if run >= 2:
                    scales.append(scale)
                run = 0
        return scales

    def floor_highlights(self, points, floor) -> list[tuple[list[tuple[float, float]], str]]:
        """Highlighted room contour polygons on ``floor`` as ``([(x, y), ...], color)``."""
        fg = self.floors.get(floor)
        if fg is None:
            return []
        seen = {}
        for point in points:
            if point.get("floor") != floor or point.get("kind") != "room":
                continue
            color = point.get("highlight")
            room = point.get("room")
            if room and _valid_color(color):
                seen[room] = color.upper()
        polygons = []
        for room, color in seen.items():
            poly = fg.room_contour(room)
            if poly is not None:
                polygons.append((poly, color))
        return polygons


def _merge_collinear(points):
    out = [points[0]]
    for current, following in zip(points[1:], points[2:]):
        previous = out[-1]
        cross = (current[0] - previous[0]) * (following[1] - current[1]) - (current[1] - previous[1]) * (following[0] - current[0])
        if abs(cross) > 1e-6:
            out.append(current)
    out.append(points[-1])
    return out


def _rdp(points, epsilon: float):
    if len(points) <= 2:
        return list(points)
    ax, ay = points[0]
    bx, by = points[-1]
    dx, dy = bx - ax, by - ay
    denom = math.hypot(dx, dy)
    best_dist = -1.0
    best_idx = 0
    for i in range(1, len(points) - 1):
        px, py = points[i]
        if denom > 1e-9:
            dist = abs(dy * px - dx * py + bx * ay - by * ax) / denom
        else:
            dist = math.hypot(px - ax, py - ay)
        if dist > best_dist:
            best_dist = dist
            best_idx = i
    if best_dist > epsilon:
        left = _rdp(points[:best_idx + 1], epsilon)
        right = _rdp(points[best_idx:], epsilon)
        return left[:-1] + right
    return [points[0], points[-1]]


def _simplify_polyline(points, tolerance: float = 7.0):
    """Merge collinear segments and smooth tiny grid stair-steps while keeping real corners."""
    merged = _merge_collinear(points)
    if len(merged) <= 2 or tolerance <= 0:
        return merged
    return _rdp(merged, tolerance)


def marker_groups(points, floor, *, per_floor=False) -> list[tuple[float, float, str]]:
    """Numbered pills; repeated visits to one target share a pill ("1/3/5+2")."""
    groups: dict[tuple, list[int]] = {}
    places: dict[tuple, tuple[float, float]] = {}
    selected = [p for p in points if p.get("floor") == floor] if per_floor else points
    for number, point in enumerate(selected, start=1):
        if point.get("floor") != floor:
            continue
        key = ("room", point["room"]) if point.get("kind") == "room" else ("via", round(point["x"]), round(point["y"]))
        groups.setdefault(key, []).append(number)
        places.setdefault(key, (point["x"], point["y"]))
    result = []
    for key, numbers in groups.items():
        label = "/".join(map(str, numbers[:3])) + (f"+{len(numbers) - 3}" if len(numbers) > 3 else "")
        result.append((*places[key], label))
    return result


def insertion_index(points, segments, graph: MapGraph, target) -> int:
    """Old editor rule: a via point joins the segment it was clicked next to."""
    if target.get("kind") != "via" or len(points) < 2 or not segments:
        return len(points)
    best, insert = math.inf, len(points)
    floor = graph.floors.get(target["floor"]) if isinstance(graph.floors, dict) else None
    for segment in segments:
        if "cells" in segment and floor is not None and hasattr(floor, "points"):
            for node_floor, index in segment["cells"]:
                if node_floor != target["floor"]:
                    continue
                px, py = floor.points[index]
                distance = (px - target["x"]) ** 2 + (py - target["y"]) ** 2
                if distance < best:
                    best, insert = distance, segment["end"]
        elif "points" in segment and str(segment.get("floor")) == str(target["floor"]):
            for px, py in segment["points"]:
                distance = (px - target["x"]) ** 2 + (py - target["y"]) ** 2
                if distance < best:
                    best, insert = distance, segment.get("end", len(points))
    return insert


# Rendering --------------------------------------------------------------------
PILL_FILL, PILL_EDGE = (20, 51, 75, 255), (198, 239, 255, 255)


def _font(size):
    for name in ("msyhbd.ttc", "msyh.ttc", "arialbd.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
                 "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


ROUTE_OUTLINE = (15, 27, 40, 255)


def recolor_base_image(
    image: Image.Image,
    room_mask: np.ndarray | None,
    theme_id: str,
    *,
    walkable_mask: np.ndarray | None = None,
    icon_overlay: Image.Image | None = None,
    doors=None,
) -> Image.Image:
    """Overlay crisp room and corridor outlines onto the original base map,
    preserving 100% of original colors/icons and leaving clean openings at real doorways."""
    theme = BASE_THEME_MAP.get(str(theme_id or DEFAULT_THEME))
    if not theme or theme[0] is None or room_mask is None:
        return image
    stroke_rgb = theme[0]
    orig = np.asarray(image.convert("RGBA")).copy()
    h, w = orig.shape[:2]
    orig_alpha = orig[:, :, 3]
    visible = orig_alpha > 16
    if not np.any(visible):
        return image

    rm = room_mask
    if rm.shape[:2] != (h, w):
        rm = cv2.resize(rm, (w, h), interpolation=cv2.INTER_NEAREST)

    if walkable_mask is not None:
        wm = walkable_mask
        if wm.shape[:2] != (h, w):
            wm = cv2.resize(wm, (w, h), interpolation=cv2.INTER_NEAREST)
        base_area = (wm > 0) | visible
    else:
        base_area = visible

    room_area = (rm > 0) & base_area
    thickness = max(3, min(5, int(round(min(h, w) / 340.0))))
    stroke_rgba = (int(stroke_rgb[0]), int(stroke_rgb[1]), int(stroke_rgb[2]), 235)

    # 1. Room interior wall outlines, punched open cleanly at every real doorway.
    room_stroke = np.zeros((h, w, 4), dtype=np.uint8)
    room_u8 = (room_area.astype(np.uint8) * 255)
    room_contours, _ = cv2.findContours(room_u8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if room_contours:
        cv2.drawContours(room_stroke, room_contours, -1, stroke_rgba, thickness=max(2, thickness - 1), lineType=cv2.LINE_AA)
    if doors:
        for item in doors:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            dx, dy = int(round(float(item[0]))), int(round(float(item[1])))
            dr = int(round(float(item[2]))) if len(item) >= 3 else 22
            if dr > 0:
                cv2.circle(room_stroke, (dx, dy), dr, (0, 0, 0, 0), -1)

    # 2. Outer walkable wall silhouettes (always crisp and continuous).
    outer_stroke = np.zeros((h, w, 4), dtype=np.uint8)
    base_u8 = (base_area.astype(np.uint8) * 255)
    base_contours, _ = cv2.findContours(base_u8, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if base_contours:
        cv2.drawContours(outer_stroke, base_contours, -1, stroke_rgba, thickness=thickness, lineType=cv2.LINE_AA)

    combined = Image.alpha_composite(Image.fromarray(orig, "RGBA"), Image.fromarray(room_stroke, "RGBA"))
    return Image.alpha_composite(combined, Image.fromarray(outer_stroke, "RGBA"))


def shared_color_runs(lines):
    """Find exact retraces within one floor, without changing the planned route.

    Use the first visit's direction, so both legs keep their own side even on
    the return trip. A crossing, a shared room or nearby roads are insufficient.
    Each vertex carries a unit normal. Scale it at paint time, after zoom.
    """
    if len(lines) < 2 or len({color.upper() for _, color, _ in lines}) == 1:
        return []
    first, shared = {}, {}
    for i, (points, color, width) in enumerate(lines):
        color = color.upper()
        for j in range(1, len(points)):
            a, b = tuple(points[j - 1]), tuple(points[j])
            if a == b:
                continue
            edge = (a, b) if a < b else (b, a)
            if edge not in first:
                first[edge] = i, j, width
                continue
            row, pos, scale = first[edge]
            origin = row, pos
            prior = lines[row][1].upper()
            if prior == color and origin not in shared:
                first[edge] = row, pos, min(width, scale)
                continue
            colors = shared.setdefault(origin, {prior: scale})
            colors[color] = min(width, colors.get(color, width))

    runs = []
    previous = None
    for (i, j), colors in sorted(shared.items()):
        signature = (tuple(colors), min(colors.values()))
        points = lines[i][0]
        a, b = points[j - 1], points[j]
        dx, dy = b[0] - a[0], b[1] - a[1]
        size = math.hypot(dx, dy)
        nx, ny = -dy / size, dx / size
        continuing = previous == (i, j - 1, signature)
        if continuing:
            vertices = runs[-1]["vertices"]
            # Use the bisector at turns. Keep every strip inside the stroke.
            _, _, px, py = vertices[-1]
            length = math.hypot(px + nx, py + ny)
            if length > 1e-6:
                vertices[-1][2:] = [(px + nx) / length, (py + ny) / length]
            else:
                continuing = False
        if not continuing:
            vertices = [[a[0], a[1], nx, ny]]
            runs.append(dict(colors=list(colors), scale=signature[1], vertices=vertices))
        vertices.append([b[0], b[1], nx, ny])
        previous = i, j, signature
    return runs


def _paint_shared_colors(draw, lines, width):
    for run in shared_color_runs(lines):
        vertices = run["vertices"]
        colors = run["colors"]
        span = width * run["scale"]

        def side(i):
            offset = span * (i / len(colors) - .5)
            return [(x + nx * offset, y + ny * offset) for x, y, nx, ny in vertices]

        previous = side(0)
        for index, color in enumerate(colors, 1):
            following = side(index)
            draw.polygon(previous + following[::-1], fill=(*_rgb(color), 255))
            previous = following


def draw_route(draw: ImageDraw.ImageDraw, transform, lines, markers, *, width: float, pill: float,
               marker_offset=0, marker_bounds=None, width_scales=None, highlights=()):
    """Draw room contour highlights, route lines, and numbered markers."""
    for poly, color in highlights:
        if len(poly) < 3:
            continue
        pts = [transform(p) for p in poly]
        closed = pts + [pts[0]]
        rgb = _rgb(color)
        box_w = max(2, round(width * 1.05))
        draw.line(closed, fill=ROUTE_OUTLINE, width=box_w + max(2, round(width * .55)), joint="curve")
        draw.line(closed, fill=(*rgb, 255), width=box_w, joint="curve")

    drawn = [([transform(p) for p in line], color,
              (width_scales[i] if width_scales and i < len(width_scales) else 1.0))
             for i, (line, color) in enumerate(lines)]
    # Same as the Android route: dark outline under every line first so crossings keep colour.
    for is_outline in (True, False):
        for pts, color, w_scale in drawn:
            seg_w = width * w_scale
            stroke = (seg_w + max(2.0, seg_w * .7)) if is_outline else seg_w
            fill = ROUTE_OUTLINE if is_outline else (*_rgb(color), 255)
            draw.line(pts, fill=fill, width=max(1, round(stroke)), joint="curve")
            r = stroke / 2
            for x, y in (pts[0], pts[-1]):
                draw.ellipse((x - r, y - r, x + r, y + r), fill=fill)
    _paint_shared_colors(draw, drawn, width)
    font = _font(max(10, round(pill * 1.35)))
    for x, y, label in markers:
        cx, cy = transform((x, y))
        cy -= marker_offset
        text = draw.textlength(label, font=font)
        half = max(pill * 1.05, text / 2 + pill * .45)
        if marker_bounds is not None:
            # Keep labels at canvas edges visible after the upward offset.
            canvas_width, canvas_height = marker_bounds
            cx = max(half + 1, min(canvas_width - half - 1, cx))
            cy = max(pill + 1, min(canvas_height - pill - 1, cy))
        draw.rounded_rectangle((cx - half, cy - pill, cx + half, cy + pill), radius=pill, fill=PILL_FILL,
                               outline=(255, 224, 102, 255), width=max(1, round(pill / 8)))
        draw.text((cx, cy), label, fill=(255, 232, 115, 255), font=font, anchor="mm")


def render_game_layer(library: CustomMapLibrary, map_id, floor, points, *, point_numbers=None,
                      theme: str = DEFAULT_THEME) -> np.ndarray:
    """Straight-alpha BGRA on the native canvas: legacy art, entrances, route."""
    asset = library.floor(map_id, floor)
    art = np.asarray(library.image(map_id, floor))
    height, width = asset.native_shape
    warped = cv2.warpAffine(art, asset.to_native[:2], (width, height), flags=cv2.INTER_LINEAR,
                            borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0, 0))
    canvas = Image.fromarray(warped, "RGBA")
    if theme and theme != DEFAULT_THEME and theme in BASE_THEME_MAP:
        graph_for_theme = library.graph(map_id)
        fg = graph_for_theme.floors.get(floor)
        rmask = fg.room_mask_canvas((height, width)) if fg is not None else None
        canvas = recolor_base_image(canvas, rmask, theme)
    scale = float(np.sqrt(abs(np.linalg.det(asset.to_native[:2, :2]))))
    icon = None if library.art_includes_exits else library.exit_icon()
    if icon is not None:
        size = max(20, round(max(asset.image_size) * .025 * scale))
        icon = icon.resize((size, size), Image.Resampling.LANCZOS)
        for _label, x, y in asset.entrances:
            u, v, _ = asset.to_native @ [x, y, 1]
            canvas.alpha_composite(icon, (round(u - size / 2), round(v - size / 2)))
    if points:
        graph = library.graph(map_id)
        try:
            segments = graph.plan(points)
        except RouteError:
            segments = []
        draw = ImageDraw.Draw(canvas)
        # None preserves the Tk renderer contract. Qt explicitly opts in/out;
        # only saved targets are numbered, never the planner's cells.
        markers = marker_groups(points, floor, per_floor=point_numbers is not None) if point_numbers is not False else []
        draw_route(draw, lambda p: p, graph.floor_lines(segments, floor), markers,
                   width=6 * scale, pill=20 * scale,
                   marker_offset=48 * scale if point_numbers is True else 0,
                   marker_bounds=canvas.size if point_numbers is True else None,
                   width_scales=graph.floor_line_width_scales(segments, floor),
                   highlights=graph.floor_highlights(points, floor))
    rgba = np.asarray(canvas)
    bgra = np.ascontiguousarray(rgba[:, :, [2, 1, 0, 3]])
    bgra[bgra[:, :, 3] == 0] = 0
    return bgra


# Galleries --------------------------------------------------------------------
def _clean_points(raw, *, floors=FLOORS, max_points=MAX_POINTS, has_ink=False) -> list[dict]:
    points = []
    for point in raw if isinstance(raw, list) else ():
        if not isinstance(point, dict) or point.get("floor") not in floors:
            continue
        try:
            x, y = float(point["x"]), float(point["y"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        clean = dict(floor=point["floor"], x=x, y=y, kind="room" if point.get("kind") == "room" else "via",
                     room=str(point["room"]) if point.get("kind") == "room" and point.get("room") else None,
                     color=point["color"].upper() if _valid_color(point.get("color")) else DEFAULT_COLOR)
        if point.get("start") is True:
            clean["start"] = True
        if point.get("width") in ("thin", "thick"):
            clean["width"] = point["width"]
        if _valid_color(point.get("highlight")):
            clean["highlight"] = point["highlight"].upper()
        points.append(clean)
    # Do not publish only the surviving part of a saved multi-layer route.
    # Older upper-only galleries keep their existing tolerant reader.
    if isinstance(raw, list) and (len(points) != len(raw) or len(raw) > max_points):
        if has_ink or any(isinstance(p, dict) and str(p.get("floor")).lower() in ("-4", "b4") for p in raw):
            raise RouteError("含 B4 的路线目标无效或过多，请检查图库")
    elif has_ink and raw is not None and not isinstance(raw, list):
        raise RouteError("含 B4 的路线目标格式无效，请检查图库")
    return points[:max_points]


GALLERY_MAX_BYTES = 4 * 1024 * 1024


def encode_gallery(payload):
    """Use the same size limit for on-disk saves, local exports and re-imports."""
    data = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
    if len(data) > GALLERY_MAX_BYTES:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data) > GALLERY_MAX_BYTES:
            raise RouteError("图库 JSON 超过 4 MiB，请减少路线或拆分图库")
    return data


def _clean_gallery(raw, *, scope=None) -> dict | None:
    from fourth_floor_routes import attachment, validate
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
        return None
    maps = {}
    for map_id, route in (raw.get("maps") or {}).items() if isinstance(raw.get("maps"), dict) else ():
        ink = attachment(route) if isinstance(route, dict) else {}
        points = _clean_points(route.get("points") if isinstance(route, dict) else None, has_ink=bool(ink),
                               **(dict(floors=scope.floors, max_points=512 if scope.id == "classic-hard" else 128) if scope else {}))
        if ink:
            validate(scope, str(map_id), ink)
        if points or ink:
            maps[str(map_id)] = dict(points=points, **deepcopy(ink))
    gallery = dict(id=raw["id"], name=str(raw.get("name") or "未命名图库")[:24], maps=maps)
    if raw.get("theme") in BASE_THEME_MAP and raw.get("theme") != DEFAULT_THEME:
        gallery["theme"] = raw["theme"]
    if scope is not None:
        gallery.update(routeCatalogId=scope.id, scenario=scope.scenario, mode=scope.mode)
    if isinstance(raw.get("originWorkId"), str) and raw["originWorkId"]:
        gallery["originWorkId"] = raw["originWorkId"][:64]
    source = raw.get("source")
    if isinstance(source, dict) and isinstance(source.get("workId"), str) and isinstance(source.get("versionId"), str):
        gallery["source"] = {key: source[key] for key in PLAZA_SOURCE_KEYS if type(source.get(key)) in (str, int)}
    return gallery


class GalleryStore:
    """A read-only default gallery plus the player's galleries in one JSON file."""

    def __init__(self, path: Path, default_path: Path = DEFAULT_GALLERY_FILE, *, legacy_path: Path | None = None, scope=None):
        self.scope = scope
        self.path = Path(path)
        self.revision = 0
        self._lock = threading.RLock()
        self.migration_error = ""
        self._legacy_migrations = []
        try:
            default = self._clean_gallery(json.loads(Path(default_path).read_text("utf-8")))
        except (OSError, ValueError):
            default = None
        self.default = default or dict(id=DEFAULT_GALLERY_ID, name="默认路线", maps={})
        self.default["id"] = DEFAULT_GALLERY_ID
        self._galleries: list[dict] = []
        # A file this version cannot read is never overwritten: unreadable
        # content is set aside first, and an unknown schema blocks saving.
        self.load_error = ""
        self._write_blocked = False
        migration_writable = not self.path.exists()
        try:
            raw = json.loads(self.path.read_text("utf-8-sig"))
        except FileNotFoundError:
            raw = None
        except OSError:
            raw = None
            self._write_blocked = True
            self.load_error = "图库文件暂时无法读取，本次不会保存修改；请关闭占用该文件的程序后重启星图。"
        except ValueError:
            raw = None
            self._set_aside("图库文件已损坏")
        if (isinstance(raw, dict) and raw.get("schema") == GALLERY_SCHEMA
                and raw.get("routeCatalogId") == (self.scope.id if self.scope else None)):
            try:
                migrations = raw.get("legacyRouteMigrations")
                legacy = [value for value in (migrations if isinstance(migrations, list) else [])
                          if isinstance(value, str) and len(value) == 64]
                galleries = [gallery for gallery in map(self._clean_gallery, raw.get("galleries") or ())
                             if gallery and gallery["id"] != DEFAULT_GALLERY_ID]
            except RouteError as error:
                # Never rewrite or move a gallery with an unreadable drawing.
                self._write_blocked = True
                self.load_error = f"{error}，原图库已保留，本次不会保存修改。"
            except (TypeError, AttributeError):
                self._set_aside("图库文件内容无效")
            else:
                migration_writable = True
                self._legacy_migrations, self._galleries = legacy, galleries
        elif raw is not None:
            self._write_blocked = True
            self.load_error = "图库文件格式无法识别（可能来自更新的版本），本次不会改写它。"
        if self.scope is not None:
            self.default.update(routeCatalogId=self.scope.id, scenario=self.scope.scenario, mode=self.scope.mode)
            return
        self._migrate_legacy(Path(legacy_path) if legacy_path is not None
                             else self.path.with_name("custom-routes.json"), migration_writable)

    def _clean_gallery(self, raw):
        return _clean_gallery(raw, scope=self.scope)

    def _migrate_legacy(self, source: Path, writable: bool) -> None:
        """Copy legacy native waypoints into per-floor galleries; never move/edit source.

        Separate galleries retain every floor's point budget and do not invent
        cross-floor segments or auto-enable a route under the new planner.
        The source remains the lossless backup (including snap/useInGame).
        """
        try:
            data = source.read_bytes()
        except FileNotFoundError:
            return
        except OSError as error:
            self.migration_error = f"旧路线无法读取：{error}"
            return
        digest = hashlib.sha256(data).hexdigest()
        if digest in self._legacy_migrations:
            return
        if not writable or source.resolve() == self.path.resolve():
            self.migration_error = "图库文件不可迁移；旧路线原文件已保留"
            return
        try:
            raw = json.loads(data.decode("utf-8-sig"))
            if not isinstance(raw, dict) or raw.get("schema") != LEGACY_SCHEMA or not isinstance(raw.get("maps"), dict):
                raise ValueError("旧路线格式无效")
            galleries = {}
            for map_id, floors in raw["maps"].items():
                if not isinstance(floors, dict):
                    raise ValueError("旧路线楼层格式无效")
                for floor, route in floors.items():
                    if floor not in FLOORS or not isinstance(route, dict):
                        raise ValueError("旧路线楼层无效")
                    points = route.get("points", [])
                    if not isinstance(points, list) or len(points) > MAX_POINTS:
                        raise ValueError("旧路线点数或格式无效")
                    converted = []
                    for point in points:
                        if (not isinstance(point, list) or len(point) != 2
                                or any(type(value) not in (int, float) or not math.isfinite(value) for value in point)):
                            raise ValueError("旧路线坐标无效")
                        converted.append(dict(floor=floor, x=point[0], y=point[1], kind="via", room=None,
                                              color=route.get("color") if _valid_color(route.get("color")) else DEFAULT_COLOR))
                    if converted:
                        converted[0]["start"] = True
                        gallery = galleries.setdefault(floor, dict(id=f"legacy-import-{floor}-{digest[:12]}",
                            name=f"旧路线 · {FLOOR_LABELS[floor]}", maps={}))
                        gallery["maps"][str(map_id)] = dict(points=converted)
            additions = list(galleries.values())
            self._galleries.extend(additions)
            self._legacy_migrations.append(digest)
            if not self._save():
                if additions:
                    del self._galleries[-len(additions):]
                self._legacy_migrations.remove(digest)
                raise ValueError("迁移保存失败")
            self.revision += 1
        except (OSError, ValueError, TypeError, OverflowError) as error:
            self.migration_error = f"旧路线迁移失败：{error}；原文件已保留"

    def _set_aside(self, reason: str) -> None:
        backup = None
        try:
            # Reserve a unique name exclusively, including within the same second.
            # replace() may overwrite only this reservation, never an older backup.
            with tempfile.NamedTemporaryFile(
                    prefix=f"{self.path.stem}.unreadable-{time.strftime('%Y%m%d-%H%M%S')}-",
                    suffix=self.path.suffix, dir=self.path.parent, delete=False) as reserved:
                backup = Path(reserved.name)
            os.replace(self.path, backup)
        except OSError:
            if backup is not None:
                try:
                    backup.unlink()
                except OSError:
                    pass
            self._write_blocked = True
            self.load_error = f"{reason}，且无法另存备份，本次不会保存修改。"
            return
        self.load_error = f"{reason}，原文件已另存为 {backup.name}，可以从中找回之前的图库。"

    def _save(self) -> bool:
        if self._write_blocked:
            return False
        payload = dict(schema=GALLERY_SCHEMA, galleries=self._galleries,
                       legacyRouteMigrations=self._legacy_migrations)
        if self.scope is not None:
            payload.update(routeCatalogId=self.scope.id, scenario=self.scope.scenario, mode=self.scope.mode)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            data = encode_gallery(payload)
            with open(temporary, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            return True
        except (OSError, RouteError):
            return False

    def _save_error(self) -> OSError:
        return OSError(self.load_error if self._write_blocked else "图库保存失败，请检查软件目录是否可写。")

    def galleries(self) -> list[tuple[str, str, bool]]:
        with self._lock:
            return [(self.default["id"], self.default["name"], True)] + [(g["id"], g["name"], "source" in g) for g in self._galleries]

    def _find(self, gallery_id) -> dict | None:
        if gallery_id == DEFAULT_GALLERY_ID:
            return self.default
        return next((g for g in self._galleries if g["id"] == gallery_id), None)

    def name(self, gallery_id) -> str | None:
        with self._lock:
            gallery = self._find(gallery_id)
            return gallery["name"] if gallery else None

    def readonly(self, gallery_id) -> bool:
        with self._lock:
            return gallery_id == DEFAULT_GALLERY_ID or "source" in (self._find(gallery_id) or {})

    def source(self, gallery_id) -> dict | None:
        with self._lock:
            source = (self._find(gallery_id) or {}).get("source")
            return dict(source) if source else None

    def plaza_versions(self) -> dict[str, str]:
        with self._lock:
            return {g["source"]["workId"]: g["source"]["versionId"] for g in self._galleries if "source" in g}

    def install_plaza(self, name, maps, source) -> str:
        """Replace a work's version atomically, retaining its active gallery id."""
        gallery = self._clean_gallery(dict(id=uuid.uuid4().hex[:12], name=name, maps=maps, source=source))
        if gallery is None or not gallery["maps"] or "source" not in gallery:
            raise ValueError("路线内容无效")
        with self._lock:
            before = list(self._galleries)
            earlier = next((g for g in before if g.get("source", {}).get("workId") == source["workId"]), None)
            if earlier is not None:
                # A newer version may have been committed while the download ran.
                _check_plaza_replacement(earlier["source"], gallery["source"])
                gallery["id"] = earlier["id"]
                self._galleries[self._galleries.index(earlier)] = gallery
            else:
                self._galleries.append(gallery)
            if not self._save():
                self._galleries = before
                raise self._save_error()
            self.revision += 1
            return gallery["id"]

    def theme(self, gallery_id) -> str:
        with self._lock:
            row = self._find(gallery_id)
            value = row.get("theme") if row else None
            return value if value in BASE_THEME_MAP else DEFAULT_THEME

    def set_theme(self, gallery_id, theme_id: str) -> bool:
        if theme_id not in BASE_THEME_MAP:
            raise RouteError("不支持的底图配色主题")
        with self._lock:
            row = self._find(gallery_id)
            if row is None or self.readonly(gallery_id):
                raise RouteError("默认图库只读，请先复制后再修改底图配色")
            old = row.get("theme")
            if theme_id == DEFAULT_THEME:
                row.pop("theme", None)
            else:
                row["theme"] = theme_id
            if not self._save():
                if old is None:
                    row.pop("theme", None)
                else:
                    row["theme"] = old
                return False
            self.revision += 1
            return True

    def route(self, gallery_id, map_id) -> list[dict]:
        with self._lock:
            gallery = self._find(gallery_id)
            route = (gallery or {}).get("maps", {}).get(str(map_id))
            return [dict(point) for point in route["points"]] if route else []

    def fourth_drawing(self, gallery_id, map_id):
        from fourth_floor_routes import attachment
        with self._lock:
            gallery = self._find(gallery_id) or {}
            return deepcopy(attachment(gallery.get("maps", {}).get(str(map_id), {})))

    def drawn_maps(self, gallery_id) -> set[str]:
        with self._lock:
            return set((self._find(gallery_id) or {}).get("maps", {}))

    def create(self, name, copy_from=None) -> str:
        with self._lock:
            source = self._find(copy_from) if copy_from else None
            gallery = dict(id=uuid.uuid4().hex[:12], name=(str(name).strip() or "我的路线")[:24],
                           maps=json.loads(json.dumps(source["maps"])) if source else {})
            if self.scope is not None:
                gallery.update(routeCatalogId=self.scope.id, scenario=self.scope.scenario, mode=self.scope.mode)
            if source:
                origin = source.get("originWorkId") or source.get("source", {}).get("workId")
                if origin:
                    gallery["originWorkId"] = origin
            self._galleries.append(gallery)
            if not self._save():
                self._galleries.pop()
                raise self._save_error()
            self.revision += 1
            return gallery["id"]

    def rename(self, gallery_id, name) -> bool:
        with self._lock:
            gallery = self._find(gallery_id)
            if gallery is None or self.readonly(gallery_id) or not str(name).strip():
                return False
            previous, gallery["name"] = gallery["name"], str(name).strip()[:24]
            if not self._save():
                gallery["name"] = previous
                return False
            self.revision += 1
            return True

    def delete(self, gallery_id) -> bool:
        with self._lock:
            before = self._galleries
            self._galleries = [g for g in before if g["id"] != gallery_id]
            if len(self._galleries) == len(before):
                return False
            if not self._save():
                self._galleries = before
                return False
            self.revision += 1
            return True

    def set_route(self, gallery_id, map_id, points, *, ink=None) -> bool:
        with self._lock:
            gallery = self._find(gallery_id)
            if gallery is None or self.readonly(gallery_id):
                return False
            from fourth_floor_routes import attachment, validate
            mid = str(map_id)
            old = gallery["maps"].get(mid)
            data = attachment(old or {}) if ink is None else attachment(ink)
            points = _clean_points(points, has_ink=bool(data), **(dict(floors=self.scope.floors,
                max_points=512 if self.scope.id == "classic-hard" else 128) if self.scope else {}))
            if data:
                validate(self.scope, mid, data)
            if points or data:
                gallery["maps"][mid] = dict(points=points, **deepcopy(data))
            else:
                gallery["maps"].pop(mid, None)
            if not self._save():
                if old is None:
                    gallery["maps"].pop(mid, None)
                else:
                    gallery["maps"][mid] = old
                return False
            self.revision += 1
            return True

    def export(self, gallery_id, *, include_source=False) -> dict:
        with self._lock:
            gallery = self._find(gallery_id)
            if gallery is None:
                raise KeyError(gallery_id)
            exported = json.loads(json.dumps(gallery))
            if not include_source:
                if exported.get("source", {}).get("workId"):
                    exported["originWorkId"] = exported["source"]["workId"]
                exported.pop("source", None)
            return dict(schema=GALLERY_SCHEMA, **exported)

    def import_gallery(self, payload) -> str:
        if not isinstance(payload, dict) or payload.get("schema") != GALLERY_SCHEMA:
            raise ValueError("不是星图图库文件")
        if payload.get("routeCatalogId") != (self.scope.id if self.scope else None):
            raise ValueError("图库不属于当前场景或难度")
        if self.scope is not None:
            if (payload.get("scenario"), payload.get("mode")) != (self.scope.scenario, self.scope.mode):
                raise ValueError("图库场景或难度不一致")
            if not isinstance(payload.get("maps"), dict):
                raise ValueError("图库地图格式无效")
            for row in payload["maps"].values():
                points = row.get("points") if isinstance(row, dict) else None
                if (not isinstance(points, list) or len(_clean_points(points, floors=self.scope.floors,
                        max_points=512 if self.scope.id == "classic-hard" else 128)) != len(points)):
                    raise ValueError("图库含有无效或超出当前范围的目标，未导入")
        gallery = self._clean_gallery(dict(payload, id=uuid.uuid4().hex[:12]))
        if gallery is None:
            raise ValueError("图库内容无效")
        source = gallery.pop("source", None)  # Editable personal copy, retaining its origin.
        if source:
            gallery["originWorkId"] = source["workId"]
        with self._lock:
            self._galleries.append(gallery)
            if not self._save():
                self._galleries.pop()
                raise self._save_error()
            self.revision += 1
            return gallery["id"]


def profile_id(gallery_id) -> str:
    return PROFILE_PREFIX + str(gallery_id)


def gallery_of(profile) -> str | None:
    profile = str(profile or "")
    return profile[len(PROFILE_PREFIX):] if profile.startswith(PROFILE_PREFIX) and len(profile) > len(PROFILE_PREFIX) else None
