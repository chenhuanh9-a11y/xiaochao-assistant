"""A null map-open reading is indeterminate for every mode."""
import unittest

from session_state_machine import map_probe_transition, passive_probe_open


class PassiveProbeOpenTests(unittest.TestCase):
    def test_null_map_open_is_not_rewritten_from_detected(self):
        self.assertIsNone(passive_probe_open(dict(detected=False, mapOpen=None)))
        self.assertIsNone(passive_probe_open(dict(mapOpen=None)))
        self.assertIsNone(passive_probe_open(None))
        self.assertIs(passive_probe_open(dict(detected=False, mapOpen=False)), False)
        self.assertIs(passive_probe_open(dict(detected=True, mapOpen=True)), True)

    def test_detected_is_used_only_when_map_open_is_absent(self):
        self.assertIs(passive_probe_open(dict(detected=False)), False)
        self.assertIs(passive_probe_open(dict(detected=True)), True)
        self.assertIsNone(passive_probe_open(dict(detected=None)))
        self.assertIsNone(passive_probe_open(dict(detected=1, mapOpen=1)))

    def test_null_reading_does_not_accumulate_a_close(self):
        misses, transition = map_probe_transition(True, 1, passive_probe_open(
            dict(detected=False, mapOpen=None)))
        self.assertEqual((misses, transition), (1, None))
        misses, transition = map_probe_transition(True, 1, passive_probe_open(
            dict(detected=False, mapOpen=False)))
        self.assertEqual((misses, transition), (2, 'close'))


if __name__ == '__main__':
    unittest.main()
