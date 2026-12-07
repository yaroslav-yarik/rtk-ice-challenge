import unittest
from unittest.mock import patch

import numpy as np

from inspect_snow import read_objects, verified_boundary


class SnowGaugeTests(unittest.TestCase):
    def read(self, direct, aligned, confidence=.8):
        image = np.zeros((80, 120, 3), dtype=np.uint8)
        detections = [('assembly', .9, [0, 0, 119, 79]), ('gauge', confidence, [15, 20, 45, 50])]
        with patch('inspect_snow.read_detections', return_value={'readings': [direct]}), \
             patch('inspect_snow.read_snow_gauge', return_value=aligned):
            return read_objects(image, detections, {})

    def test_confirmed_boundary_survives_even_on_weak_detection(self):
        direct = dict(value=None, reason='roi_too_small', diagnostics={})
        for confidence in (.8, .14):
            with self.subTest(confidence=confidence):
                assembly, gauge = self.read(direct, (None, 'boundary', True), confidence)
                self.assertIsNone(gauge['value'])
                self.assertTrue(verified_boundary(gauge))
                self.assertEqual(assembly['value']['object_indices'], [1])

    def test_unverified_boundary_does_not_promote_weak_detection(self):
        direct = dict(value=None, reason='roi_too_small', diagnostics={})
        objects = self.read(direct, (None, 'boundary', False), .14)
        self.assertEqual([item['name'] for item in objects], ['assembly'])

    def test_boundary_and_sector_conflict_does_not_publish_a_reading(self):
        direct = dict(value={'sector': 'red'}, reason='single_frame_unbound_gauge', diagnostics={})
        _, gauge = self.read(direct, (None, 'boundary', True))
        self.assertIsNone(gauge['value'])
        self.assertFalse(verified_boundary(gauge))
        self.assertEqual(gauge['reason'], 'gauge_readers_disagree')

    def test_red_and_green_survive_if_the_other_reader_abstains(self):
        for sector in ('red', 'green'):
            with self.subTest(sector=sector):
                value = {'sector': sector}
                direct = dict(value=None, reason='roi_too_small', diagnostics={})
                _, gauge = self.read(direct, (value, 'single_frame_unbound_gauge', False))
                self.assertEqual(gauge['value'], value)

    def test_verified_direct_boundary_survives_if_aligned_reader_abstains(self):
        direct = dict(value=None, reason='boundary',
                      diagnostics={'candidates': [{'boundary_arrow_verified': True}]})
        _, gauge = self.read(direct, (None, 'gauge_unreadable', False))
        self.assertTrue(verified_boundary(gauge))


if __name__ == '__main__':
    unittest.main()
