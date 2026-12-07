import unittest
from odometry_inputs import OdometryInputs, SIZES

STAMP = 1_700_000_000_000_000_000


class InputTests(unittest.TestCase):
    def fill(self, buffer, stamp=STAMP, received=100.):
        for index, name in enumerate(SIZES):
            self.assertTrue(buffer.add(name, stamp+index*10_000_000, received, [1, 2, 3]))

    def test_snapshot_preserves_times_and_requires_all_new_inputs(self):
        buffer = OdometryInputs()
        self.fill(buffer)
        snapshot = buffer.take(100.03, STAMP+30_000_000)
        self.assertEqual(snapshot['skew_s'], .02)
        self.assertEqual(snapshot['stamp_ns'], STAMP+20_000_000)
        self.assertEqual(snapshot['source_stamps_ns']['position'], STAMP)
        self.assertIsNone(buffer.take(100.04, STAMP+40_000_000))
        buffer.add('position', STAMP+40_000_000, 100.04, [4, 5, 6])
        self.assertIsNone(buffer.take(100.05, STAMP+50_000_000))
        self.assertEqual(snapshot['values']['position'], (1., 2., 3.))
        self.fill(buffer, STAMP+60_000_000, 100.06)
        self.assertIsNotNone(buffer.take(100.09, STAMP+90_000_000))

    def test_missing_stale_future_and_skew(self):
        buffer = OdometryInputs()
        self.assertIsNone(buffer.take(100., STAMP))
        self.fill(buffer)
        self.assertIsNone(buffer.take(100.3, STAMP+300_000_000))
        buffer = OdometryInputs()
        self.fill(buffer, STAMP+100_000_000)
        self.assertIsNone(buffer.take(100., STAMP))
        buffer = OdometryInputs()
        self.fill(buffer)
        buffer.add('position', STAMP+100_000_000, 100.1, [1, 2, 3])
        self.assertIsNone(buffer.take(100.11, STAMP+110_000_000))
        self.assertIn('skew', buffer.reason)

    def test_invalid_and_replayed_input_latches_fault(self):
        for values in ([1, 2], [1, 2, float('nan')], [1, 2, float('inf')]):
            buffer = OdometryInputs()
            self.assertFalse(buffer.add('position', STAMP, 100., values))
            self.assertTrue(buffer.fault)
        buffer = OdometryInputs()
        self.fill(buffer)
        self.assertFalse(buffer.add('position', STAMP, 100.02, [1, 2, 3]))
        self.assertIsNone(buffer.take(100.03, STAMP+30_000_000))
        self.assertFalse(buffer.add('position', STAMP+40_000_000, 100.04, [1, 2, 3]))

    def test_clock_step_never_yields_fresh_snapshot(self):
        buffer = OdometryInputs()
        buffer.take(100., STAMP)
        self.fill(buffer)
        self.assertIsNone(buffer.take(100.02, STAMP+1_020_000_000))
        self.assertIn('clock', buffer.fault)


if __name__ == '__main__':
    unittest.main()
