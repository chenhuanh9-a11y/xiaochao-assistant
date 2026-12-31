"""Editor-only navigation on a separately registered fourth-floor grid."""
from collections import OrderedDict
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import threading
from types import SimpleNamespace

from android_planner_resource_lock import MODEL_SHA256
from custom_maps import DEFAULT_COLOR, RouteError
from fourth_floor_routes import matches
from s1_fourth_registration import FOURTH
from scoped_route_library import MODEL_FILE, ScopedRouteGraph


@lru_cache(maxsize=3)
def _resource(root, mid):
    size, signature, image, _, name, digest = FOURTH[mid]
    payload = (Path(root) / name).read_bytes()
    if hashlib.sha256(payload).hexdigest() != digest:
        raise RouteError("B4 导航资源校验失败")
    data = json.loads(payload)
    raw = data["grid"]
    if (raw["source"]["registeredMapId"] != mid or raw["signature"] != signature
            or raw["sha"] != image or (raw["width"], raw["height"]) != size):
        raise RouteError("B4 导航与当前地图不匹配")
    return data


def cart_landmark(mid, root=None):
    """A marker only. Its display coordinate never becomes a route target."""
    if mid not in FOURTH:
        return None
    from android_native_route_planner import resource_root
    try:
        cart = _resource(root or resource_root(), mid)["cart"]
    except (OSError, ValueError):
        return None
    if not cart:
        return None
    (w, h), _, _, mask, *_ = FOURTH[mid]
    return dict(width=w, height=h, maskSha256=mask,
                items=[dict(kind="room", label="矿车", x=cart["x"], y=cart["y"])])


class FourthPlanner:
    @classmethod
    def open(cls, library, mid):
        from android_native_route_planner import resource_root
        if not matches(library, mid):
            return None
        try:
            data = _resource(library.planner_resource_root or resource_root(), mid)
            if hashlib.sha256(MODEL_FILE.read_bytes()).hexdigest() == MODEL_SHA256:
                return cls(library, mid, data)
        except (OSError, ValueError):
            pass  # Unbound old clients retain their native editor.
        return None

    def __init__(self, library, mid, data):
        self.cart = data["cart"]
        self.stairs = data["stairs"]
        self.doors = data["doors"]
        self.rooms = {r for door in self.doors for r in door[:2]}
        self._legs = OrderedDict()
        self._lock = threading.Lock()
        grid = data["grid"]
        self.width, self.height = grid["width"], grid["height"]
        floor = dict(id="b4", navigation="grid", width=self.width, height=self.height)
        model = SimpleNamespace(_templates={mid: dict(floors=[floor])}, scope=library.scope)
        self.graph = ScopedRouteGraph(model, mid, navigation_loader=lambda _: grid)

    def _cell(self, xy):
        x, y = xy
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise RouteError("B4 目标超出地图")
        return int(y // 4) * (self.width // 4) + int(x // 4)

    def pick(self, x, y, *, room=None):
        original = self._cell((x, y))
        result = self.graph._execute("""(function() {
            var nav=floors.b4, p=model.pointAt(nav,"b4",x,y);
            if (!p || !nav.labels[original] || nav.labels[original] !== nav.labels[p.cell]) return null;
            return [nav.labels[p.cell]-1, p.cell];
        })()""", original=original, x=x, y=y)
        if not result or result[0] not in self.rooms or (room is not None and result[0] != room):
            raise RouteError("请点击 B4 房间内部或可走的道路")
        px, py = self.graph.floors["-4"].points[result[1]]
        return dict(floor="-4", kind="via", room=None, x=px, y=py)

    def ports(self, planner, leaving):
        """Require both registrations, including direction. Do not snap to a nearby room."""
        links = set()
        for stair in planner.native.stairs:
            a, b = stair["from"], stair["to"]
            if a["floor"] == "-3":
                a, b = b, a
            if a["floor"] != "-4" or b["floor"] != "-3":
                continue
            if stair.get("bidirectional", True) or (stair["from"] is a) == leaving:
                links.add(((a["x"], a["y"]), (b["x"], b["y"])))
        for lower, upper, cell in self.stairs:
            if (tuple(lower), tuple(upper)) in links:
                landing = dict(floor="-3", kind="via", x=upper[0], y=upper[1], room=None)
                if planner.point(landing):
                    yield self.graph.floors["-4"].points[cell], landing

    def cross(self, planner, a, b):
        """Only splice complete legs. No straight line over a missing stair or wall."""
        leaving = a["floor"] == "-4"
        low, high = (a, b) if leaving else (b, a)
        origin = low["x"], low["y"]
        style = dict(color=b.get("color") or DEFAULT_COLOR, width=b.get("width") or "normal")

        def estimate(port):
            pos, top = port
            return math.dist(origin, pos) + math.hypot(top["x"] - high["x"], top["y"] - high["y"])

        for pos, top in sorted(self.ports(planner, leaving), key=estimate):
            try:
                landing = dict(top, **style)
                pair = [landing, high] if leaving else [high, landing]
                converted = [planner.point(p) for p in pair]
                if not all(converted):
                    continue
                # A new-start flag on the first point of the leg cannot split this leg.
                lines, gaps = planner.android.draft_plan(converted)
                if gaps or not lines:
                    continue
                upper = planner.native_segments(lines)
                route = (pos,) if self._cell(origin) == self._cell(pos) else (
                    self.leg(origin, pos) if leaving else self.leg(pos, origin))
                lower = [dict(floor="-4", points=route, landing=landing, **style)]
                return lower + upper if leaving else upper + lower
            except RouteError:
                continue
        raise RouteError("两层之间没有可用的楼梯通路，请调整位置或分段")

    def leg(self, start, end):
        """Keep directed paths. A wall crossing requires the matching source door."""
        key = (self._cell(start), self._cell(end))
        with self._lock:
            if key in self._legs:
                self._legs.move_to_end(key)
                return self._legs[key]
        result = self.graph._execute("""(function(){
            var nav=floors.b4;
            function endpoint(i) {
                if (!nav.edges[i] || !nav.labels[i]) throw Error("B4 目标不在通路内");
                return {floor:"b4",cell:i};
            }
            var cells=model.findPath(floors,[],endpoint(a),endpoint(b)).cells.map(function(p){return p.cell;});
            for (var i=1;i<cells.length;i++) {
                var u=nav.labels[cells[i-1]]-1, v=nav.labels[cells[i]]-1;
                if (u===v) continue;
                var p=model.location(nav,cells[i]);
                if (!doors.some(function(d) {
                    return ((d[0]===u && d[1]===v) || (d[0]===v && d[1]===u)) &&
                         Math.hypot(d[2]-p.x,d[3]-p.y)<=20;
                })) throw Error("B4 缺少对应的门");
            }
            return model.straightPath(nav,cells);
        })()""", a=key[0], b=key[1], doors=self.doors)
        path = tuple(self.graph.floors["-4"].points[i] for i in result)
        if len(path) < 2:
            raise RouteError("B4 目标重合，请重新选择")
        with self._lock:
            self._legs[key] = path
            while len(self._legs) > 64:
                self._legs.popitem(last=False)
        return path
