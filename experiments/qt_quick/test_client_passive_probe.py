"""Passive refresh must not close one mode on a reading the other mode keeps."""
import unittest
from unittest.mock import patch

import test_client_live_runtime as live_runtime_tests


def _observation(map_open):
    def observe(self, engine, frame):
        return (dict(detected=map_open is True, mapOpen=map_open, reason='fixture-probe'),
                None, dict(selectedFloor=None, mapOpen=map_open, reason='fixture-probe'))
    return observe


class PassiveProbeLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = live_runtime_tests.LiveRuntimeContracts()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.runtime = self.fixture.runtime
        self.dispatch = self.fixture.dispatch

    def _refresh_twice(self, mode, observe):
        self.dispatch('set_game_mode', mode=mode)
        self.assertTrue(self.dispatch('start_round')['success'])
        self.assertTrue(self.dispatch('capture_now')['success'], mode)
        self.assertTrue(self.runtime.snapshot()['mapOpen'])
        with patch.object(type(self.runtime), '_observe', observe):
            first = self.dispatch('refresh_map')
            self.assertFalse(first['success'])
            self.assertEqual(first['reason'], 'map-not-observed')
            self.assertTrue(self.runtime.snapshot()['mapOpen'])
            second = self.dispatch('refresh_map')
        return second

    def test_null_open_bit_keeps_the_cycle_in_both_modes(self):
        for mode in ('nightmare', 'difficult'):
            with self.subTest(mode=mode):
                self.dispatch('end_round')
                second = self._refresh_twice(mode, _observation(None))
                self.assertEqual(second['reason'], 'map-not-observed')
                self.assertTrue(self.runtime.snapshot()['mapOpen'])
                self.assertTrue(self.runtime.snapshot()['roundActive'])

    def test_explicit_closed_bit_still_closes_both_modes(self):
        for mode in ('nightmare', 'difficult'):
            with self.subTest(mode=mode):
                self.dispatch('end_round')
                second = self._refresh_twice(mode, _observation(False))
                self.assertEqual(second['reason'], 'map-not-observed')
                self.assertFalse(self.runtime.snapshot()['mapOpen'])
                self.assertTrue(self.runtime.snapshot()['roundActive'])


if __name__ == '__main__':
    unittest.main()
