"""Unit tests for dual-sided wall+interior elimination, scale tightening, and S0 universal recognition."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from structure_observation import (
    explored_interior_mask,
    sample_interior_points,
    has_interior_contradiction,
)
from universal_structure_eliminator import UniversalStructureEliminator
from s1_structure_selection import StructureCatalog
import s1_candidate_purpose as purpose


def _make_rect_map(shape=(260, 260), rects=()):
    mask = np.zeros(shape, dtype=np.uint8)
    for x0, y0, x1, y1 in rects:
        mask[y0:y1, x0:x1] = 255
    return mask


class ExploredInteriorObservationTests(unittest.TestCase):
    def test_explored_interior_mask_erodes_walls_crop_edges_and_anchor(self):
        query = np.zeros((120, 120), dtype=np.uint8)
        query[20:100, 20:100] = 1
        interior = explored_interior_mask(query, (0, 0, 120, 120), margin_px=7, anchor={"center": [60, 60]})
        # Center around anchor must be masked out.
        self.assertEqual(int(interior[60, 60]), 0)
        # Wall boundary pixels must be eroded away.
        self.assertEqual(int(interior[22, 60]), 0)
        # Deep interior away from anchor remains confirmed walkable.
        self.assertEqual(int(interior[35, 35]), 1)
        pts = sample_interior_points(interior, limit=200)
        self.assertGreater(len(pts), 50)

    def test_has_interior_contradiction_requires_coherent_cluster(self):
        # Scattered isolated points must NOT trigger contradiction.
        scattered = np.array([[i * 25, (i % 3) * 25] for i in range(10)], dtype=np.float64)
        self.assertFalse(has_interior_contradiction(scattered, min_points=10, min_span_px=14))
        # Coherent cluster inside wall/void triggers contradiction.
        cluster = np.array([[40 + (i % 5) * 4, 40 + (i // 5) * 4] for i in range(15)], dtype=np.float64)
        self.assertTrue(has_interior_contradiction(cluster, min_points=10, min_span_px=14))


class UniversalStructureEliminatorTests(unittest.TestCase):
    def _build_two_map_engine(self):
        # Map A: main room (40..160, 40..140) + right wing (160..230, 65..115)
        mask_a = _make_rect_map((260, 260), [(40, 40, 160, 140), (160, 65, 230, 115)])
        # Map B: identical main room (40..160, 40..140) + solid wall where Map A has right wing,
        # plus a bottom wing (65..115, 140..220) instead.
        mask_b = _make_rect_map((260, 260), [(40, 40, 160, 140), (65, 140, 115, 220)])
        refs = {
            "map_a": SimpleNamespace(clean_mask=mask_a, metadata={}),
            "map_b": SimpleNamespace(clean_mask=mask_b, metadata={}),
        }
        pack = SimpleNamespace(
            mode="nightmare",
            floors=("1",),
            by_id={"map_a": SimpleNamespace(name="Map A"), "map_b": SimpleNamespace(name="Map B")},
        )
        engine = SimpleNamespace(
            pack=pack,
            qt_season="s0",
            qt_shared_provider=lambda profile, mid, floor: refs.get(mid),
            qt_fast_structure_source=None,
            qt_resource_read_scope=None,
            _qt_grid_runtime=None,
        )
        catalog = StructureCatalog("s0", "nightmare", "test-s0-res-key", ("map_a", "map_b"), ("1",))
        return engine, catalog, mask_a, mask_b

    def test_dual_sided_eliminator_eliminates_conflicting_map_with_interior_and_wall(self):
        from fast_structure_alignment import prepare as prepare_fast

        engine, catalog, mask_a, mask_b = self._build_two_map_engine()
        eliminator = UniversalStructureEliminator(engine, catalog)

        # Render Map A at scale=1.0, tx=20, ty=20 on a 320x320 client frame.
        frame = np.zeros((320, 320, 3), dtype=np.uint8)
        query = np.zeros((320, 320), dtype=np.uint8)
        query[20:280, 20:280] = (mask_a > 0).astype(np.uint8)
        edge = (cv2.morphologyEx(query, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0)
        ctx = {
            "query": query,
            "observationBounds": (40, 40, 260, 200),
            "observed": edge,
        }

        def fake_poses(frame_in, context_in, prepared_in, coarse, points, *, scale_hint, cancelled):
            return [(0.9, 1.0, np.array([20.0, 20.0], dtype=np.float64))]

        with patch("single_map_structure.current_geometry", return_value=ctx), \
             patch("single_map_structure.current_part", return_value=edge), \
             patch("structure_observation.observed_wall_fragment_edges", return_value=edge), \
             patch("fast_structure_alignment.load_prepared",
                   side_effect=lambda ref, **kw: prepare_fast(ref.clean_mask)), \
             patch.object(eliminator, "_candidate_poses", side_effect=fake_poses):
            report = eliminator.prepare(frame, ("map_a", "map_b"), "1", cancelled=lambda: False, scale_hint=1.0)

        self.assertTrue(report["coordinateVerified"], report)
        self.assertEqual(report["contradictedMapIds"], ["map_b"])
        self.assertEqual(report["unknownMapIds"], ["map_a"])
        checks_by_id = {c["mapId"]: c for c in report["candidateChecks"]}
        self.assertFalse(checks_by_id["map_a"]["explicitContradiction"])
        self.assertTrue(checks_by_id["map_b"]["explicitContradiction"])
        self.assertIn("interior", checks_by_id["map_b"]["contradictionKind"])

    def test_hinted_scale_cannot_drop_a_map_the_full_search_still_supports(self):
        engine, catalog, mask_a, _mask_b = self._build_two_map_engine()
        eliminator = UniversalStructureEliminator(engine, catalog)
        frame = np.zeros((320, 320, 3), dtype=np.uint8)
        ctx = {"query": np.zeros((320, 320), np.uint8), "observationBounds": (40, 40, 260, 200),
               "observed": np.zeros((320, 320), np.uint8)}
        calls = []

        def scripted(_frame, _context, ids, _floor, *_args, scale_hint, cancelled, observed_door=None):
            calls.append((scale_hint, tuple(ids)))
            def row(mid, contradicted):
                return dict(mapId=mid, explicitContradiction=contradicted,
                            contradictionKind="wall" if contradicted else "none")
            if scale_hint == 2.0:
                # Stale zoom: the lookalike fits and the true map does not.
                return (["map_b"], ["map_a"], [row("map_a", True), row("map_b", False)], False)
            # Unrestricted search still supports the true map.
            compatible = [mid for mid in ids if mid == "map_a"]
            contradicted = [mid for mid in ids if mid != "map_a"]
            return (compatible, contradicted,
                    [row(mid, mid != "map_a") for mid in ids], False)

        with patch("single_map_structure.current_geometry", return_value=ctx), \
             patch("single_map_structure.current_part", return_value=ctx["observed"]), \
             patch("structure_observation.observed_wall_fragment_edges", return_value=ctx["observed"]), \
             patch("structure_observation.explored_interior_mask", return_value=np.zeros((320, 320), np.uint8)), \
             patch("structure_observation.sample_interior_points", return_value=np.zeros((0, 2))), \
             patch("fast_structure_alignment.sample_edges", return_value=np.zeros((40, 2), np.float32)), \
             patch.object(eliminator, "_evaluate_pool", side_effect=scripted):
            report = eliminator.prepare(frame, ("map_a", "map_b"), "1",
                                        cancelled=lambda: False, scale_hint=2.0)

        self.assertTrue(report["coordinateVerified"], report)
        self.assertIn("map_a", report["unknownMapIds"])
        self.assertNotIn("map_a", report["contradictedMapIds"])
        self.assertEqual(calls[0][0], 2.0)
        self.assertIn((None, ("map_a",)), calls)
        # The hint-supported lookalike is not deleted by the rescue pass.
        self.assertIn("map_b", report["unknownMapIds"])
        self.assertEqual(report["contradictedMapIds"], [])

    def test_hint_that_rejects_every_map_still_uses_one_full_retry(self):
        engine, catalog, _mask_a, _mask_b = self._build_two_map_engine()
        eliminator = UniversalStructureEliminator(engine, catalog)
        frame = np.zeros((320, 320, 3), dtype=np.uint8)
        ctx = {"query": np.zeros((320, 320), np.uint8), "observationBounds": (40, 40, 260, 200),
               "observed": np.zeros((320, 320), np.uint8)}
        calls = []

        def scripted(_frame, _context, ids, _floor, *_args, scale_hint, cancelled, observed_door=None):
            calls.append((scale_hint, tuple(ids)))
            if scale_hint == 2.0:
                return ([], list(ids), [dict(mapId=mid, explicitContradiction=True) for mid in ids], False)
            return (["map_a"], ["map_b"], [
                dict(mapId="map_a", explicitContradiction=False),
                dict(mapId="map_b", explicitContradiction=True),
            ], False)

        with patch("single_map_structure.current_geometry", return_value=ctx), \
             patch("single_map_structure.current_part", return_value=ctx["observed"]), \
             patch("structure_observation.observed_wall_fragment_edges", return_value=ctx["observed"]), \
             patch("structure_observation.explored_interior_mask", return_value=np.zeros((320, 320), np.uint8)), \
             patch("structure_observation.sample_interior_points", return_value=np.zeros((0, 2))), \
             patch("fast_structure_alignment.sample_edges", return_value=np.zeros((40, 2), np.float32)), \
             patch.object(eliminator, "_evaluate_pool", side_effect=scripted):
            report = eliminator.prepare(frame, ("map_a", "map_b"), "1",
                                        cancelled=lambda: False, scale_hint=2.0)

        self.assertEqual(calls, [(2.0, ("map_a", "map_b")), (None, ("map_a", "map_b"))])
        self.assertEqual(report["contradictedMapIds"], ["map_b"])
        self.assertEqual(report["unknownMapIds"], ["map_a"])

    def test_full_pool_zero_compatible_stays_unknown_while_narrowed_pool_recovers(self):
        from fast_structure_alignment import prepare as prepare_fast

        engine, catalog, mask_a, _ = self._build_two_map_engine()
        eliminator = UniversalStructureEliminator(engine, catalog)
        frame = np.zeros((320, 320, 3), dtype=np.uint8)
        query = np.zeros((320, 320), dtype=np.uint8)
        query[60:240, 60:240] = 1
        edge = (cv2.morphologyEx(query, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0)
        ctx = {"query": query, "observationBounds": (60, 60, 240, 240), "observed": edge}

        with patch("single_map_structure.current_geometry", return_value=ctx), \
             patch("single_map_structure.current_part", return_value=edge), \
             patch("structure_observation.observed_wall_fragment_edges", return_value=edge), \
             patch("fast_structure_alignment.load_prepared",
                   side_effect=lambda ref, **kw: prepare_fast(ref.clean_mask)), \
             patch.object(eliminator, "_candidate_poses",
                          return_value=[(0.2, 1.0, np.array([500.0, 500.0], dtype=np.float64))]):
            # Full pool with 0 compatible must stay unknown (never wipe out all candidates).
            full_report = eliminator.prepare(frame, ("map_a", "map_b"), "1", cancelled=lambda: False)
            self.assertFalse(full_report["coordinateVerified"])
            self.assertEqual(full_report["reason"], "universal-no-compatible-candidate")
            # Noisy frame where NO map in the catalog matches must NOT roll back a narrowed pool.
            noisy_narrow = eliminator.prepare(frame, ("map_b",), "1", cancelled=lambda: False)
            self.assertFalse(noisy_narrow["coordinateVerified"])
            self.assertEqual(noisy_narrow["reason"], "universal-no-compatible-candidate")

        # Genuine conflict: frame actually matches map_a (outside narrowed pool ("map_b",)).
        query_a = np.zeros((320, 320), dtype=np.uint8)
        query_a[20:280, 20:280] = (mask_a > 0).astype(np.uint8)
        edge_a = (cv2.morphologyEx(query_a, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0)
        ctx_a = {"query": query_a, "observationBounds": (60, 60, 240, 240), "observed": edge_a}
        with patch("single_map_structure.current_geometry", return_value=ctx_a), \
             patch("single_map_structure.current_part", return_value=edge_a), \
             patch("structure_observation.observed_wall_fragment_edges", return_value=edge_a), \
             patch("fast_structure_alignment.load_prepared",
                   side_effect=lambda ref, **kw: prepare_fast(ref.clean_mask)), \
             patch.object(eliminator, "_candidate_poses",
                          return_value=[(0.95, 1.0, np.array([20.0, 20.0], dtype=np.float64))]):
            narrow_report = eliminator.prepare(frame, ("map_b",), "1", cancelled=lambda: False)
            self.assertFalse(narrow_report["coordinateVerified"])
            self.assertEqual(narrow_report["reason"], "coordinate-or-catalogue-conflict")

    def test_door_anchor_eliminates_identical_wall_rival_and_falls_back_when_no_door_or_noisy(self):
        from fast_structure_alignment import prepare as prepare_fast

        # Two maps with IDENTICAL walls, differing ONLY by F2 side-door position/direction.
        shared_mask = _make_rect_map((260, 260), [(40, 40, 200, 180)])
        refs = {
            "map_east": SimpleNamespace(clean_mask=shared_mask, metadata={}),
            "map_west": SimpleNamespace(clean_mask=shared_mask, metadata={}),
        }
        pack = SimpleNamespace(
            mode="nightmare",
            floors=("2",),
            by_id={"map_east": SimpleNamespace(name="East"), "map_west": SimpleNamespace(name="West")},
        )
        live_obs = [
            dict(
                icon=dict(center=[215.0, 130.0], size=[24, 24], score=0.92),
                reliable=True,
                direction=dict(
                    reliable=True,
                    localRectangleAccepted=True,
                    direction="右",
                    rectangleBounds=(60, 60, 220, 200),
                ),
            )
        ]
        side_identity = SimpleNamespace(
            entries=[({"mapId": "map_east", "floor": "2", "unit": 60.0}, None, None, None),
                     ({"mapId": "map_west", "floor": "2", "unit": 60.0}, None, None, None)],
            side_doors={
                "map_east": {"floor": "2", "boundaryCenter": [200.0, 110.0], "outwardDirection": "E"},
                "map_west": {"floor": "2", "boundaryCenter": [40.0, 110.0], "outwardDirection": "W"},
            },
            passports=[],
            _entry_observations=lambda frame, context=None: list(live_obs),
        )
        engine = SimpleNamespace(
            pack=pack,
            qt_season="s0",
            qt_shared_provider=lambda profile, mid, floor: refs.get(mid),
            qt_fast_structure_source=None,
            qt_resource_read_scope=None,
            _qt_grid_runtime=None,
            side_entry_identity=side_identity,
        )
        catalog = StructureCatalog("s0", "nightmare", "test-door-key", ("map_east", "map_west"), ("2",))
        eliminator = UniversalStructureEliminator(engine, catalog)

        frame = np.zeros((320, 320, 3), dtype=np.uint8)
        query = np.zeros((320, 320), dtype=np.uint8)
        query[20:280, 20:280] = (shared_mask > 0).astype(np.uint8)
        edge = (cv2.morphologyEx(query, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0)
        ctx = {"query": query, "observationBounds": (60, 60, 220, 200), "observed": edge}

        def fake_poses(frame_in, context_in, prepared_in, coarse, points, *, scale_hint, cancelled):
            # scale=1.0, tx=20, ty=20 maps [200, 110] -> [220, 130], matching rectangleBounds right edge [220, 130].
            return [(0.95, 1.0, np.array([20.0, 20.0], dtype=np.float64))]

        with patch("single_map_structure.current_geometry", return_value=ctx), \
             patch("single_map_structure.current_part", return_value=edge), \
             patch("structure_observation.observed_wall_fragment_edges", return_value=edge), \
             patch("fast_structure_alignment.load_prepared",
                   side_effect=lambda ref, **kw: prepare_fast(ref.clean_mask)), \
             patch.object(eliminator, "_candidate_poses", side_effect=fake_poses):
            # 1) Reliable East door eliminates map_west and keeps map_east.
            report = eliminator.prepare(frame, ("map_east", "map_west"), "2", cancelled=lambda: False, scale_hint=1.0)
            self.assertTrue(report["coordinateVerified"], report)
            self.assertEqual(report["unknownMapIds"], ["map_east"])
            self.assertEqual(report["contradictedMapIds"], ["map_west"])
            self.assertTrue(report["coordinateEvidence"]["doorCheckUsed"])
            self.assertEqual(report["coordinateEvidence"]["doorObservedDirection"], "E")
            self.assertEqual(report["coordinateEvidence"]["doorEliminatedCount"], 1)
            checks_by_id = {c["mapId"]: c for c in report["candidateChecks"]}
            self.assertEqual(checks_by_id["map_west"]["contradictionKind"], "door")

            # 2) No detected door -> gracefully falls back to pure wall check (both stay compatible).
            live_obs.clear()
            no_door_report = eliminator.prepare(frame, ("map_east", "map_west"), "2", cancelled=lambda: False, scale_hint=1.0)
            self.assertTrue(no_door_report["coordinateVerified"])
            self.assertEqual(set(no_door_report["unknownMapIds"]), {"map_east", "map_west"})
            self.assertFalse(no_door_report["coordinateEvidence"]["doorCheckUsed"])

            # 3) Noisy/impossible North door that kills every structurally valid map -> safe fallback to structure.
            live_obs.append(dict(
                icon=dict(center=[140.0, 65.0], size=[24, 24], score=0.90),
                reliable=True,
                direction=dict(
                    reliable=True,
                    localRectangleAccepted=True,
                    direction="上",
                    rectangleBounds=(60, 60, 220, 200),
                ),
            ))
            noisy_report = eliminator.prepare(frame, ("map_east", "map_west"), "2", cancelled=lambda: False, scale_hint=1.0)
            self.assertTrue(noisy_report["coordinateVerified"])
            self.assertEqual(set(noisy_report["unknownMapIds"]), {"map_east", "map_west"})
            self.assertTrue(noisy_report["coordinateEvidence"]["doorFallback"])
            self.assertFalse(noisy_report["coordinateEvidence"]["doorCheckUsed"])

    def test_door_passport_eliminates_mismatched_candidate(self):
        from fast_structure_alignment import prepare as prepare_fast

        shared_mask = _make_rect_map((260, 260), [(40, 40, 200, 180)])
        refs = {
            "map_s": SimpleNamespace(clean_mask=shared_mask, metadata={}),
            "map_n": SimpleNamespace(clean_mask=shared_mask, metadata={}),
        }
        pack = SimpleNamespace(
            mode="difficult",
            floors=("1",),
            by_id={"map_s": SimpleNamespace(name="S"), "map_n": SimpleNamespace(name="N")},
        )
        live_obs = [
            dict(
                icon=dict(center=[140.0, 195.0], size=[24, 24], score=0.91),
                reliable=True,
                direction=dict(
                    reliable=True,
                    localRectangleAccepted=True,
                    direction="下",
                    rectangleBounds=(60, 60, 220, 200),
                ),
            )
        ]
        side_identity = SimpleNamespace(
            entries=[],
            side_doors={},
            passports=[
                {"mapId": "map_s", "floor": "1", "center": [120.0, 175.0], "unit": 60.0,
                 "outwardDirections": ["S"], "directionKnown": True, "family": "side"},
                {"mapId": "map_n", "floor": "1", "center": [120.0, 45.0], "unit": 60.0,
                 "outwardDirections": ["N"], "directionKnown": True, "family": "side"},
            ],
            _entry_observations=lambda frame, context=None: list(live_obs),
        )
        engine = SimpleNamespace(
            pack=pack,
            qt_season="s0",
            qt_shared_provider=lambda profile, mid, floor: refs.get(mid),
            qt_fast_structure_source=None,
            qt_resource_read_scope=None,
            _qt_grid_runtime=None,
            side_entry_identity=side_identity,
        )
        catalog = StructureCatalog("s0", "difficult", "test-passport-key", ("map_s", "map_n"), ("1",))
        eliminator = UniversalStructureEliminator(engine, catalog)

        frame = np.zeros((320, 320, 3), dtype=np.uint8)
        query = np.zeros((320, 320), dtype=np.uint8)
        query[20:280, 20:280] = (shared_mask > 0).astype(np.uint8)
        edge = (cv2.morphologyEx(query, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0)
        ctx = {"query": query, "observationBounds": (60, 60, 220, 200), "observed": edge}

        with patch("single_map_structure.current_geometry", return_value=ctx), \
             patch("single_map_structure.current_part", return_value=edge), \
             patch("structure_observation.observed_wall_fragment_edges", return_value=edge), \
             patch("fast_structure_alignment.load_prepared",
                   side_effect=lambda ref, **kw: prepare_fast(ref.clean_mask)), \
             patch.object(eliminator, "_candidate_poses",
                          return_value=[(0.95, 1.0, np.array([20.0, 20.0], dtype=np.float64))]):
            report = eliminator.prepare(frame, ("map_s", "map_n"), "1", cancelled=lambda: False, scale_hint=1.0)
            self.assertTrue(report["coordinateVerified"], report)
            self.assertEqual(report["unknownMapIds"], ["map_s"])
            self.assertEqual(report["contradictedMapIds"], ["map_n"])
            self.assertTrue(report["coordinateEvidence"]["doorCheckUsed"])
            self.assertEqual(report["coordinateEvidence"]["doorObservedDirection"], "S")

    def test_door_direction_prefilter_and_direct_seeding_locks_without_full_search(self):
        """Door-direction pre-filter skips incompatible maps and door-anchored seeding
        locks the true map even when chain/grid _candidate_poses returns empty."""
        from fast_structure_alignment import prepare as prepare_fast
        from universal_structure_eliminator import UniversalStructureEliminator

        # map_good has an E-facing room matching the query; map_same_dir_bad has a
        # different room shape with an E door; map_wrong_dir has a W door.
        mask_good = np.zeros((260, 260), dtype=np.uint8)
        mask_good[80:140, 120:200] = 255
        mask_bad_same_dir = np.zeros((260, 260), dtype=np.uint8)
        mask_bad_same_dir[20:240, 180:200] = 255  # vertical bar, clashes with horizontal query
        mask_wrong_dir = np.zeros((260, 260), dtype=np.uint8)
        mask_wrong_dir[80:140, 120:200] = 255

        refs = {
            "map_good": SimpleNamespace(clean_mask=mask_good),
            "map_same_dir_bad": SimpleNamespace(clean_mask=mask_bad_same_dir),
            "map_wrong_dir": SimpleNamespace(clean_mask=mask_wrong_dir),
        }
        provider_calls = []

        def tracked_provider(profile, mid, floor):
            provider_calls.append(mid)
            return refs.get(mid)

        # Observed doorway: East-facing, corridor height 60px (matches unit=60 -> scale=1.0),
        # rectangleBounds=(140, 100, 220, 160) -> right edge center [220, 130], icon [210, 130].
        live_obs = [
            dict(
                icon=dict(center=[210.0, 130.0], size=[24, 24], score=0.92),
                reliable=True,
                direction=dict(
                    reliable=True,
                    localRectangleAccepted=True,
                    direction="右",
                    rectangleBounds=(140, 100, 220, 160),
                ),
            )
        ]
        side_identity = SimpleNamespace(
            entries=[],
            side_doors={},
            passports=[
                {"mapId": "map_good", "floor": "1", "center": [190.0, 110.0], "unit": 60.0,
                 "directionKnown": True, "outwardDirections": ["E"]},
                {"mapId": "map_same_dir_bad", "floor": "1", "center": [190.0, 110.0], "unit": 60.0,
                 "directionKnown": True, "outwardDirections": ["E"]},
                {"mapId": "map_wrong_dir", "floor": "1", "center": [190.0, 110.0], "unit": 60.0,
                 "directionKnown": True, "outwardDirections": ["W"]},
            ],
            _entry_observations=lambda frame, context=None: list(live_obs),
        )
        engine = SimpleNamespace(
            pack=SimpleNamespace(mode="difficult", floors=("1",), by_id={k: SimpleNamespace(name=k) for k in refs}),
            qt_season="s0",
            qt_shared_provider=tracked_provider,
            qt_fast_structure_source=None,
            qt_resource_read_scope=None,
            _qt_grid_runtime=None,
            side_entry_identity=side_identity,
        )
        catalog = StructureCatalog("s0", "difficult", "test-door-fast", tuple(refs.keys()), ("1",))
        eliminator = UniversalStructureEliminator(engine, catalog)

        frame = np.zeros((320, 320, 3), dtype=np.uint8)
        query = np.zeros((320, 320), dtype=np.uint8)
        query[20:280, 20:280] = (mask_good > 0).astype(np.uint8)  # scale=1.0, tx=20, ty=20
        edge = (cv2.morphologyEx(query, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0)
        ctx = {"query": query, "observationBounds": (140, 100, 220, 160), "observed": edge}

        candidate_pose_calls = []

        def empty_candidate_poses(*args, **kwargs):
            candidate_pose_calls.append(True)
            return []

        with patch("single_map_structure.current_geometry", return_value=ctx), \
             patch("single_map_structure.current_part", return_value=edge), \
             patch("structure_observation.observed_wall_fragment_edges", return_value=edge), \
             patch("fast_structure_alignment.load_prepared",
                   side_effect=lambda ref, **kw: prepare_fast(ref.clean_mask)), \
             patch.object(eliminator, "_candidate_poses", side_effect=empty_candidate_poses):
            report = eliminator.prepare(
                frame, tuple(refs.keys()), "1", cancelled=lambda: False, scale_hint=None
            )
            self.assertTrue(report["coordinateVerified"], report)
            # Locks map_good alone even though _candidate_poses returned []!
            self.assertEqual(report["unknownMapIds"], ["map_good"])
            self.assertEqual(set(report["contradictedMapIds"]), {"map_same_dir_bad", "map_wrong_dir"})
            # map_wrong_dir was skipped before even loading its structure reference!
            self.assertNotIn("map_wrong_dir", provider_calls)
            # map_good matched via door seed directly, so _candidate_poses was NOT called for map_good
            # (only once for map_same_dir_bad fallback).
            self.assertEqual(len(candidate_pose_calls), 1)

    def test_main_door_icon_without_narrow_rectangle_still_locks_via_door_seeding(self):
        """A single high-confidence main-door icon (localRectangleAccepted=False) still
        triggers door-direction pre-filter and direct door-anchored pose seeding."""
        from fast_structure_alignment import prepare as prepare_fast
        from universal_structure_eliminator import UniversalStructureEliminator

        mask_good = np.zeros((260, 260), dtype=np.uint8)
        mask_good[80:160, 100:200] = 255
        mask_wrong_dir = np.zeros((260, 260), dtype=np.uint8)
        mask_wrong_dir[80:160, 100:200] = 255

        refs = {
            "map_main_south": SimpleNamespace(clean_mask=mask_good),
            "map_main_north": SimpleNamespace(clean_mask=mask_wrong_dir),
        }
        provider_calls = []

        def tracked_provider(profile, mid, floor):
            provider_calls.append(mid)
            return refs.get(mid)

        # Wide lobby main door: localRectangleAccepted=False, icon score=0.88, direction='下' (S).
        live_obs = [
            dict(
                icon=dict(center=[170.0, 170.0], size=[24, 24], score=0.88),
                reliable=True,
                direction=dict(
                    reliable=True,
                    localRectangleAccepted=False,
                    direction="下",
                ),
            )
        ]
        side_identity = SimpleNamespace(
            entries=[],
            side_doors={},
            passports=[
                {"mapId": "map_main_south", "floor": "1", "center": [150.0, 150.0], "unit": 60.0,
                 "family": "main", "directionKnown": True, "outwardDirections": ["S"]},
                {"mapId": "map_main_north", "floor": "1", "center": [150.0, 150.0], "unit": 60.0,
                 "family": "main", "directionKnown": True, "outwardDirections": ["N"]},
            ],
            _entry_observations=lambda frame, context=None: list(live_obs),
        )
        engine = SimpleNamespace(
            pack=SimpleNamespace(mode="nightmare", floors=("1",), by_id={k: SimpleNamespace(name=k) for k in refs}),
            qt_season="s0",
            qt_shared_provider=tracked_provider,
            qt_fast_structure_source=None,
            qt_resource_read_scope=None,
            _qt_grid_runtime=None,
            side_entry_identity=side_identity,
        )
        catalog = StructureCatalog("s0", "nightmare", "test-main-door-icon", tuple(refs.keys()), ("1",))
        eliminator = UniversalStructureEliminator(engine, catalog)

        frame = np.zeros((320, 320, 3), dtype=np.uint8)
        query = np.zeros((320, 320), dtype=np.uint8)
        query[20:280, 20:280] = (mask_good > 0).astype(np.uint8)  # scale=1.0, tx=20, ty=20
        edge = (cv2.morphologyEx(query, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0)
        ctx = {"query": query, "observationBounds": (120, 100, 220, 180), "observed": edge}

        with patch("single_map_structure.current_geometry", return_value=ctx), \
             patch("single_map_structure.current_part", return_value=edge), \
             patch("structure_observation.observed_wall_fragment_edges", return_value=edge), \
             patch("fast_structure_alignment.load_prepared",
                   side_effect=lambda ref, **kw: prepare_fast(ref.clean_mask)), \
             patch.object(eliminator, "_candidate_poses", return_value=[]):
            report = eliminator.prepare(
                frame, tuple(refs.keys()), "1", cancelled=lambda: False, scale_hint=1.0
            )
            self.assertTrue(report["coordinateVerified"], report)
            self.assertEqual(report["unknownMapIds"], ["map_main_south"])
            self.assertEqual(report["contradictedMapIds"], ["map_main_north"])
            self.assertNotIn("map_main_north", provider_calls)


class S0UniversalRuntimeActivationTests(unittest.TestCase):
    def test_s0_activates_universal_pool_only_when_engine_exposes_universal_hooks_and_auto_mode(self):
        from client_live_runtime import LiveRuntime
        from test_s1_manual_floor_runtime import CurrentFixtureCapture

        s0_pack = SimpleNamespace(
            mode="nightmare",
            floors=("1",),
            by_id={"m1": SimpleNamespace(name="M1")},
        )
        universal_engine = SimpleNamespace(
            pack=s0_pack,
            identity_floors=("1",),
            qt_season="s0",
            qt_s1_structure_scan=lambda *a, **kw: {},
            qt_s1_private_coordinate_prepare=lambda *a, **kw: {},
        )
        legacy_engine = SimpleNamespace(
            pack=s0_pack,
            identity_floors=("1",),
            qt_season="s0",
        )

        # 1) Universal S0 engine activates pool lock in auto mode, disables in manual mode.
        rt = LiveRuntime(
            engine_factories={"nightmare": lambda: universal_engine},
            capture_provider=CurrentFixtureCapture(),
            evidence_kind="live-client-capture",
            s1_candidate_purpose=purpose._NATIVE_S1_PRODUCTION_CANDIDATE,
        )
        self.addCleanup(rt.shutdown)
        rt._season = "s0"
        rt._engine = universal_engine
        rt.configure_settings({"mapSelectionMode": "auto", "manualMapLock": False})
        self.assertTrue(rt._uses_universal_structure_recognition())
        self.assertTrue(rt._s1_provisional_enabled())
        self.assertTrue(rt._identity_fields()["usesCandidatePoolLock"])
        # Switching to manual mode disables universal pool so manual picker works normally.
        rt.configure_settings({"mapSelectionMode": "manual", "manualMapLock": False})
        self.assertFalse(rt._uses_universal_structure_recognition())
        self.assertFalse(rt._s1_provisional_enabled())

        # 2) Legacy mock S0 engine without universal hooks keeps legacy S0 behavior.
        rt._engine = legacy_engine
        rt.configure_settings({"mapSelectionMode": "auto", "manualMapLock": False})
        self.assertFalse(rt._uses_universal_structure_recognition())
        self.assertFalse(rt._s1_provisional_enabled())


class SteadyPriorTieBreakerTests(unittest.TestCase):
    def test_prior_offset_breaks_symmetric_room_tie_only_when_trusted_and_unambiguous(self):
        import idvb0059_steady as steady

        # Build a map with TWO identical L-shaped rooms 500px apart (symmetric Floor -3).
        mask = np.zeros((400, 960), dtype=np.uint8)
        # Room A around x=80..240, y=100..280
        mask[100:220, 80:220] = 255
        mask[200:280, 140:240] = 255
        # Room B identical, shifted +500px in x (x=580..740, y=100..280)
        mask[100:220, 580:720] = 255
        mask[200:280, 640:740] = 255
        ref = SimpleNamespace(clean_mask=mask, unknown_mask=None, metadata={"mapId": "sym", "floor": "-3"})

        # Build an observation matching Room A at scale=1.0, offset=(120, 80) -> Room A sits at x=200..360, y=180..360
        obs_mask = np.zeros((600, 800), dtype=np.uint8)
        obs_mask[180:300, 200:340] = 255
        obs_mask[280:360, 260:360] = 255
        edges = cv2.Canny(obs_mask, 50, 150)
        ys, xs = np.nonzero(edges)
        idx = np.linspace(0, len(xs) - 1, min(120, len(xs)), dtype=int)
        pts = np.stack([xs[idx] - 180, ys[idx] - 160], axis=1).astype(np.int32)
        valid_mask = np.full((240, 240), 255, dtype=np.uint8)
        obs_edges = np.zeros((240, 240), dtype=np.uint8)
        obs_edges[ys - 160, xs - 180] = 255
        obs = steady.Observation(
            origin=(180, 160),
            valid_mask=valid_mask,
            observed_edges=obs_edges,
            proposal_edges=obs_edges,
            points=pts,
        )
        prep = steady.prepare(ref)
        # Room A true offset is (120, 80); Room B lookalike offset is (-380, 80) (500px away).
        off_a = np.array([120.0, 80.0])
        off_b = np.array([-380.0, 80.0])

        # 1) Without prior_offset -> tied symmetry must reject with ApertureMarginBelowThreshold.
        r_no_prior = steady._bootstrap(obs, prep, 1.0, trusted_map=True, prior_offset=None)
        self.assertFalse(r_no_prior["accepted"])
        self.assertEqual(r_no_prior["reason"], "ApertureMarginBelowThreshold")

        # 2) With prior_offset 50px from Room A + trusted_map=True -> breaks tie and accepts Room A!
        r_near = steady._bootstrap(obs, prep, 1.0, trusted_map=True, prior_offset=off_a + np.array([40.0, -30.0]))
        self.assertTrue(r_near["accepted"], r_near)
        self.assertTrue(r_near["diagnostics"].get("priorTieBreaker"))
        chosen_off = np.array([r_near["matrixSourceToClient"][0, 2], r_near["matrixSourceToClient"][1, 2]])
        self.assertLess(float(np.linalg.norm(chosen_off - off_a)), 5.0)

        # 3) With prior_offset near Room A but trusted_map=False -> must STILL reject.
        r_untrusted = steady._bootstrap(obs, prep, 1.0, trusted_map=False, prior_offset=off_a + np.array([40.0, -30.0]))
        self.assertFalse(r_untrusted["accepted"])

        # 4) With equidistant prior_offset -> must STILL reject.
        r_mid = steady._bootstrap(obs, prep, 1.0, trusted_map=True, prior_offset=0.5 * (off_a + off_b))
        self.assertFalse(r_mid["accepted"])


if __name__ == "__main__":
    unittest.main()
