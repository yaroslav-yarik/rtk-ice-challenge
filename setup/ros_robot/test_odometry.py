import copy
import json
import math
from pathlib import Path
import unittest
from odometry import Odometry, calibration
from odometry_inputs import SIZES


def test_config():
    """Synthetic identity axes, NOT a calibration for RoboMaster."""
    return dict(calibrated=False, position_matrix=[[1, 0], [0, 1]],
                velocity_matrix=[[1, 0], [0, 1]], yaw_sign=1, yaw_scale=1,
                yaw_offset_rad=0, sdk_point_to_base_m=[0, 0], max_speed_mps=10,
                max_yaw_rate_rps=12, jump_slack_m=.02, jump_slack_rad=.02,
                pose_variances=[.1, .1, 1e6, 1e6, 1e6, .1],
                twist_variances=[.1, .1, 1e6, 1e6, 1e6, .1])


STAMP = 1_700_000_000_000_000_000


def sample(t, position=(0, 0, 0), yaw=0, velocity=(0, 0, 0)):
    stamp = STAMP+round(t*1e9)
    return dict(stamp_ns=stamp, source_stamps_ns={name: stamp for name in SIZES},
                values=dict(position=position, attitude=(yaw, 0, 0), velocity_body=velocity))


class OdometryTests(unittest.TestCase):
    def test_forward_backward_and_strafe(self):
        for dx, dy in ((.1, 0), (-.1, 0), (0, .1), (0, -.1)):
            odom = Odometry(test_config())
            self.assertIsNone(odom.update(sample(0)))
            result = odom.update(sample(.1, (dx, dy, 0), velocity=(dx*10, dy*10, 0)))
            self.assertEqual(result['xy'], (dx, dy))
            self.assertEqual(result['velocity'], (dx*10, dy*10))
            self.assertEqual(result['quaternion'], (0., 0., 0., 1.))
            self.assertIsNone(odom.fault)

    def test_initial_world_heading_and_body_velocity(self):
        odom = Odometry(test_config())
        odom.update(sample(0, (3, 5, 0), 90))
        result = odom.update(sample(.1, (3, 5.1, 0), 90, (1, 0, 0)))
        self.assertAlmostEqual(result['xy'][0], .1)
        self.assertAlmostEqual(result['xy'][1], 0.)
        self.assertEqual(result['velocity'], (1, 0))
        self.assertAlmostEqual(result['yaw'], 0.)

    def test_distinct_axes_scales_and_heading(self):
        config = test_config()
        config.update(position_matrix=[[0, 2], [-3, 0]], velocity_matrix=[[-2, 0], [0, 3]],
                      yaw_sign=-1, yaw_scale=1.1)
        odom = Odometry(config)
        odom.update(sample(0))
        result = odom.update(sample(.1, (.1, .2, 0), 10, (1, 1, 0)))
        self.assertAlmostEqual(result['xy'][0], .4)
        self.assertAlmostEqual(result['xy'][1], -.3)
        self.assertEqual(result['velocity'], (-2, 3))
        self.assertAlmostEqual(result['yaw'], math.radians(-11))
        self.assertAlmostEqual(result['omega'], math.radians(-110))

    def test_wrap_both_directions_and_quaternion(self):
        for first, last, delta in ((179, -179, 2), (-179, 179, -2)):
            odom = Odometry(test_config())
            odom.update(sample(0, yaw=first))
            result = odom.update(sample(.1, yaw=last))
            self.assertAlmostEqual(result['yaw'], math.radians(delta))
            self.assertAlmostEqual(result['omega'], math.radians(delta)/.1)
            self.assertAlmostEqual(sum(v*v for v in result['quaternion']), 1.)

    def test_reference_point_rotational_pose_and_velocity(self):
        config = test_config()
        config['sdk_point_to_base_m'] = [1, .2]
        odom = Odometry(config)
        odom.update(sample(0))
        angle = .1
        result = odom.update(sample(.1, yaw=math.degrees(angle)))
        self.assertAlmostEqual(result['xy'][0], math.cos(angle)-.2*math.sin(angle)-1)
        self.assertAlmostEqual(result['xy'][1], math.sin(angle)+.2*math.cos(angle)-.2)
        self.assertAlmostEqual(result['velocity'][0], -.2)
        self.assertAlmostEqual(result['velocity'][1], 1.)

    def test_source_dt_not_max_snapshot_dt(self):
        odom = Odometry(test_config())
        odom.update(sample(0))
        value = sample(.12, yaw=math.degrees(.1))
        value['source_stamps_ns']['attitude'] = STAMP+100_000_000
        result = odom.update(value)
        self.assertAlmostEqual(result['omega'], 1.)

    def test_gap_replay_and_invalid_latch(self):
        bad = [sample(.3), sample(0), sample(-.1), sample(.1, (float('nan'), 0, 0))]
        invalid = sample(.1)
        invalid['source_stamps_ns']['position'] -= 100_000_000
        bad.append(invalid)
        bad.append({'values': {}})
        for value in bad:
            odom = Odometry(test_config())
            odom.update(sample(0))
            self.assertIsNone(odom.update(value))
            self.assertTrue(odom.fault, value)
            self.assertIsNone(odom.update(sample(.15)))

    def test_jump_and_velocity_limits(self):
        for value in (sample(.1, (2, 0, 0)), sample(.01, yaw=90),
                      sample(.1, velocity=(11, 0, 0))):
            odom = Odometry(test_config())
            odom.update(sample(0))
            self.assertIsNone(odom.update(value))
            self.assertTrue(odom.fault)

    def test_invalid_calibration_rejected(self):
        for key, value in (('calibrated', None), ('position_matrix', [[0, 0], [0, 0]]),
                           ('velocity_matrix', [[1, 0], [0, float('nan')]]),
                           ('yaw_sign', 0), ('yaw_scale', -1), ('max_speed_mps', 0),
                           ('max_yaw_rate_rps', 20),
                           ('sdk_point_to_base_m', [0]), ('pose_variances', [0]*6),
                           ('twist_variances', [float('inf')]*6)):
            config = test_config()
            config[key] = value
            with self.assertRaises((ValueError, TypeError)):
                calibration(config)
        template = Path(__file__).with_name('odometry-calibration.template.json')
        with self.assertRaises((ValueError, TypeError)):
            calibration(json.loads(template.read_text()))

    def test_input_not_mutated(self):
        value = sample(0)
        saved = copy.deepcopy(value)
        Odometry(test_config()).update(value)
        self.assertEqual(value, saved)
        config = test_config()
        odom = Odometry(config)
        config['position_matrix'][0][0] = 50
        self.assertEqual(odom.config['position_matrix'][0][0], 1)


if __name__ == '__main__':
    unittest.main()
