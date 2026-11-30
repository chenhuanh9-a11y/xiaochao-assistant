"""Export true game room polygons from source map configs & floor geometry.

Reads a season's source directory (``source/map-configs.json`` + per-map
``maps/<mode>/<mapId>/<floor>/geometry.json`` & ``structure.png``) and extracts
exact walkable room polygons for every non-corridor room (``room_type != 0``).

Output schema: ``xingtu-room-polygons-v1`` (optionally gzip-compressed).
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
from pathlib import Path
import zipfile

import cv2
import numpy as np
from PIL import Image


SCHEMA = "xingtu-room-polygons-v1"


def _rotate_xz(vx: int, vz: int, steps: int) -> tuple[int, int]:
    """Rotate local voxel offset (vx, vz) by ``steps * 90`` degrees around Y."""
    s = int(steps) % 4
    if s == 0:
        return vx, vz
    if s == 1:
        return vz, -vx
    if s == 2:
        return -vx, -vz
    return -vz, vx


def _voxel_mask_for_placement(
    placement: dict,
    layout_entry: list | None,
    rdef: dict,
    geo: dict,
    structure_mask: np.ndarray,
) -> np.ndarray:
    """Build a uint8 binary mask (255 inside room) on the floor image canvas."""
    h, w = structure_mask.shape[:2]
    b = geo["boundsNativeArt"]
    scale = float(geo["pixelsPerVoxel"]) / float(geo["nativeArtPixelsPerVoxel"])

    # Placement bounding box in floor image pixel coordinates.
    px0 = max(0, int(round((placement["x"] - b["minX"]) * scale)))
    py0 = max(0, int(round((placement["y"] - b["minY"]) * scale)))
    px1 = min(w, int(round((placement["x"] + placement["W"] - b["minX"]) * scale)))
    py1 = min(h, int(round((placement["y"] + placement["H"] - b["minY"]) * scale)))
    if px1 <= px0 or py1 <= py0:
        return np.zeros((h, w), dtype=np.uint8)

    roi_mask = np.zeros((h, w), dtype=np.uint8)
    # Try exact per-voxel footprint first so L-shaped / concave rooms never bleed into neighbors.
    voxels = rdef.get("room_voxels") or ()
    used_voxels = False
    if layout_entry and len(layout_entry) >= 3 and voxels:
        ppv = float(geo["pixelsPerVoxel"])
        M = geo.get("imageToMapPlaneXZ")
        source_height = geo.get("sourceHeight")
        origin = layout_entry[1]
        steps = int(layout_entry[2])
        if isinstance(M, list) and len(M) >= 2 and isinstance(origin, list) and len(origin) == 3:
            ox, oy, oz = int(origin[0]), int(origin[1]), int(origin[2])
            mx = float(M[0][2])
            mz = float(M[1][2])
            # Determine which rotation convention aligns with placement rect (px0..px1, py0..py1).
            best_boxes = []
            best_iou = -1.0
            for sign in (1, -1):
                boxes = []
                for lv in voxels:
                    rx, rz = _rotate_xz(int(lv[0]), int(lv[2]), steps * sign)
                    wy = oy + int(lv[1])
                    if source_height is not None and wy != int(source_height):
                        continue
                    wx = ox + rx
                    wz = oz + rz
                    # World voxel [wx, wx+1] x [wz, wz+1] -> image px
                    vx0 = int(round(wx * ppv - mx))
                    vx1 = int(round((wx + 1) * ppv - mx))
                    vy0 = int(round(mz - (wz + 1) * ppv))
                    vy1 = int(round(mz - wz * ppv))
                    if vx0 > vx1:
                        vx0, vx1 = vx1, vx0
                    if vy0 > vy1:
                        vy0, vy1 = vy1, vy0
                    boxes.append((max(0, vx0), max(0, vy0), min(w, vx1), min(h, vy1)))
                if not boxes:
                    continue
                bx0 = min(t[0] for t in boxes)
                by0 = min(t[1] for t in boxes)
                bx1 = max(t[2] for t in boxes)
                by1 = max(t[3] for t in boxes)
                ix0, iy0 = max(bx0, px0), max(by0, py0)
                ix1, iy1 = min(bx1, px1), min(by1, py1)
                inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
                union = max(1, (bx1 - bx0) * (by1 - by0) + (px1 - px0) * (py1 - py0) - inter)
                iou = inter / float(union)
                if iou > best_iou:
                    best_iou = iou
                    best_boxes = boxes
            if best_iou >= 0.85 and best_boxes:
                for vx0, vy0, vx1, vy1 in best_boxes:
                    roi_mask[vy0:vy1, vx0:vx1] = 255
                used_voxels = True

    if not used_voxels:
        roi_mask[py0:py1, px0:px1] = 255

    # Intersect with actual walkable structure mask so polygons hug real walls.
    return cv2.bitwise_and(roi_mask, structure_mask)


def _extract_floor_rooms(
    floor_dir: Path,
    layout_rooms: list | None,
    room_defs: dict,
) -> dict | None:
    geo_path = floor_dir / "geometry.json"
    struct_path = floor_dir / "structure.png"
    if not geo_path.is_file() or not struct_path.is_file():
        return None
    geo = json.loads(geo_path.read_text(encoding="utf-8"))
    structure_mask = (np.asarray(Image.open(struct_path).convert("L")) > 127).astype(np.uint8) * 255
    h, w = structure_mask.shape[:2]

    rooms = []
    for p in geo.get("placements", ()):
        cfg_id = str(p.get("roomConfigId", ""))
        rdef = room_defs.get(cfg_id)
        if not isinstance(rdef, dict):
            continue
        room_type = int(rdef.get("room_type", 0))
        # room_type == 0 are corridors; skip them so only real rooms are highlighted/recolored.
        if room_type == 0:
            continue
        ridx = int(p.get("roomIndex", len(rooms)))
        layout_entry = (
            layout_rooms[ridx]
            if isinstance(layout_rooms, list) and 0 <= ridx < len(layout_rooms)
            else None
        )
        rmask = _voxel_mask_for_placement(p, layout_entry, rdef, geo, structure_mask)
        # Clean tiny 1-2px door-lip slivers while keeping room footprint intact.
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        cleaned = cv2.morphologyEx(rmask, cv2.MORPH_OPEN, kernel)
        contours, _ = cv2.findContours(cleaned, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            contours, _ = cv2.findContours(rmask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            continue
        largest = max(contours, key=cv2.contourArea)
        area = float(cv2.contourArea(largest))
        if area < 400.0:
            continue
        peri = cv2.arcLength(largest, True)
        approx = cv2.approxPolyDP(largest, max(2.0, 0.008 * peri), True)
        poly = [[int(pt[0][0]), int(pt[0][1])] for pt in approx]
        if len(poly) < 3:
            continue
        moments = cv2.moments(largest)
        if moments["m00"] > 0:
            cx = int(round(moments["m10"] / moments["m00"]))
            cy = int(round(moments["m01"] / moments["m00"]))
        else:
            xs = [pt[0] for pt in poly]
            ys = [pt[1] for pt in poly]
            cx = int(round(sum(xs) / len(xs)))
            cy = int(round(sum(ys) / len(ys)))
        rooms.append(
            dict(
                id=f"r-{ridx}",
                roomConfigId=int(cfg_id) if cfg_id.isdigit() else cfg_id,
                roomType=room_type,
                name=str(rdef.get("annotation") or ""),
                center=[cx, cy],
                polygon=poly,
            )
        )
    # Extract true doorway centers on this floor so room outlines leave clean openings at doors.
    doors = []
    for d in geo.get("doors", ()):
        center = d.get("center")
        if isinstance(center, (list, tuple)) and len(center) >= 2:
            doors.append([int(round(float(center[0]))), int(round(float(center[1]))), 22])
    return dict(
        floor=str(geo.get("gameFloor", "")),
        width=int(w),
        height=int(h),
        rooms=rooms,
        doors=doors,
    )


def build_season_room_polygons(source_root: Path, *, season: str = "s1", modes=("nightmare", "difficult")) -> dict:
    cfg = json.loads((source_root / "source" / "map-configs.json").read_text(encoding="utf-8"))
    layouts = cfg.get("layouts", {})
    room_defs = cfg.get("roomDefinitions", {})
    seasons_out: dict[str, dict] = {season: {}}

    for mode in modes:
        mode_dir = source_root / "maps" / mode
        if not mode_dir.is_dir():
            continue
        mode_maps: dict[str, dict] = {}
        for map_dir in sorted(mode_dir.iterdir()):
            if not map_dir.is_dir():
                continue
            mid = map_dir.name
            layout_rooms = (layouts.get(mid) or {}).get("room_data")
            floors_out: dict[str, dict] = {}
            for floor_dir in sorted(map_dir.iterdir()):
                if not floor_dir.is_dir():
                    continue
                floor_data = _extract_floor_rooms(floor_dir, layout_rooms, room_defs)
                if floor_data and floor_data["floor"]:
                    floors_out[floor_data["floor"]] = dict(
                        width=floor_data["width"],
                        height=floor_data["height"],
                        rooms=floor_data["rooms"],
                        doors=floor_data.get("doors", []),
                    )
            if floors_out:
                mode_maps[mid] = floors_out
        seasons_out[season][mode] = mode_maps

    return dict(
        schema=SCHEMA,
        sourceVersion=str(cfg.get("sourceVersion") or ""),
        seasons=seasons_out,
    )


def build_s0_nightmare_room_polygons(custom_maps_root: Path) -> dict[str, dict]:
    """Export true room polygons for S0 nightmare from custom-maps topology."""
    import sys
    app_dir = str(Path(__file__).resolve().parents[1] / "app")
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    from custom_maps import CustomMapLibrary

    lib = CustomMapLibrary(custom_maps_root)
    if not lib.available:
        return {}
    maps_out: dict[str, dict] = {}
    for mid, _name in lib.maps():
        graph = lib.graph(mid)
        floors_out: dict[str, dict] = {}
        for fid, fg in graph.floors.items():
            asset = lib.floor(mid, fid)
            nh, nw = int(asset.native_shape[0]), int(asset.native_shape[1])
            rooms = []
            for room_id, is_room in fg.is_room.items():
                if not is_room:
                    continue
                poly = fg.room_contour(room_id, pad=16.0)
                if not poly or len(poly) < 3:
                    continue
                anchor_idx = fg.room_anchor.get(room_id)
                if anchor_idx is not None:
                    cx, cy = float(fg.points[anchor_idx][0]), float(fg.points[anchor_idx][1])
                else:
                    cx = sum(p[0] for p in poly) / len(poly)
                    cy = sum(p[1] for p in poly) / len(poly)
                rooms.append(
                    dict(
                        id=str(room_id),
                        roomType=3,
                        name="",
                        center=[int(round(cx)), int(round(cy))],
                        polygon=[[int(round(p[0])), int(round(p[1]))] for p in poly],
                    )
                )
            if rooms:
                floors_out[str(fid)] = dict(width=nw, height=nh, rooms=rooms)
        if floors_out:
            maps_out[str(mid)] = floors_out
    return maps_out


def export_s1_icon_overlays(source_root: Path, output_zip: Path, *, season: str = "s1", modes=("nightmare", "difficult")) -> int:
    """Extract lossless transparent PNG icon layers (rendered.png - rendered-clean.png)."""
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        for mode in modes:
            mode_dir = source_root / "maps" / mode
            if not mode_dir.is_dir():
                continue
            for map_dir in sorted(mode_dir.iterdir()):
                if not map_dir.is_dir():
                    continue
                mid = map_dir.name
                for floor_dir in sorted(map_dir.iterdir()):
                    if not floor_dir.is_dir():
                        continue
                    geo_p = floor_dir / "geometry.json"
                    ren_p = floor_dir / "rendered.png"
                    cln_p = floor_dir / "rendered-clean.png"
                    if not (geo_p.is_file() and ren_p.is_file() and cln_p.is_file()):
                        continue
                    geo = json.loads(geo_p.read_text(encoding="utf-8"))
                    fid = str(geo.get("gameFloor", ""))
                    if not fid:
                        continue
                    r = np.asarray(Image.open(ren_p).convert("RGBA"))
                    c = np.asarray(Image.open(cln_p).convert("RGBA"))
                    if r.shape != c.shape:
                        continue
                    diff = np.abs(r.astype(np.int16) - c.astype(np.int16)).max(axis=2)
                    mask = (diff > 12) & (r[:, :, 3] > 16)
                    overlay = np.zeros_like(r)
                    overlay[mask] = r[mask]
                    buf = io.BytesIO()
                    Image.fromarray(overlay, "RGBA").save(buf, format="PNG", optimize=True)
                    zf.writestr(f"{season}/{mode}/{mid}/{fid}.png", buf.getvalue())
                    count += 1
    return count


def build_s0_mode_room_polygons(
    extract_root: Path,
    pkg_path: Path,
    *,
    mode: str,
) -> dict[str, dict]:
    """Export true room polygons & doorway openings for S0 (nightmare or difficult)
    from extracted game catalog + structure package shared_masks."""
    cat = json.loads((extract_root / "catalog-candidate" / "latest-catalog-candidate.json").read_text(encoding="utf-8"))
    rdefs = cat.get("roomDefinitions", {})
    cat_maps = cat.get("maps", {})

    def rot_corner(x: int, z: int, steps: int) -> tuple[int, int]:
        for _ in range(int(steps) % 4):
            x, z = z, -x
        return x, z

    def voxel_box(ox: int, oz: int, lx: int, lz: int, rot_steps: int) -> tuple[int, int, int, int]:
        corners = []
        for cx, cz in ((lx, lz), (lx + 1, lz), (lx + 1, lz + 1), (lx, lz + 1)):
            rx, rz = rot_corner(int(cx), int(cz), rot_steps)
            corners.append((ox + rx, -oz - rz))
        return (
            min(c[0] for c in corners),
            min(c[1] for c in corners),
            max(c[0] for c in corners),
            max(c[1] for c in corners),
        )

    maps_out: dict[str, dict] = {}
    with zipfile.ZipFile(pkg_path, "r") as zf:
        floor_specs = []
        if mode == "nightmare":
            idx = json.loads(zf.read("data/base/references/nightmare-shared-structure-index.json").decode("utf-8"))
            seen = set()
            for row in idx.get("entries", ()):
                key = (str(row["mapId"]), str(row["floor"]))
                if key in seen:
                    continue
                seen.add(key)
                npz_rel = "data/base/" + str(row["resourcePath"]).lstrip("/")
                if npz_rel not in zf.namelist():
                    continue
                with np.load(io.BytesIO(zf.read(npz_rel)), allow_pickle=False) as d:
                    meta = json.loads(str(d["metadata"].item()))
                    canvas = meta.get("canvas") or {}
                    layout_id = str(canvas.get("layout", ""))
                    world_floor = canvas.get("worldFloor")
                    if layout_id and world_floor is not None:
                        floor_specs.append((key[0], key[1], layout_id, int(world_floor), npz_rel))
        else:
            manifest = json.loads(zf.read("data/base/difficult-native-manifest.json").decode("utf-8"))
            for entry in manifest.get("floors", ()):
                mid = str(entry["mapId"])
                fid = str(entry["floor"])
                npz_rel = f"data/base/references/difficult-native/{mid}-{fid}-shared.npz"
                if npz_rel in zf.namelist():
                    floor_specs.append((mid, fid, str(entry["layoutId"]), int(entry["sourceHeight"]), npz_rel))

        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        for mid, fid, layout_id, world_floor, npz_rel in floor_specs:
            m = cat_maps.get(layout_id)
            if not m:
                continue
            with np.load(io.BytesIO(zf.read(npz_rel)), allow_pickle=False) as d:
                structure_mask = (np.asarray(d["shared_mask"]) > 0).astype(np.uint8) * 255
            h, w = structure_mask.shape[:2]

            all_boxes = []
            occupied_cells: dict[tuple[int, int], int] = {}
            room_boxes = []
            for r in m.get("rooms", ()):
                ox, oy, oz = r["position"]
                rot_steps = int(r["rotation"])
                rd = rdefs.get(str(r["roomConfigId"]))
                if not isinstance(rd, dict):
                    continue
                boxes = []
                for lv in (rd.get("room_voxels") or ()):
                    if oy + int(lv[1]) != world_floor:
                        continue
                    b = voxel_box(ox, oz, int(lv[0]), int(lv[2]), rot_steps)
                    boxes.append(b)
                    all_boxes.append(b)
                    occupied_cells[(b[0], b[1])] = int(r["roomIndex"])
                if boxes and int(rd.get("room_type", 0)) != 0:
                    room_boxes.append((r, rd, boxes))

            if not all_boxes:
                continue
            min_x = min(b[0] for b in all_boxes)
            min_y = min(b[1] for b in all_boxes)

            rooms_list = []
            door_centers_seen = set()
            doors_list = []
            for r, rd, boxes in room_boxes:
                roi = np.zeros((h, w), dtype=np.uint8)
                for x0, y0, x1, y1 in boxes:
                    px0 = max(0, (x0 - min_x + 1) * 60)
                    px1 = min(w, (x1 - min_x + 1) * 60)
                    py0 = max(0, (y0 - min_y + 1) * 60)
                    py1 = min(h, (y1 - min_y + 1) * 60)
                    if px1 > px0 and py1 > py0:
                        roi[py0:py1, px0:px1] = 255
                rmask = cv2.bitwise_and(roi, structure_mask)
                cleaned = cv2.morphologyEx(rmask, cv2.MORPH_OPEN, kernel)
                contours, _ = cv2.findContours(cleaned, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                if not contours:
                    contours, _ = cv2.findContours(rmask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                if not contours:
                    continue
                largest = max(contours, key=cv2.contourArea)
                if float(cv2.contourArea(largest)) < 400.0:
                    continue
                peri = cv2.arcLength(largest, True)
                approx = cv2.approxPolyDP(largest, max(2.0, 0.008 * peri), True)
                poly = [[int(pt[0][0]), int(pt[0][1])] for pt in approx]
                if len(poly) < 3:
                    continue
                moments = cv2.moments(largest)
                if moments["m00"] > 0:
                    cx = int(round(moments["m10"] / moments["m00"]))
                    cy = int(round(moments["m01"] / moments["m00"]))
                else:
                    cx = int(round(sum(p[0] for p in poly) / len(poly)))
                    cy = int(round(sum(p[1] for p in poly) / len(poly)))
                rooms_list.append(
                    dict(
                        id=f"r-{r['roomIndex']}",
                        roomConfigId=int(r["roomConfigId"]),
                        roomType=int(rd.get("room_type", 3)),
                        name=str(rd.get("annotation") or ""),
                        center=[cx, cy],
                        polygon=poly,
                    )
                )

                # Extract real connected doorway openings for this room from room_paths.
                ox, oy, oz = r["position"]
                rot_steps = int(r["rotation"])
                ridx = int(r["roomIndex"])
                for path_pair in (rd.get("room_paths") or ()):
                    if not isinstance(path_pair, (list, tuple)) or len(path_pair) != 2:
                        continue
                    v_in, v_out = path_pair[0], path_pair[1]
                    if oy + int(v_in[1]) != world_floor or oy + int(v_out[1]) != world_floor:
                        continue
                    b_in = voxel_box(ox, oz, int(v_in[0]), int(v_in[2]), rot_steps)
                    b_out = voxel_box(ox, oz, int(v_out[0]), int(v_out[2]), rot_steps)
                    other_idx = occupied_cells.get((b_out[0], b_out[1]))
                    if other_idx is None or other_idx == ridx:
                        continue
                    # Midpoint of the shared boundary between b_in and b_out in native pixels.
                    mx = int(round(((b_in[0] + b_in[2] + b_out[0] + b_out[2]) * 0.25 - min_x + 1.0) * 60.0))
                    my = int(round(((b_in[1] + b_in[3] + b_out[1] + b_out[3]) * 0.25 - min_y + 1.0) * 60.0))
                    if 0 <= mx < w and 0 <= my < h and (mx, my) not in door_centers_seen:
                        door_centers_seen.add((mx, my))
                        doors_list.append([mx, my, 22])

            if rooms_list:
                maps_out.setdefault(mid, {})[fid] = dict(
                    width=int(w),
                    height=int(h),
                    rooms=rooms_list,
                    doors=doors_list,
                )
    return maps_out


def main():
    parser = argparse.ArgumentParser(description="Export true game room polygons and doorway openings.")
    parser.add_argument("--source", required=True, help="Path to S1 season source directory")
    parser.add_argument("--s0-extract", default="", help="Optional path to S0 extracted game data root")
    parser.add_argument("--s0-nightmare-pkg", default="", help="Optional path to S0 nightmare .xingtu-map package")
    parser.add_argument("--s0-difficult-pkg", default="", help="Optional path to S0 difficult .xingtu-map package")
    parser.add_argument("--season", default="s1")
    parser.add_argument("--output", required=True, help="Output .json or .json.gz path")
    args = parser.parse_args()

    doc = build_season_room_polygons(Path(args.source), season=args.season)
    if args.s0_extract and args.s0_nightmare_pkg:
        s0_nm = build_s0_mode_room_polygons(Path(args.s0_extract), Path(args.s0_nightmare_pkg), mode="nightmare")
        if s0_nm:
            doc["seasons"].setdefault("s0", {})["nightmare"] = s0_nm
    if args.s0_extract and args.s0_difficult_pkg:
        s0_diff = build_s0_mode_room_polygons(Path(args.s0_extract), Path(args.s0_difficult_pkg), mode="difficult")
        if s0_diff:
            doc["seasons"].setdefault("s0", {})["difficult"] = s0_diff

    raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.suffix == ".gz":
        with gzip.open(out_path, "wb", compresslevel=9) as fh:
            fh.write(raw)
    else:
        out_path.write_bytes(raw)

    for s_key, modes_dict in doc["seasons"].items():
        for m_key, maps_dict in modes_dict.items():
            n_fl = sum(len(fls) for fls in maps_dict.values())
            n_rm = sum(len(fd["rooms"]) for fls in maps_dict.values() for fd in fls.values())
            n_dr = sum(len(fd.get("doors", ())) for fls in maps_dict.values() for fd in fls.values())
            print(f"Exported {s_key}/{m_key}: {len(maps_dict)} maps, {n_fl} floors, {n_rm} true rooms, {n_dr} doors")
    print(f"Wrote {out_path} ({out_path.stat().st_size:,} bytes, raw {len(raw):,} bytes)")


if __name__ == "__main__":
    main()
