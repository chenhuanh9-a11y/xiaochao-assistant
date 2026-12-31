"""Schema-4 fourth-floor ink is a display layer, never a waypoint or identity vote."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re

from custom_maps import DEFAULT_COLOR, RouteError, _valid_color
from s1_fourth_registration import FOURTH

FIELDS = {"mapId", "floor", "signature", "width", "height", "strokes"}
LIMIT = 512 * 1024


def attachment(row):
    return {k: row[k] for k in ("b4Drawing", "b4StrokeColors") if k in row}


def validate(scope, mid, data):
    """Validate the wire format even for saved drawings on no-longer-active maps."""
    drawing = data.get("b4Drawing")
    if (getattr(scope, "id", None) != "season-s1-nightmare"
            or not isinstance(drawing, dict) or drawing.keys() != FIELDS
            or drawing["mapId"] != mid or drawing["floor"] != "b4"
            or not isinstance(drawing["signature"], str)
            or not re.fullmatch("[0-9a-f]{64}", drawing["signature"])):
        raise RouteError("B4 路线与地图不符")
    size = drawing["width"], drawing["height"]
    strokes = drawing["strokes"]
    if (not all(type(n) is int and 1 <= n <= 8192 for n in size)
            or not isinstance(strokes, list) or not 1 <= len(strokes) <= 100):
        raise RouteError("B4 路线尺寸或笔数无效")
    count = 0
    for stroke in strokes:
        if not isinstance(stroke, list) or not 2 <= len(stroke) <= 1024:
            raise RouteError("B4 每段需要 2 到 1024 个点")
        count += len(stroke)
        if count > 40000:
            raise RouteError("B4 路线过长，请减少笔画")
        for pair in stroke:
            if (not isinstance(pair, list) or len(pair) != 2
                    or any(type(v) is not int or not 0 <= v < n for v, n in zip(pair, size))):
                raise RouteError("B4 路线坐标无效")
    if "b4StrokeColors" in data:
        colors = data["b4StrokeColors"]
        if not isinstance(colors, list) or len(colors) != len(strokes) or not all(map(_valid_color, colors)):
            raise RouteError("B4 颜色与路线段不符")


def matches(library, mid, drawing=None):
    """Require the registered artwork *and* mask. Never infer a plane from size alone."""
    binding = FOURTH.get(mid)
    if (not binding or library.scope.id != "season-s1-nightmare"
            or not hasattr(library, "map_floors") or "-4" not in library.map_floors(mid)):
        return False
    size, signature, art, mask, _, _ = binding
    if drawing is not None and (drawing["signature"] != signature
                                or (drawing["width"], drawing["height"]) != size):
        return False
    actual = library.landmark_binding(mid, "-4")
    if not actual or actual["maskSha256"] != mask or (actual["width"], actual["height"]) != size:
        return False
    try:
        return hashlib.sha256(library.floor(mid, "-4").image_path.read_bytes()).hexdigest() == art
    except OSError:
        return False


def check_local_gallery(library, payload):
    """Raw JSON copies bypass the package converter. Check their display plane too."""
    maps = payload.get("maps") if isinstance(payload, dict) else None
    if not isinstance(maps, dict):
        return  # GalleryStore checks the surrounding document.
    for mid, row in maps.items():
        ink = attachment(row) if isinstance(row, dict) else {}
        if ink:
            validate(getattr(library, "scope", None), mid, ink)
            if not matches(library, mid, ink["b4Drawing"]):
                raise RouteError("B4 路线与当前结构底图不匹配，未导入")


def import_attachment(library, mid, entry, schema):
    data = attachment(entry)
    if not data:
        return {}
    plan = entry["routePlan"]
    if (type(schema) is not int or schema != 4 or entry.get("mapEntryId") != f"s1-map-{mid}"
            or plan.get("sourceMapId") != mid or plan.get("templateId") != f"season-s1-{mid}"
            or type(plan.get("version")) is not int or plan["version"] != 2
            or type(plan.get("navigationVersion")) is not int or plan["navigationVersion"] != 1
            or (plan.get("scenario"), plan.get("difficulty")) != (library.scope.scenario, library.scope.mode)
            or (plan.get("points") == [] and plan.get("segments") != [])):
        raise RouteError("B4 路线所属地图或上层方案无效")
    validate(library.scope, mid, data)
    return deepcopy(data)


def display_segments(library, mid, data):
    """Original native polylines only. Never re-plan, project or connect separate strokes."""
    if not data:
        return []
    validate(library.scope, mid, data)
    drawing = data["b4Drawing"]
    if not matches(library, mid, drawing):
        raise RouteError("B4 底图已变化，未显示原路线")
    colors = data.get("b4StrokeColors")
    return [dict(floor="-4", points=stroke, end=-1, color=colors[i] if colors else DEFAULT_COLOR)
            for i, stroke in enumerate(drawing["strokes"])]


def check_shared_size(maps):
    ink = [attachment(row) for row in maps if isinstance(row, dict) and "b4Drawing" in row]
    if ink and len(json.dumps(ink, separators=(",", ":")).encode()) > LIMIT:
        raise RouteError("B4 路线超过 512 KiB，请减少笔画")


def has_fourth(row):
    return bool(attachment(row)) or any(p.get("floor") == "-4" for p in row.get("points", ()))


def publication_rows(rows, include):
    """Build a copy for this request only. Removed visits must break adjacent upper legs."""
    output = {}
    for mid, row in rows.items():
        if not has_fourth(row):
            output[mid] = row
            continue
        if include and mid in FOURTH:
            output[mid] = row
            continue
        points, interrupted = [], False
        for p in row.get("points", ()):
            if p["floor"] == "-4":
                interrupted = True
                continue
            points.append(dict(p, start=True) if interrupted and points else p)
            interrupted = False
        if points:
            output[mid] = dict(points=points)
    return output


def _split_visits(graph, points):
    """Project local grid visits into separate polylines and keep each real B3 landing."""
    spans = graph.plan(points)
    if graph.plan_warning:
        raise RouteError(graph.plan_warning)
    strokes, colors, landings, represented = [], [], {}, set()
    for span in spans:
        if span["floor"] != "-4":
            continue
        i = span["end"]
        if "landing" in span:
            landings[i] = span["landing"]
        path = [[round(x), round(y)] for x, y in span["points"]]
        if len(path) >= 2:
            strokes.append(path)
            colors.append(span["color"])
            represented.update((i - 1, i))
    upper = []
    for i, point in enumerate(points):
        if point["floor"] == "-4":
            if i not in represented:
                raise RouteError("B4 有单独的目标，无法导出为画线。请补全路线或导出 JSON 保留目标")
            if i in landings:
                upper.append(landings[i])
        else:
            if i in landings:
                upper.append(dict(landings[i], start=True))
            upper.append(point)
    return upper, strokes, colors


def package_entry(library, mid, row):
    """A schema-4 reader must never receive B4 cells in an upper-floor document."""
    from s1_android_route_registration import S1_CURRENT
    ink = deepcopy(attachment(row))
    if ink:
        validate(library.scope, mid, ink)
    if not matches(library, mid, ink.get("b4Drawing")):
        raise RouteError("B4 底图不匹配，请检查结构包或导出 JSON 保留原路线")
    upper = row.get("points", [])
    graph = library.graph(mid)
    if any(p["floor"] == "-4" for p in upper):
        if not graph.fourth() or not graph._verified_android_planner():
            raise RouteError("B4 导航资料不完整，请导出 JSON 保留原目标")
        upper, strokes, colors = _split_visits(graph, upper)
        (w, h), signature, *_ = FOURTH[mid]
        drawing = ink.setdefault("b4Drawing", dict(mapId=mid, floor="b4", signature=signature,
                                                    width=w, height=h, strokes=[]))
        palette = ink.setdefault("b4StrokeColors", [DEFAULT_COLOR] * len(drawing["strokes"]))
        drawing["strokes"].extend(strokes)
        palette.extend(colors)
        validate(library.scope, mid, ink)
    navigation, association = S1_CURRENT[mid][0]
    if upper:
        plan = graph.document(upper)
        if (plan.get("navigationSignature"), plan.get("floorAssociationSignature")) != (navigation, association):
            raise RouteError("上层路线与当前导航不符，请导出 JSON 保留原目标")
    else:
        plan = dict(version=2, navigationVersion=1, templateId=f"season-s1-{mid}", sourceMapId=mid,
                    scenario=library.scope.scenario, difficulty=library.scope.mode,
                    navigationSignature=navigation, floorAssociationSignature=association,
                    editorFloor="b1", lineColor="#63CAFF", points=[], segments=[])
    return dict(mapEntryId=f"s1-map-{mid}", displayName=library.name(mid),
                defaultFloor=plan["points"][0]["floor"] if upper else "b1", floors=[], routePlan=plan, **ink)
