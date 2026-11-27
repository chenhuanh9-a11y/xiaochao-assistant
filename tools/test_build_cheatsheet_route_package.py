from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
from PIL import Image

TOOLS_ROOT = Path(__file__).resolve().parent
if str(TOOLS_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOLS_ROOT))

import build_cheatsheet_route_package as builder


class CheatsheetRoutePackageTests(unittest.TestCase):
    def test_extract_three_floors_separates_quadrants_and_transparent_bg(self):
        canvas = np.zeros((800, 1000, 3), dtype=np.uint8)
        # -1 top-left (warm brown)
        canvas[60:260, 80:280] = (90, 125, 180)
        # -2 top-right (blue-gray)
        canvas[80:280, 560:860] = (165, 115, 95)
        # -3 bottom-right (warm brown)
        canvas[440:720, 520:840] = (90, 125, 180)
        # White title text bottom-left (should be ignored as achromatic)
        canvas[560:640, 80:260] = (240, 240, 240)

        floors = builder._extract_three_floors(canvas)
        self.assertEqual(set(floors.keys()), {"-1", "-2", "-3"})
        for fid in ("-1", "-2", "-3"):
            self.assertGreater(int(floors[fid]["silhouette"].sum()), 1000)

    def test_cutout_with_structure_mask_removes_interior_black_hole(self):
        # Ring-shaped map with a large enclosed black hole in the center
        crop_bgr = np.zeros((200, 200, 3), dtype=np.uint8)
        ref_mask = np.zeros((200, 200), dtype=np.uint8)
        crop_bgr[20:180, 20:180] = (90, 125, 180)
        crop_bgr[60:140, 60:140] = (0, 0, 0)  # big interior courtyard hole
        ref_mask[20:180, 20:180] = 1
        ref_mask[60:140, 60:140] = 0
        # Bright yellow label sitting right outside wall
        crop_bgr[188:196, 80:110] = (0, 230, 255)
        keep_mask = np.ones((200, 200), dtype=bool)
        identity = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0, 0, 1]]

        rgba = builder._cutout_with_structure_mask(crop_bgr, keep_mask, identity, ref_mask)
        self.assertEqual(int(rgba[100, 100, 3]), 0, "interior black hole must be transparent")
        self.assertEqual(int(rgba[0, 0, 3]), 0, "exterior black must be transparent")
        self.assertEqual(int(rgba[30, 100, 3]), 255, "map body must be opaque")
        self.assertEqual(int(rgba[192, 95, 3]), 255, "bright label near wall must be preserved")

    def test_register_floor_affine_and_compress_preserves_mapping(self):
        ref = np.zeros((400, 400), dtype=np.uint8)
        ref[80:280, 100:300] = 1
        src = np.zeros((200, 200), dtype=np.uint8)
        src[20:120, 30:130] = 1

        matrix, iou = builder._register_floor_affine(src, ref)
        self.assertGreater(iou, 0.98)
        # Map source top-left corner (30, 20) -> should land near (100, 80)
        rx = matrix[0][0] * 30 + matrix[0][2]
        ry = matrix[1][1] * 20 + matrix[1][2]
        self.assertAlmostEqual(rx, 100.0, delta=3.0)
        self.assertAlmostEqual(ry, 80.0, delta=3.0)

        rgba = np.zeros((200, 200, 4), dtype=np.uint8)
        rgba[20:120, 30:130] = (180, 125, 90, 255)
        with tempfile.TemporaryDirectory() as td:
            out_png = Path(td) / "floor.png"
            m2, nbytes = builder._compress_rgba_png(rgba, matrix, out_png, max_dim=100, quantize_colors=64)
            self.assertGreater(nbytes, 0)
            with Image.open(out_png) as im:
                self.assertEqual(im.mode, "RGBA")
                self.assertEqual(im.size, (100, 100))
            # (15, 10) in downscaled 100x100 image maps to same (100, 80) in reference
            rx2 = m2[0][0] * 15 + m2[0][2]
            ry2 = m2[1][1] * 10 + m2[1][2]
            self.assertAlmostEqual(rx2, rx, delta=0.5)
            self.assertAlmostEqual(ry2, ry, delta=0.5)

    def test_solve_assignment_finds_optimal_one_to_one(self):
        scores = np.array([
            [0.92, 0.40, 0.30],
            [0.35, 0.88, 0.45],
            [0.20, 0.42, 0.95],
        ])
        self.assertEqual(builder._solve_assignment(scores), [0, 1, 2])


if __name__ == "__main__":
    unittest.main()
