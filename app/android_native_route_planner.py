"""Run the real Android route graph in native PC coordinates.

The program-owned graph resource is content-locked, with no downloaded artwork.
Only structurally bound floors use it; original PC coordinates and B4 paths remain
native. Unsupported old routes can continue through the existing planner.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

import numpy as np

from android_planner_resource_lock import PLANNER_RESOURCES, MODEL_SHA256, DRAFT_SHA256
from custom_maps import RouteError, DEFAULT_COLOR
from scoped_route_library import ScopedRouteGraph, MODEL_FILE, DRAFT_FILE, JS_FLOORS
from s1_android_route_registration import S1_CURRENT


def resource_root():
    # Frozen resources are immutable; source tests explicitly provide a root.
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))


def s1_floor_registration(library, mid, floor):
    current = S1_CURRENT.get(mid)
    registration = current[1].get(floor) if current else None
    if not registration:
        return None
    grid, android_mask, matrix = registration
    from map_landmarks import bound_entry
    binding = library.landmark_binding(mid, floor)
    bound = bound_entry(mid, floor, binding)
    if not binding or not (binding["maskSha256"] == android_mask or
            bound and bound["androidLayerMaskSha256"] == android_mask):
        return None
    return grid, matrix


class AndroidNativePlanner:
    def __init__(self, graph, root):
        self.native = graph
        self._local = threading.local()
        library, mid = graph.library, graph.map_id
        relative, expected, registrations = PLANNER_RESOURCES[(library.scope.id, mid)]
        blob = (Path(root) / relative).read_bytes()
        if (hashlib.sha256(blob).hexdigest() != expected
                or hashlib.sha256(MODEL_FILE.read_bytes()).hexdigest() != MODEL_SHA256
                or hashlib.sha256(DRAFT_FILE.read_bytes()).hexdigest() != DRAFT_SHA256):
            raise RouteError("安卓路线规划资源校验失败")
        doc = json.loads(gzip.decompress(blob))
        template = doc["template"]
        self.matrix, self.inverse = {}, {}
        for row in template["floors"]:
            fid = next((f for f, js in JS_FLOORS.items() if js == row["id"]), None)
            if fid not in graph.floors:
                continue
            if library.scope.season == "s1":
                registration = s1_floor_registration(library, mid, fid)
                if registration is None:
                    continue
                grid, matrix = registration
                if grid[2:] != (row["width"], row["height"]):
                    continue
            else:
                binding = library.landmark_binding(mid, fid)
                reg = registrations.get(fid)
                if (not binding or not reg or binding["maskSha256"] != reg[0]
                        or (binding["width"], binding["height"]) != reg[1]):
                    continue
                matrix = reg[2]
            mat = np.array([matrix[:3], matrix[3:], [0, 0, 1]], dtype=float)
            self.matrix[fid] = mat
            self.inverse[fid] = np.linalg.inv(mat)
        # Every floor that might be traversed by the Android model has to be
        # verified. Do not use hidden/unbound intermediate stairs.
        if len(self.matrix) != len(template["floors"]):
            raise RouteError("安卓路线楼层结构绑定不完整")
        android_mid = template.get("mapId") or template.get("builtInMapId") or mid
        scoped = SimpleNamespace(scope=library.scope, max_points=library.max_points,
                                 _templates={android_mid: template})
        self.android = ScopedRouteGraph(scoped, android_mid, navigation_loader=doc["navigation"].__getitem__)

    @staticmethod
    def transform(matrix, x, y):
        a, b, _ = matrix @ [float(x), float(y), 1.]
        return float(a), float(b)

    def to_native(self, point):
        result = dict(point)
        x, y = self.transform(self.matrix[result["floor"]], result["x"], result["y"])
        w, h = self.native.floors[result["floor"]].image_size
        if not (0 <= x < w and 0 <= y < h):
            raise RouteError("安卓路线点超出当前底图")
        result.update(x=round(x, 2), y=round(y, 2))
        return result

    def pick(self, floor, x, y, *, pixels_per_native_unit=None):
        scale = pixels_per_native_unit * math.sqrt(abs(np.linalg.det(self.matrix[floor]))) if pixels_per_native_unit else None
        point = self.android.pick(floor, *self.transform(self.inverse[floor], x, y), pixels_per_unit=scale)
        if point is None:
            raise RouteError("请点击房间内部或可走的道路")
        return self.to_native(point)

    def point(self, point):
        """Recover a cell from the native-coordinate save without changing it."""
        fid = point.get("floor")
        if fid not in self.inverse:
            return None
        x, y = self.transform(self.inverse[fid], point["x"], point["y"])
        raw = self.android.raw[JS_FLOORS[fid]]
        if not (math.isfinite(x) and math.isfinite(y) and 0 <= x < raw["width"] and 0 <= y < raw["height"]):
            return None
        cell = int(y // raw["step"]) * raw["cols"] + int(x // raw["step"])
        if not self.android._edges[JS_FLOORS[fid]][cell]:
            return None
        result = dict(point)
        anchor = next((r for r in raw["rooms"] if r["cell"] == cell), None)
        result.update(x=x, y=y, kind="room" if point.get("kind") == "room" and anchor else "via",
                      room=str(anchor["id"]) if point.get("kind") == "room" and anchor else None)
        return result

    def matches_document(self, plan):
        template = self.android.template
        if (plan.get("templateId") != template["id"]
                or plan.get("navigationSignature") != template["navigationSignature"]):
            return False
        if template.get("floorAssociationSignature"):
            return plan.get("floorAssociationSignature") == template["floorAssociationSignature"]
        return True

    def decode_document(self, points, color):
        decoded = self.android.decode_points(points, color)
        # Validate roads and room anchors, not just the cell's numeric range.
        self.android.encode_points(decoded)
        result = []
        for source, point in zip(points, decoded):
            value = self.to_native(point)
            if source.get("width") in ("thin", "thick"):
                value["width"] = source["width"]
            if source.get("highlight"):
                value["highlight"] = source["highlight"]
            result.append(value)
        return result

    def document(self, points):
        converted = [self.point(p) for p in points]
        if not converted or not all(converted):
            return None
        return self.android.document(converted)

    @property
    def gaps(self):
        return getattr(self._local, "gaps", [])

    def native_segments(self, lines, index=0):
        output = []
        # The display transform can stretch axes differently on each floor.
        # Measure before projecting, using the same fixed span as the editor.
        edge = max(max(nav["width"], nav["height"]) for nav in self.android.raw.values())
        for line in lines:
            visits = iter(line.get("displayRuns", ()))
            current, run, previous, pixels = None, [], None, 0.0
            for fid, cell in line["cells"] + [(None, None)]:
                if fid != current:
                    if run:
                        output.append(dict(floor=current, color=line["color"], width=line["width"],
                                           points=run, end=line["end"] + index,
                                           sourcePixels=pixels, sourceLongEdge=edge))
                        cells = next(visits, None)
                        if cells:
                            coords = self.android.floors[current].points
                            output[-1]["displayPoints"] = [
                                self.transform(self.matrix[current], *coords[c]) for c in cells
                            ]
                    current, run, previous, pixels = fid, [], None, 0.0
                if fid is not None:
                    xy = self.android.floors[fid].points[cell]
                    if previous is not None:
                        pixels += math.dist(previous, xy)
                    previous = xy
                    run.append(self.transform(self.matrix[fid], *xy))
        return output

    def plan(self, points):
        converted = [self.point(p) for p in points]
        # Split into upper runs. The fourth floor has a separate graph and display protocol.
        output, index = [], 0
        self._local.gaps = []
        while index < len(points):
            if converted[index] is None:
                index += 1
                continue
            end = index + 1
            while end < len(points) and converted[end] is not None:
                end += 1
            lines, gaps = self.android.draft_plan(converted[index:end])
            self.gaps.extend((idx + index, error) for idx, error in gaps)
            output.extend(self.native_segments(lines, index))
            index = end
        for idx in range(1, len(points)):
            if converted[idx-1] is not None and converted[idx] is not None:
                continue
            if points[idx].get("start", points[idx].get("newStart", False)):
                continue
            try:
                a, b = points[idx-1:idx+1]
                if (a["floor"] != b["floor"] and "-4" in (a["floor"], b["floor"])
                        and self.native.fourth()):
                    legs = self.native.fourth().cross(self, a, b)
                else:
                    legs = self.native._plan_native([a, b])
                if not legs:
                    self.gaps.append((idx, "这一段没有已确认的通路"))
                for segment in legs:
                    output.append(dict(segment, end=idx))
            except RouteError as error:
                self.gaps.append((idx, str(error)))
        self.gaps.sort()
        return sorted(output, key=lambda seg: seg["end"])
