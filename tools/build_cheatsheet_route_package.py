"""Build a verified, compressed `.xingtu-route` author display package from multi-floor cheat-sheet images.

Workflow (reusable for S1+ and future seasons):
1. Extract & decode an official `.xingtu-map` native structure package.
2. Segment each composite cheat-sheet image into individual floors (default: 3-floor
   layout `-1` top-left, `-2` top-right, `-3` bottom-right), preserving adjacent
   annotations while removing exterior black background to clean alpha=0.
3. Match every cheat-sheet image 1-to-1 against the structure package's ground-truth
   `shared_mask` silhouettes (reporting per-map IoU and second-best margin).
4. Run multi-scale coarse-to-fine affine registration `(sx, sy, tx, ty)` per floor to
   compute pixel-accurate `matrixDisplayToReference`.
5. Downscale & palette-compress each floor as an 8-bit RGBA PNG (`max_dim`, adaptive
   quantization) to keep package size compact while keeping routes/text sharp.
6. Export & roundtrip-verify via `tools/export_author_display_component.py`.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import zipfile

import cv2
import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "app", ROOT / "tools", ROOT / "experiments" / "qt_quick"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import export_author_display_component as exporter
import imported_resource_archive as archives
from imported_native_base import decode_native_base
from imported_resource_packages import PackageView


_DEFAULT_EXCLUDES = ("教学", "必看", "说明", "教程", "目录", "封面")


def _imread_unicode(path: Path) -> np.ndarray:
    raw = np.fromfile(str(path), dtype=np.uint8)
    bgr = cv2.imdecode(raw, cv2.IMREAD_COLOR)
    if bgr is None:
        raise ValueError(f"无法读取图片：{path}")
    return bgr


def _tight_bbox(mask: np.ndarray) -> tuple[int, int, int, int]:
    ys, xs = np.nonzero(mask > 0)
    if len(xs) == 0:
        raise ValueError("空结构掩膜，无法计算外接框")
    x0, x1 = int(xs.min()), int(xs.max())
    y0, y1 = int(ys.min()), int(ys.max())
    return x0, y0, x1 - x0 + 1, y1 - y0 + 1


def _tight_crop(mask: np.ndarray) -> np.ndarray:
    x, y, w, h = _tight_bbox(mask)
    return (mask[y : y + h, x : x + w] > 0).astype(np.uint8)


def _extract_three_floors(bgr: np.ndarray, *, optional_fourth_floor: str | None = "-4") -> dict[str, dict]:
    """Segment a 3-floor (or 4-floor with bottom-left `-4`) composite cheat sheet into per-floor crops."""
    h, w = bgr.shape[:2]
    scale = 0.25
    sw, sh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    small = cv2.resize(bgr, (sw, sh), interpolation=cv2.INTER_AREA)

    mx = small.max(axis=2)
    mn = small.min(axis=2)
    sat = mx.astype(np.int16) - mn.astype(np.int16)
    # Map body has colored rooms/corridors/routes; excludes black background & white title text.
    fg = ((mx > 30) & (sat > 14)).astype(np.uint8) * 255
    fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))

    num, labels, stats, centroids = cv2.connectedComponentsWithStats(fg, connectivity=8)
    ranked = sorted(
        [
            (int(stats[i, cv2.CC_STAT_AREA]), i, float(centroids[i][0]), float(centroids[i][1]), stats[i])
            for i in range(1, num)
        ],
        reverse=True,
    )
    comps = ranked[:3]
    if len(comps) < 3:
        raise ValueError(f"未能从合图中分离出 3 个楼层区域（仅找到 {len(comps)} 个）")

    # Bottom-most of the main 3 is -3; among top two, left-most is -1 and right-most is -2.
    by_y = sorted(comps, key=lambda c: c[3])
    f3 = by_y[2]
    top_two = sorted(by_y[:2], key=lambda c: c[2])
    f1, f2 = top_two[0], top_two[1]
    assigned = [("-1", f1), ("-2", f2), ("-3", f3)]

    # Optional 4th panel (e.g. expanded -4 abyss floor in bottom-left quadrant)
    if optional_fourth_floor and len(ranked) >= 4 and ranked[3][0] >= 4000:
        assigned.append((optional_fourth_floor, ranked[3]))

    # Build per-floor distance maps at 1/4 scale so adjacent annotations (矿车/正门/发令台)
    # are assigned to their nearest floor without bleeding from other floors.
    comp_masks_small = {}
    dist_maps = {}
    for fid, (_, lbl, _, _, _) in assigned:
        cm = (labels == lbl).astype(np.uint8)
        comp_masks_small[fid] = cm
        dist_maps[fid] = cv2.distanceTransform(1 - cm, cv2.DIST_L2, 3)

    # Label retention radius at 1/4 scale (~22 px => ~88 px at 4K)
    keep_radius_small = 22.0
    pad_full = 28
    out: dict[str, dict] = {}
    for fid, (_, lbl, _, _, st) in assigned:
        other_fids = [f for f, _ in assigned if f != fid]
        d_self = dist_maps[fid]
        d_other = np.minimum.reduce([dist_maps[f] for f in other_fids])
        # Keep region within keep_radius of this floor AND closer to this floor than others.
        keep_small = ((d_self <= keep_radius_small) & (d_self < d_other - 2.0)).astype(np.uint8)

        # Exclude distant white title text (only keep non-black pixels inside keep_small)
        non_black_small = (mx > 24).astype(np.uint8)
        content_small = keep_small & non_black_small
        if content_small.sum() == 0:
            content_small = comp_masks_small[fid]

        sx0, sy0, sw0, sh0 = _tight_bbox(content_small)
        x0 = max(0, int(math.floor(sx0 / scale)) - pad_full)
        y0 = max(0, int(math.floor(sy0 / scale)) - pad_full)
        x1 = min(w, int(math.ceil((sx0 + sw0) / scale)) + pad_full)
        y1 = min(h, int(math.ceil((sy0 + sh0) / scale)) + pad_full)

        crop_bgr = bgr[y0:y1, x0:x1].copy()
        ch, cw = crop_bgr.shape[:2]

        # Upsample keep_small & silhouette mask to crop coordinates
        keep_crop_small = keep_small[
            max(0, int(math.floor(y0 * scale))) : min(sh, int(math.ceil(y1 * scale))),
            max(0, int(math.floor(x0 * scale))) : min(sw, int(math.ceil(x1 * scale))),
        ]
        keep_mask = cv2.resize(keep_crop_small, (cw, ch), interpolation=cv2.INTER_NEAREST) > 0

        sil_crop_small = comp_masks_small[fid][
            max(0, int(math.floor(y0 * scale))) : min(sh, int(math.ceil(y1 * scale))),
            max(0, int(math.floor(x0 * scale))) : min(sw, int(math.ceil(x1 * scale))),
        ]
        sil_mask_approx = cv2.resize(sil_crop_small, (cw, ch), interpolation=cv2.INTER_NEAREST) > 0

        # Refine full-res silhouette mask inside sil_mask_approx dilated slightly
        sil_region = cv2.dilate(
            sil_mask_approx.astype(np.uint8),
            cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15)),
        ) > 0
        cmx = crop_bgr.max(axis=2)
        cmn = crop_bgr.min(axis=2)
        csat = cmx.astype(np.int16) - cmn.astype(np.int16)
        # Clean structural body (rooms + corridors)
        sil_full = (sil_region & (cmx > 26) & (csat > 12)).astype(np.uint8)
        sil_full = cv2.morphologyEx(sil_full, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))

        out[fid] = dict(
            bgr=crop_bgr,
            keep_mask=keep_mask,
            silhouette=sil_full,
            small_silhouette=_tight_crop(comp_masks_small[fid]),
            crop_origin=(x0, y0),
        )
    return out


def _extract_single_floor(bgr: np.ndarray) -> dict:
    """Extract the main floor silhouette from a standalone single-floor cheat-sheet image."""
    h, w = bgr.shape[:2]
    scale = 0.25 if max(w, h) >= 1000 else 0.5
    sw, sh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    small = cv2.resize(bgr, (sw, sh), interpolation=cv2.INTER_AREA)

    mx = small.max(axis=2)
    fg = (mx > 26).astype(np.uint8) * 255
    fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))
    num, labels, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)
    if num <= 1:
        raise ValueError("单层图片中未找到有效地图主体")
    best_lbl = max(range(1, num), key=lambda i: int(stats[i, cv2.CC_STAT_AREA]))
    comp_small = (labels == best_lbl).astype(np.uint8)
    comp_full = cv2.resize(comp_small, (w, h), interpolation=cv2.INTER_NEAREST) > 0
    sil_region = cv2.dilate(
        comp_full.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    ) > 0
    sil_full = (sil_region & (bgr.max(axis=2) > 24)).astype(np.uint8)
    sil_full = cv2.morphologyEx(sil_full, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))
    return dict(
        bgr=bgr,
        keep_mask=np.ones((h, w), dtype=bool),
        silhouette=sil_full,
        small_silhouette=_tight_crop(comp_small),
        crop_origin=(0, 0),
    )


def _match_floor_file(files_in_dir: list[Path], floor_id: str) -> Path | None:
    fid = str(floor_id).lower()
    stems = {f"{fid}楼", f"{fid}层", f"{fid}f", fid, f"l{fid}", f"b{fid.lstrip('-')}" if fid.startswith("-") else fid}
    for p in files_in_dir:
        stem = p.stem.strip().lower()
        if stem in stems:
            return p
    return None


def _discover_sources(source_dir: Path, floors: tuple[str, ...], excludes: tuple[str, ...]):
    """Auto-detect per-floor folder layout (e.g. -1楼/-2楼/-3楼) or composite image layout."""
    by_dir: dict[Path, list[Path]] = {}
    for p in sorted(source_dir.rglob("*")):
        if (
            p.is_file()
            and p.suffix.lower() in (".jpg", ".jpeg", ".png")
            and not any(ex in p.name for ex in excludes)
        ):
            by_dir.setdefault(p.parent, []).append(p)

    per_floor_items = []
    for folder, flist in sorted(by_dir.items()):
        matched = {}
        for fl in floors:
            fp = _match_floor_file(flist, fl)
            if fp is not None:
                matched[fl] = fp
        if len(matched) == len(floors):
            per_floor_items.append((folder, matched))

    if per_floor_items:
        return "per-floor", per_floor_items

    composite_items = [p for flist in by_dir.values() for p in flist]
    return "composite", sorted(composite_items)


def _cutout_with_structure_mask(
    crop_bgr: np.ndarray,
    keep_mask: np.ndarray,
    matrix_orig: list[list[float]],
    ref_mask: np.ndarray,
    *,
    core_pad_px: int = 8,
    label_pad_px: int = 60,
) -> np.ndarray:
    """Clip a floor crop cleanly using its registered ground-truth structure mask.

    - Everything inside `dilate(ref_mask, core_pad_px)` stays opaque (rooms, corridors, walls, routes).
    - Outside `core_keep` (including enclosed interior courtyards and exterior space), only bright/vivid
      annotations near the walls (e.g. 矿车/发令台/锅炉房/炼金室 icons & yellow labels) are kept;
      all pure black holes, exterior black background, and dim gray watermarks become alpha=0.
    """
    ch, cw = crop_bgr.shape[:2]
    m23 = np.array(matrix_orig[:2], dtype=np.float64)
    inv_m = cv2.invertAffineTransform(m23).astype(np.float32)
    ref_in_crop = cv2.warpAffine(
        (ref_mask > 0).astype(np.uint8) * 255,
        inv_m,
        (cw, ch),
        flags=cv2.INTER_NEAREST,
    ) > 0

    k_core = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (core_pad_px * 2 + 1, core_pad_px * 2 + 1))
    core_keep = cv2.dilate(ref_in_crop.astype(np.uint8), k_core) > 0

    if label_pad_px > core_pad_px:
        k_lbl = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (label_pad_px * 2 + 1, label_pad_px * 2 + 1))
        label_zone = (cv2.dilate(ref_in_crop.astype(np.uint8), k_lbl) > 0) & (~core_keep) & keep_mask
        mx = crop_bgr.max(axis=2)
        mn = crop_bgr.min(axis=2)
        sat = mx.astype(np.int16) - mn.astype(np.int16)
        # Keep bright yellow/green/white labels & icons; drop black holes & dim gray watermarks.
        bright_lbl = label_zone & ((mx >= 145) | ((mx >= 95) & (sat >= 60)))
        # Dilate label strokes slightly so anti-aliased edges stay crisp, without grabbing dark background.
        lbl_dil = (cv2.dilate(bright_lbl.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0) & (mx >= 32)
        final_keep = core_keep | lbl_dil
    else:
        final_keep = core_keep

    alpha = np.where(final_keep, np.uint8(255), np.uint8(0))
    rgba = np.empty((ch, cw, 4), dtype=np.uint8)
    rgba[:, :, 0] = crop_bgr[:, :, 2]
    rgba[:, :, 1] = crop_bgr[:, :, 1]
    rgba[:, :, 2] = crop_bgr[:, :, 0]
    rgba[:, :, 3] = alpha
    rgba[alpha == 0] = 0
    return rgba


def _coarse_mask_iou(m1: np.ndarray, m2: np.ndarray, size: tuple[int, int] = (160, 160)) -> float:
    ar1 = m1.shape[1] / max(1, m1.shape[0])
    ar2 = m2.shape[1] / max(1, m2.shape[0])
    ar_pen = min(ar1 / ar2, ar2 / ar1)
    a = cv2.resize(m1, size, interpolation=cv2.INTER_NEAREST) > 0
    b = cv2.resize(m2, size, interpolation=cv2.INTER_NEAREST) > 0
    inter = int((a & b).sum())
    union = int((a | b).sum())
    return (inter / max(1, union)) * (ar_pen ** 0.5)


def _solve_assignment(score_matrix: np.ndarray) -> list[int]:
    """Solve 1-to-1 maximum-weight assignment (uses scipy if present, else greedy + 2-opt)."""
    n_rows, n_cols = score_matrix.shape
    try:
        from scipy.optimize import linear_sum_assignment  # type: ignore
        r_ind, c_ind = linear_sum_assignment(-score_matrix)
        mapping = [-1] * n_rows
        for r, c in zip(r_ind, c_ind):
            mapping[int(r)] = int(c)
        return mapping
    except ImportError:
        pass
    # Greedy by highest score + 2-opt swap refinement (exact for high-margin matrices)
    used_cols: set[int] = set()
    mapping = [-1] * n_rows
    order = sorted(range(n_rows), key=lambda r: float(score_matrix[r].max()), reverse=True)
    for r in order:
        best_c = max((c for c in range(n_cols) if c not in used_cols), key=lambda c: float(score_matrix[r, c]))
        mapping[r] = best_c
        used_cols.add(best_c)
    improved = True
    while improved:
        improved = False
        for i in range(n_rows):
            for j in range(i + 1, n_rows):
                ci, cj = mapping[i], mapping[j]
                if score_matrix[i, cj] + score_matrix[j, ci] > score_matrix[i, ci] + score_matrix[j, cj] + 1e-9:
                    mapping[i], mapping[j] = cj, ci
                    improved = True
    return mapping


def _register_floor_affine_single(
    src_mask: np.ndarray,
    ref_mask: np.ndarray,
    *,
    init_params: tuple[float, float, float, float] | None = None,
) -> tuple[list[list[float]], float]:
    """Find accurate axis-aligned affine (sx, sy, tx, ty) mapping src_mask -> ref_mask."""
    sx0, sy0, sw0, sh0 = _tight_bbox(src_mask)
    rx0, ry0, rw0, rh0 = _tight_bbox(ref_mask)

    if init_params is not None:
        sx, sy, tx, ty = init_params
    else:
        sx = rw0 / max(1.0, float(sw0))
        sy = rh0 / max(1.0, float(sh0))
        tx = rx0 - sx0 * sx
        ty = ry0 - sy0 * sy

    rh, rw = ref_mask.shape[:2]

    def eval_iou(cur_sx: float, cur_sy: float, cur_tx: float, cur_ty: float, s_down: float,
                 s_img: np.ndarray, r_img: np.ndarray) -> float:
        drh, drw = r_img.shape[:2]
        m = np.array(
            [[cur_sx, 0.0, cur_tx * s_down], [0.0, cur_sy, cur_ty * s_down]],
            dtype=np.float32,
        )
        warped = cv2.warpAffine(s_img, m, (drw, drh), flags=cv2.INTER_NEAREST) > 0
        inter = int((warped & r_img).sum())
        union = int((warped | r_img).sum())
        return inter / max(1, union)

    # Multi-scale coordinate ascent: 1/4 scale -> 1/2 scale
    best_iou = 0.0
    for down, t_steps, s_steps in (
        (0.25, (16.0, 8.0, 4.0), (0.04, 0.02, 0.01)),
        (0.50, (2.0, 1.0, 0.5), (0.005, 0.002)),
    ):
        s_small = cv2.resize(
            src_mask,
            (max(1, int(round(src_mask.shape[1] * down))), max(1, int(round(src_mask.shape[0] * down)))),
            interpolation=cv2.INTER_NEAREST,
        )
        r_small = (
            cv2.resize(
                ref_mask,
                (max(1, int(round(rw * down))), max(1, int(round(rh * down)))),
                interpolation=cv2.INTER_NEAREST,
            )
            > 0
        )
        best_iou = eval_iou(sx, sy, tx, ty, down, s_small, r_small)
        for step_t in t_steps:
            improved = True
            while improved:
                improved = False
                for dtx, dty in ((step_t, 0.0), (-step_t, 0.0), (0.0, step_t), (0.0, -step_t)):
                    score = eval_iou(sx, sy, tx + dtx, ty + dty, down, s_small, r_small)
                    if score > best_iou + 1e-6:
                        tx, ty, best_iou = tx + dtx, ty + dty, score
                        improved = True
        for step_s in s_steps:
            improved = True
            while improved:
                improved = False
                # Scale around the center of the source bounding box so translation stays centered
                cx = sx0 + sw0 * 0.5
                cy = sy0 + sh0 * 0.5
                for dsx, dsy in (
                    (step_s, step_s),
                    (-step_s, -step_s),
                    (step_s, 0.0),
                    (-step_s, 0.0),
                    (0.0, step_s),
                    (0.0, -step_s),
                ):
                    nsx = sx * (1.0 + dsx)
                    nsy = sy * (1.0 + dsy)
                    ntx = tx + cx * (sx - nsx)
                    nty = ty + cy * (sy - nsy)
                    score = eval_iou(nsx, nsy, ntx, nty, down, s_small, r_small)
                    if score > best_iou + 1e-6:
                        sx, sy, tx, ty, best_iou = nsx, nsy, ntx, nty, score
                        improved = True
        # Final micro-translation after scale tweak
        step_t = t_steps[-1]
        for dtx, dty in ((step_t, 0.0), (-step_t, 0.0), (0.0, step_t), (0.0, -step_t)):
            score = eval_iou(sx, sy, tx + dtx, ty + dty, down, s_small, r_small)
            if score > best_iou + 1e-6:
                tx, ty, best_iou = tx + dtx, ty + dty, score

    matrix = [
        [round(float(sx), 6), 0.0, round(float(tx), 4)],
        [0.0, round(float(sy), 6), round(float(ty), 4)],
        [0, 0, 1],
    ]
    return matrix, float(best_iou)


def _register_floor_affine(src_mask: np.ndarray, ref_mask: np.ndarray) -> tuple[list[list[float]], float]:
    """Register src_mask to ref_mask, handling detached or omitted rooms (e.g. -4 boss room)."""
    best_m, best_iou = _register_floor_affine_single(src_mask, ref_mask)
    if best_iou >= 0.85:
        return best_m, best_iou
    num, labels, stats, _ = cv2.connectedComponentsWithStats((ref_mask > 0).astype(np.uint8), connectivity=8)
    if num > 2:
        largest_lbl = max(range(1, num), key=lambda i: int(stats[i, cv2.CC_STAT_AREA]))
        main_ref = (labels == largest_lbl).astype(np.uint8)
        m_main, iou_main = _register_floor_affine_single(src_mask, main_ref)
        if iou_main > best_iou:
            best_m, best_iou = m_main, iou_main
    if best_iou >= 0.85:
        return best_m, best_iou
    # Fallback for connected-but-omitted rooms (e.g. boss room touching the main -4 loop):
    # try isotropic scale matched to either width or height, anchored to each bbox corner.
    sx0, sy0, sw0, sh0 = _tight_bbox(src_mask)
    rx0, ry0, rw0, rh0 = _tight_bbox(ref_mask)
    for s in (rw0 / max(1.0, float(sw0)), rh0 / max(1.0, float(sh0))):
        for tx_c in (rx0 - sx0 * s, rx0 + rw0 - (sx0 + sw0) * s):
            for ty_c in (ry0 - sy0 * s, ry0 + rh0 - (sy0 + sh0) * s):
                m_c, iou_c = _register_floor_affine_single(src_mask, ref_mask, init_params=(s, s, tx_c, ty_c))
                if iou_c > best_iou:
                    best_m, best_iou = m_c, iou_c
    return best_m, best_iou


def _compress_rgba_png(
    rgba: np.ndarray,
    matrix_orig: list[list[float]],
    out_path: Path,
    *,
    max_dim: int,
    quantize_colors: int,
) -> tuple[list[list[float]], int]:
    """Resize & compress RGBA floor image to an 8-bit RGBA PNG and adjust affine matrix."""
    h, w = rgba.shape[:2]
    img = Image.fromarray(rgba, mode="RGBA")
    scale_x = 1.0
    scale_y = 1.0
    if max_dim > 0 and max(w, h) > max_dim:
        ratio = max_dim / float(max(w, h))
        nw = max(1, int(round(w * ratio)))
        nh = max(1, int(round(h * ratio)))
        img = img.resize((nw, nh), Image.Resampling.LANCZOS)
        scale_x = w / float(nw)
        scale_y = h / float(nh)

    if quantize_colors and quantize_colors > 0:
        arr = np.asarray(img).copy()
        alpha = arr[:, :, 3]
        # Binarize near-zero alpha so transparent areas compress cleanly
        alpha = np.where(alpha < 24, np.uint8(0), alpha)
        rgb_img = Image.fromarray(arr[:, :, :3], mode="RGB")
        quant_rgb = np.asarray(
            rgb_img.quantize(colors=quantize_colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE).convert("RGB")
        )
        out_arr = np.empty_like(arr)
        out_arr[:, :, :3] = quant_rgb
        out_arr[:, :, 3] = alpha
        out_arr[alpha == 0] = 0
        img = Image.fromarray(out_arr, mode="RGBA")
    else:
        arr = np.asarray(img).copy()
        arr[arr[:, :, 3] == 0] = 0
        img = Image.fromarray(arr, mode="RGBA")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG", optimize=True, compress_level=9)

    # Adjust matrixDisplayToReference for resize: M_new = M_orig @ diag(scale_x, scale_y, 1)
    m = [
        [round(matrix_orig[0][0] * scale_x, 6), 0.0, round(matrix_orig[0][2], 4)],
        [0.0, round(matrix_orig[1][1] * scale_y, 6), round(matrix_orig[1][2], 4)],
        [0, 0, 1],
    ]
    return m, out_path.stat().st_size


def _save_overlay_preview(
    rgba_path: Path,
    matrix: list[list[float]],
    ref_mask: np.ndarray,
    preview_path: Path,
) -> None:
    """Save a half-scale visual verification overlay on light gray bg (so any black hole shows immediately)."""
    rh, rw = ref_mask.shape[:2]
    src = cv2.imdecode(np.fromfile(str(rgba_path), dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    m = np.array(matrix[:2], dtype=np.float32)
    warped = cv2.warpAffine(src, m, (rw, rh), flags=cv2.INTER_LINEAR)
    # Light gray background matching client gallery card so leftover black holes are immediately obvious.
    bg = np.full((rh, rw, 3), 240, dtype=np.uint8)
    alpha = warped[:, :, 3:4].astype(np.float32) / 255.0
    comp = (warped[:, :, :3].astype(np.float32) * alpha + bg * (1.0 - alpha)).astype(np.uint8)
    edge = cv2.morphologyEx((ref_mask > 0).astype(np.uint8), cv2.MORPH_GRADIENT, np.ones((5, 5), np.uint8)) > 0
    comp[edge] = (0, 200, 0)  # Green structure outline over warped cheat sheet
    small = cv2.resize(comp, (rw // 2, rh // 2), interpolation=cv2.INTER_AREA)
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(".png", small)
    if ok:
        preview_path.write_bytes(buf.tobytes())


def _next_resource_version(requested: str, existing_output: Path) -> str:
    """Auto-bump -r2/-r3 suffix if overwriting an existing archive with the same resourceVersion."""
    if not existing_output.exists():
        return requested
    try:
        with zipfile.ZipFile(existing_output, "r") as zf:
            old_ver = str(json.loads(zf.read("manifest.json").decode("utf-8")).get("resourceVersion") or "")
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return requested
    if old_ver != requested:
        return requested
    import re
    m = re.match(r"^(.*)-r(\d+)$", requested)
    if m:
        return f"{m.group(1)}-r{int(m.group(2)) + 1}"
    return f"{requested}-r2"


def _verify_client_import(base_pkg: Path, route_pkg: Path) -> None:
    """End-to-end verification through production ImportedResourceService (base + route)."""
    import time
    from PySide6.QtCore import QCoreApplication, QUrl
    import client_paths as cp
    import imported_resource_catalog as irc
    from client_imported_providers import build_imported_engine_factories, SUPPORTED_CAPABILITIES
    import client_imported_resources as cir

    app = QCoreApplication.instance() or QCoreApplication([])

    class _Lease:
        def acquireResourceLease(self):
            return object()
        def releaseResourceLease(self, lease):
            pass

    def _run_one(svc, p: Path):
        errs = []
        c = svc.errorReported.connect(lambda e: errs.append(e))
        svc.importArchive(QUrl.fromLocalFile(str(p)).toString())
        t0 = time.time()
        while svc.busy and time.time() - t0 < 45:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
        svc.errorReported.disconnect()
        if errs:
            raise RuntimeError(f"客户端实机导入校验失败（{p.name}）：{errs}")

    with tempfile.TemporaryDirectory(prefix="xingtu-route-verify-") as td:
        sb = Path(td) / "sandbox"
        sb.mkdir()
        paths = cp.RuntimePaths(sb, False)
        resolver = irc.ResourceResolver(paths.imported_resource_root, supported_capabilities=SUPPORTED_CAPABILITIES)
        providers = build_imported_engine_factories(resolver, paths)
        svc = cir.ImportedResourceService(resolver, paths=paths, engine_factories=providers)
        svc.setLeaseProvider(_Lease())
        try:
            _run_one(svc, base_pkg)
            _run_one(svc, route_pkg)
        finally:
            svc.shutdown()


def build_package(args) -> dict:
    base_pkg = Path(args.base_package).resolve()
    source_dir = Path(args.source_dir).resolve()
    output = Path(args.output).resolve()
    effective_version = args.resource_version
    if output.exists():
        if args.overwrite:
            if not getattr(args, "no_auto_bump", False):
                effective_version = _next_resource_version(args.resource_version, output)
            output.unlink()
        else:
            raise FileExistsError(f"输出文件已存在：{output}（如需覆盖请加 --overwrite）")
    output.parent.mkdir(parents=True, exist_ok=True)

    excludes = tuple(args.exclude or _DEFAULT_EXCLUDES)
    floors = tuple(args.floors)
    layout_mode, discovered = _discover_sources(source_dir, floors, excludes)
    if not discovered:
        raise ValueError(f"未在目录中找到小抄图片：{source_dir}")

    with tempfile.TemporaryDirectory(prefix="xingtu-cheatsheet-build-") as td:
        tmp = Path(td)
        base_root = tmp / "base-resources"
        inspected = archives.inspect_archive(base_pkg)
        saved = archives.save_archive(base_pkg, base_root, expected_archive_sha256=inspected.archive_sha256)
        base_ref = next(ref for ref in saved.component_refs if ref.component_id == "base")
        base_view = PackageView(base_root, base_ref)
        ctx = base_view.component["contexts"][0]
        season, mode = ctx["season"], ctx["mode"]
        base = decode_native_base(base_view, season=season, mode=mode)
        provider = exporter._runtime_reference_provider(base_view, base)

        map_ids = list(base.pack.by_id.keys())
        ref_masks: dict[str, dict[str, np.ndarray]] = {}
        ref_tight: dict[str, dict[str, np.ndarray]] = {}
        for mid in map_ids:
            ref_masks[mid] = {}
            ref_tight[mid] = {}
            for fl in floors:
                ref = provider("shared-structure", mid, fl)
                if ref is None:
                    raise ValueError(f"结构包缺少参考图层：{mid}/{fl}")
                mask = (ref.clean_mask > 0).astype(np.uint8)
                ref_masks[mid][fl] = mask
                ref_tight[mid][fl] = _tight_crop(mask)
            if "-4" not in floors:
                ref4 = provider("shared-structure", mid, "-4")
                if ref4 is not None:
                    mask4 = (ref4.clean_mask > 0).astype(np.uint8)
                    if mask4.sum() > 0:
                        ref_masks[mid]["-4"] = mask4
                        ref_tight[mid]["-4"] = _tight_crop(mask4)

        # Segment or load all cheat-sheet sources in parallel
        if layout_mode == "per-floor":
            def load_one(item):
                folder, fl_paths = item
                return folder, {fl: _extract_single_floor(_imread_unicode(fl_paths[fl])) for fl in floors}
        else:
            def load_one(path):
                return path, _extract_three_floors(_imread_unicode(path))

        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
            segmented = list(pool.map(load_one, discovered))

        # Build score matrix (n_imgs x n_maps)
        scores = np.zeros((len(segmented), len(map_ids)), dtype=np.float64)
        for i, (_path, fl_dict) in enumerate(segmented):
            for j, mid in enumerate(map_ids):
                scores[i, j] = sum(
                    _coarse_mask_iou(fl_dict[fl]["small_silhouette"], ref_tight[mid][fl]) for fl in floors
                ) / len(floors)

        assignment = _solve_assignment(scores)
        image_root = tmp / "display-images"
        image_root.mkdir(parents=True, exist_ok=True)
        report_dir = Path(args.report_dir).resolve() if args.report_dir else None

        def process_assigned(idx: int):
            src_path, fl_dict = segmented[idx]
            mid_idx = assignment[idx]
            mid = map_ids[mid_idx]
            best_score = float(scores[idx, mid_idx])
            row_sorted = sorted(float(x) for x in scores[idx])
            second_score = row_sorted[-2] if len(row_sorted) >= 2 else 0.0
            margin = best_score - second_score

            floor_layers = []
            floor_stats = {}
            active_floors = list(floors)
            if "-4" not in active_floors and "-4" in fl_dict and "-4" in ref_masks[mid]:
                active_floors.append("-4")
            for fl in active_floors:
                fl_data = fl_dict[fl]
                matrix_orig, align_iou = _register_floor_affine(fl_data["silhouette"], ref_masks[mid][fl])
                rgba = _cutout_with_structure_mask(
                    fl_data["bgr"],
                    fl_data["keep_mask"],
                    matrix_orig,
                    ref_masks[mid][fl],
                    label_pad_px=args.label_pad,
                )
                rel_img = f"{mid}/{fl}.png"
                out_png = image_root / rel_img
                matrix_final, png_bytes = _compress_rgba_png(
                    rgba,
                    matrix_orig,
                    out_png,
                    max_dim=args.max_dim,
                    quantize_colors=args.quantize_colors,
                )
                floor_layers.append(
                    dict(
                        mapId=mid,
                        floor=fl,
                        image=rel_img,
                        matrixDisplayToReference=matrix_final,
                    )
                )
                floor_stats[fl] = dict(alignIou=round(align_iou, 4), bytes=png_bytes)
                if report_dir is not None and idx < args.preview_count:
                    _save_overlay_preview(
                        out_png, matrix_final, ref_masks[mid][fl], report_dir / f"overlay_{mid}_{fl}.png"
                    )

            return (
                floor_layers,
                dict(
                    sourceFile=str(src_path.relative_to(source_dir)),
                    mapId=mid,
                    matchScore=round(best_score, 4),
                    matchMargin=round(margin, 4),
                    floors=floor_stats,
                ),
            )

        min_match_score = float(getattr(args, "min_match_score", 0.50))
        valid_indices = []
        skipped_rows = []
        for idx in range(len(segmented)):
            src_path, _fl_dict = segmented[idx]
            mid_idx = assignment[idx]
            if mid_idx < 0:
                skipped_rows.append(
                    dict(
                        sourceFile=str(src_path.relative_to(source_dir)),
                        candidateMapId="",
                        matchScore=round(float(scores[idx].max()), 4) if len(scores[idx]) else 0.0,
                        matchMargin=0.0,
                        reason="unassigned-extra-image",
                    )
                )
                continue
            mid = map_ids[mid_idx]
            best_score = float(scores[idx, mid_idx])
            row_sorted = sorted(float(x) for x in scores[idx])
            second_score = row_sorted[-2] if len(row_sorted) >= 2 else 0.0
            margin = best_score - second_score
            if best_score < min_match_score:
                skipped_rows.append(
                    dict(
                        sourceFile=str(src_path.relative_to(source_dir)),
                        candidateMapId=mid,
                        matchScore=round(best_score, 4),
                        matchMargin=round(margin, 4),
                        reason=f"below-min-match-score({min_match_score})",
                    )
                )
            else:
                valid_indices.append(idx)

        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
            processed = list(pool.map(process_assigned, valid_indices))

        layers = []
        match_rows = []
        for fl_layers, row in processed:
            layers.extend(fl_layers)
            match_rows.append(row)

        layers.sort(key=lambda r: (r["mapId"], r["floor"]))
        mode_cn = "困难" if mode == "difficult" else "噩梦"
        profile_id = args.profile_id or f"author-{args.author_slug}-{season}"
        display_name = args.display_name or f"{args.author_name} · {season.upper()} {mode_cn}"
        reg_path = tmp / "registration.json"
        reg_doc = dict(
            schema=exporter.INPUT_SCHEMA,
            profileId=profile_id,
            authorName=args.author_name,
            displayName=display_name,
            layers=layers,
        )
        reg_path.write_text(json.dumps(reg_doc, ensure_ascii=False, indent=2), encoding="utf-8")

        package_id = args.package_id or f"{profile_id}-{mode}"
        export_result = exporter.export_component(
            base_root,
            base_ref,
            reg_path,
            image_root,
            output,
            package_id=package_id,
            resource_version=effective_version,
        )
        client_verified = False
        if not getattr(args, "skip_client_verify", False):
            _verify_client_import(base_pkg, output)
            client_verified = True

        align_ious = [fl["alignIou"] for r in match_rows for fl in r["floors"].values()]
        summary = dict(
            output=str(output),
            bytes=export_result["archiveBytes"],
            sha256=export_result["archiveSha256"],
            season=season,
            mode=mode,
            profileId=profile_id,
            packageId=package_id,
            authorName=args.author_name,
            displayName=display_name,
            resourceVersion=effective_version,
            clientImportVerified=client_verified,
            mapsMatched=len(match_rows),
            mapsSkipped=len(skipped_rows),
            mapsInBase=len(map_ids),
            layerCount=export_result["layerCount"],
            maxDim=args.max_dim,
            quantizeColors=args.quantize_colors,
            minMatchScore=round(min(r["matchScore"] for r in match_rows), 4),
            minMatchMargin=round(min(r["matchMargin"] for r in match_rows), 4),
            minAlignIou=round(min(align_ious), 4),
            avgAlignIou=round(sum(align_ious) / len(align_ious), 4),
            skipped=skipped_rows,
            matches=match_rows,
        )
        if report_dir is not None:
            report_dir.mkdir(parents=True, exist_ok=True)
            (report_dir / "build-report.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build a compressed .xingtu-route package from cheat-sheet images.")
    parser.add_argument("--base-package", required=True, help="Path to official .xingtu-map structure package")
    parser.add_argument("--source-dir", required=True, help="Directory containing cheat-sheet images")
    parser.add_argument("--author-slug", default="", help="Author slug (e.g. zhan10 -> profileId author-zhan10-<season>)")
    parser.add_argument("--profile-id", default="", help="Explicit author profileId override (default: author-<slug>-<season>)")
    parser.add_argument("--author-name", required=True, help="Author display name (e.g. 展十)")
    parser.add_argument("--display-name", default="", help="Route display name override (default: <authorName> · <SEASON> <难度>)")
    parser.add_argument("--package-id", default="", help="Optional packageId override")
    parser.add_argument("--resource-version", required=True, help="Resource version string (e.g. 2026.10.14)")
    parser.add_argument("--output", required=True, help="Output .xingtu-route path")
    parser.add_argument("--floors", nargs="+", default=["-1", "-2", "-3"], help="Floor IDs in composite images")
    parser.add_argument("--max-dim", type=int, default=1024, help="Max floor PNG width/height in pixels (default: 1024)")
    parser.add_argument("--quantize-colors", type=int, default=256, help="Adaptive color count for PNG compression (0=off)")
    parser.add_argument("--label-pad", type=int, default=60, help="Outer wall halo (px) to retain bright labels (0=strict structure clip)")
    parser.add_argument("--exclude", nargs="*", default=None, help="Filename substrings to ignore")
    parser.add_argument("--report-dir", default="", help="Optional directory to write build-report.json & overlay previews")
    parser.add_argument("--preview-count", type=int, default=3, help="Number of maps to render alignment overlay previews for")
    parser.add_argument("--min-match-score", type=float, default=0.50, help="Skip source images with matchScore below this threshold (default: 0.50)")
    parser.add_argument("--no-auto-bump", action="store_true", help="Disable automatic -r2/-r3 version bump when overwriting an existing route archive")
    parser.add_argument("--skip-client-verify", action="store_true", help="Skip post-build production ImportedResourceService verification")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing output file")
    args = parser.parse_args(argv)
    summary = build_package(args)
    print(json.dumps({k: v for k, v in summary.items() if k != "matches"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
