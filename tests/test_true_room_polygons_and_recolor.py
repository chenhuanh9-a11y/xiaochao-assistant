"""Tests for true game room polygons, room highlight contours, and base map recoloring."""
import gzip
import json
from pathlib import Path
import unittest

import numpy as np
from PIL import Image

from custom_maps import recolor_base_image
from imported_structure_route_library import ImportedStructureRouteLibrary, _WalkableFloor


class TrueRoomPolygonsTests(unittest.TestCase):
    def _load_s1_107001_b1(self):
        gz_path = Path(__file__).resolve().parents[1] / "app" / "s1_room_polygons.json.gz"
        self.assertTrue(gz_path.is_file(), "bundled s1_room_polygons.json.gz must exist")
        with gzip.open(gz_path, "rt", encoding="utf-8") as fh:
            doc = json.load(fh)
        parsed = ImportedStructureRouteLibrary._parse_room_polygons_doc(
            doc, season="s1", mode="nightmare"
        )
        self.assertIn(("107001", "-1"), parsed)
        return parsed[("107001", "-1")]

    def test_true_rooms_pick_contour_and_mask(self):
        floor_data = self._load_s1_107001_b1()
        wf = _WalkableFloor((floor_data["width"], floor_data["height"]), None, true_rooms=floor_data)
        self.assertTrue(wf.has_true_rooms)

        # Pick inside a real room (r-47 矿工工作间 center [599, 629])
        picked = wf.pick_target(599.0, 629.0)
        self.assertIsNotNone(picked)
        kind, rid, _center = picked
        self.assertEqual(kind, "room")
        self.assertEqual(rid, "r-47")

        contour = wf.room_contour_at(599.0, 629.0, room=rid)
        self.assertGreaterEqual(len(contour), 4)

        # Pick in a corridor / outside any room -> via point and empty contour (no fake diamond)
        corridor_pick = wf.pick_target(10.0, 10.0)
        self.assertIsNotNone(corridor_pick)
        self.assertEqual(corridor_pick[0], "via")
        self.assertIsNone(corridor_pick[1])
        self.assertEqual(wf.room_contour_at(10.0, 10.0), [])

        # Room mask marks true room interiors as 255 and outside/corridors as 0
        rmask = wf.room_mask_canvas((floor_data["height"], floor_data["width"]))
        self.assertIsNotNone(rmask)
        self.assertEqual(int(rmask[629, 599]), 255)
        self.assertEqual(int(rmask[10, 10]), 0)

    def test_missing_true_rooms_never_guesses(self):
        wf = _WalkableFloor((400, 400), None, true_rooms=None)
        self.assertFalse(wf.has_true_rooms)
        picked = wf.pick_target(100.0, 100.0)
        self.assertIsNotNone(picked)
        self.assertEqual(picked[0], "via")
        self.assertEqual(wf.room_contour_at(100.0, 100.0), [])
        self.assertIsNone(wf.room_mask_canvas((400, 400)))

    def test_recolor_requires_true_room_mask_and_preserves_vivid_icons(self):
        # Synthetic 60x60 RGBA base map: warm-brown room on left, grey corridor on right,
        # vivid green exit icon at (5, 5), dark wall at (55, 55).
        rgba = np.zeros((60, 60, 4), dtype=np.uint8)
        rgba[:, :30] = (175, 130, 115, 255)   # warm brown room (sat ~0.34)
        rgba[:, 30:] = (110, 120, 135, 255)   # cool grey corridor
        rgba[2:8, 2:8] = (20, 220, 60, 255)   # vivid green door icon
        rgba[52:58, 52:58] = (20, 20, 25, 255)  # dark wall outline
        img = Image.fromarray(rgba, "RGBA")

        # Without room_mask -> returns unchanged original
        unchanged = recolor_base_image(img, None, "outline-dark")
        self.assertTrue(np.array_equal(np.asarray(unchanged), rgba))

        # With true room_mask -> original interior colors & ALL icons are 100% untouched,
        # while room/corridor boundaries get crisp black or white outlines.
        rmask = np.zeros((60, 60), dtype=np.uint8)
        rmask[:, :30] = 255
        outlined_dark = np.asarray(recolor_base_image(img, rmask, "outline-dark"))
        # Original interior room color & corridor color preserved untouched!
        self.assertEqual(tuple(outlined_dark[30, 15]), (175, 130, 115, 255))
        self.assertEqual(tuple(outlined_dark[30, 45]), (110, 120, 135, 255))
        # Vivid green icon preserved untouched!
        self.assertEqual(tuple(outlined_dark[5, 5]), (20, 220, 60, 255))
        # Room boundary pixel (x=29) gets a crisp dark outline, EXCEPT at a doorway opening!
        outlined_with_door = np.asarray(
            recolor_base_image(img, rmask, "outline-dark", doors=[(29, 30, 6)])
        )
        # Solid wall away from doorway (y=15, x=29) has dark outline
        self.assertLess(int(outlined_with_door[15, 29, 0]), int(outlined_with_door[15, 15, 0]) - 80)
        # Doorway center (y=30, x=29) is punched open cleanly -> original pixel untouched!
        self.assertEqual(tuple(outlined_with_door[30, 29]), (175, 130, 115, 255))

        # Light outline draws crisp white along room boundary while preserving interior
        outlined_light = np.asarray(recolor_base_image(img, rmask, "outline-light"))
        self.assertEqual(tuple(outlined_light[30, 15]), (175, 130, 115, 255))
        self.assertGreater(int(outlined_light[30, 29, 0]), int(outlined_light[30, 15, 0]) + 40)

    def test_all_four_modes_room_polygons_bundled(self):
        gz_path = Path(__file__).resolve().parents[1] / "app" / "s1_room_polygons.json.gz"
        with gzip.open(gz_path, "rt", encoding="utf-8") as fh:
            doc = json.load(fh)
        for season, mode, min_floors in (("s0", "nightmare", 60), ("s0", "difficult", 50),
                                         ("s1", "nightmare", 70), ("s1", "difficult", 80)):
            parsed = ImportedStructureRouteLibrary._parse_room_polygons_doc(
                doc, season=season, mode=mode
            )
            self.assertGreaterEqual(len(parsed), min_floors, f"{season}/{mode} coverage too low")
            total_doors = sum(len(fd.get("doors") or ()) for fd in parsed.values())
            self.assertGreater(total_doors, 1000, f"{season}/{mode} doorway openings missing")

    def test_trusted_map_best_effort_accepts_pose_with_localized_extra_structure(self):
        import cv2
        from fast_structure_alignment import prepare, _trusted_map_pose_acceptable

        # Reference map: one 140x140 room
        ref_mask = np.zeros((240, 240), dtype=np.uint8)
        ref_mask[40:180, 40:180] = 255
        prepared = prepare(ref_mask)

        # Observed frame: same room at tx=20, ty=20 PLUS an extra dynamic room protruding on the right
        obs_mask = np.zeros((280, 280), dtype=np.uint8)
        obs_mask[60:200, 60:200] = 255
        obs_mask[90:150, 200:255] = 255  # extra dynamic structure!
        obs_edge = cv2.morphologyEx(obs_mask, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0

        matrix = np.array([[1.0, 0.0, 20.0], [0.0, 1.0, 20.0], [0.0, 0.0, 1.0]], dtype=np.float64)
        rows = [(0.72, 1.0, np.array([20.0, 20.0])), (0.31, 1.0, np.array([80.0, 80.0]))]
        ok, metrics = _trusted_map_pose_acceptable(prepared, {"observed": obs_edge}, rows, matrix)
        self.assertTrue(ok, metrics)
        self.assertGreater(metrics["within6"], 0.55)

        # Badly drifted pose must still be rejected
        bad_matrix = np.array([[1.0, 0.0, 95.0], [0.0, 1.0, 95.0], [0.0, 0.0, 1.0]], dtype=np.float64)
        ok_bad, _ = _trusted_map_pose_acceptable(prepared, {"observed": obs_edge}, rows, bad_matrix)
        self.assertFalse(ok_bad)

    def test_parse_single_package_maps_schema(self):
        doc = {
            "schema": "xingtu-room-polygons-v1",
            "maps": {
                "m1": {
                    "1": {
                        "width": 200,
                        "height": 200,
                        "rooms": [{"id": "r-0", "center": [50, 50], "polygon": [[20, 20], [80, 20], [80, 80], [20, 80]]}],
                    }
                }
            },
        }
        parsed = ImportedStructureRouteLibrary._parse_room_polygons_doc(doc, season="s2", mode="nightmare")
        self.assertIn(("m1", "1"), parsed)
        self.assertEqual(len(parsed[("m1", "1")]["rooms"]), 1)


if __name__ == "__main__":
    unittest.main()
