"""Side-entry similarity refinement must not publish an unsupported pose.

Synthetic turns only. No production map, route, or similar-group membership.
"""
import time
import unittest

import numpy as np

from difficult_side_entry_identity import MapLocalEntryIdentity


def _identity(source):
    ray = np.array([[1., 0.], [0., 1.]])
    rays = np.repeat(ray[None], len(source), axis=0)
    item = dict(mapId='map-a', floor='2', unit=40., region='r', gates=[], sourceProduct='a.npz')
    identity = MapLocalEntryIdentity.__new__(MapLocalEntryIdentity)
    identity.entries = [(item, np.asarray(source, float), rays, np.array([[0, 1]], int))]
    identity.profile_for_map = lambda map_id: 'native'
    identity.side_doors = {}
    identity.shared_reference_provider = None
    identity.structures = type('Structures', (), {'load': staticmethod(lambda *args, **kwargs: None)})()
    return identity, rays


def _rank(identity, rays, query):
    frame = np.zeros((200, 200, 3), np.uint8)
    rows, _meta = identity._rank_observed(
        frame, '2', None, {}, np.asarray(query, float), rays, np.array([[0, 1]], int),
        time.perf_counter(), time.perf_counter() + 2, None)
    return rows


def _pair_error(source, query, hypothesis):
    pairs = np.asarray(hypothesis['pairs'])
    pose = hypothesis['scale'] * source[pairs[:, 1]] + np.asarray(hypothesis['translation'])
    return np.linalg.norm(query[pairs[:, 0]] - pose, axis=1)


class SideEntryContinuousRefinementTests(unittest.TestCase):
    def setUp(self):
        self.source = np.array([[0., 0.], [200., 0.], [30., 120.], [170., -40.]])

    def test_rejected_least_squares_keeps_the_supported_pose(self):
        # The seed similarity keeps every pair inside 3 px. One least-squares
        # step then pushes a counted pair past that gate and leaves fewer than
        # four unique correspondences. The published pose must stay the one
        # those pairs still measure.
        identity, rays = _identity(self.source)
        query = np.array([
            [40.41333545, 49.57704666],
            [85.75391121, 51.80715311],
            [45.82886104, 74.17372735],
            [76.75199797, 38.77883555],
        ])
        rows = _rank(identity, rays, query)
        self.assertEqual(len(rows), 1)
        hypothesis = rows[0]['hypothesis']
        error = _pair_error(self.source, query, hypothesis)
        self.assertLessEqual(float(error.max()), 3.0)
        self.assertEqual(hypothesis['chainCount'], len(hypothesis['pairs']))
        delta = self.source[1] - self.source[0]
        seed_scale = float((query[1] - query[0]) @ delta / np.sum(delta * delta))
        self.assertAlmostEqual(hypothesis['scale'], seed_scale, places=6)

    def test_supported_least_squares_step_is_still_adopted(self):
        identity, rays = _identity(self.source)
        query = np.array([[40., 50.], [90., 52.], [47.9, 79.8], [82.2, 40.5]])
        rows = _rank(identity, rays, query)
        self.assertEqual(len(rows), 1)
        hypothesis = rows[0]['hypothesis']
        error = _pair_error(self.source, query, hypothesis)
        self.assertLessEqual(float(error.max()), 3.0)
        centered = self.source - self.source.mean(axis=0)
        refined = float(np.sum(centered * (query - query.mean(axis=0))) / np.sum(centered * centered))
        self.assertAlmostEqual(hypothesis['scale'], refined, places=6)
        self.assertNotAlmostEqual(hypothesis['scale'], 0.25, places=4)


if __name__ == '__main__':
    unittest.main()
