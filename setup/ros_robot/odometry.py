"""Planar measured odometry; no ROS, SDK, commands, or implicit calibration."""
import math
from copy import deepcopy
from odometry_inputs import SIZES


def rotate(angle, xy):
    c, s = math.cos(angle), math.sin(angle)
    return c*xy[0]-s*xy[1], s*xy[0]+c*xy[1]


def wrap(angle):
    return math.atan2(math.sin(angle), math.cos(angle))


def finite(values, size):
    if (not isinstance(values, (list, tuple)) or len(values) != size
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in values)):
        raise ValueError('Expected finite numeric vector of length '+str(size))
    return tuple(values)


def calibration(data):
    """Matrices map SDK world XY/body XY into canonical world/body respectively."""
    if type(data.get('calibrated')) is not bool:
        raise ValueError('Explicit calibrated boolean required')
    for name in ('position_matrix', 'velocity_matrix'):
        rows = finite(data[name][0], 2), finite(data[name][1], 2)
        if len(data[name]) != 2 or abs(rows[0][0]*rows[1][1]-rows[0][1]*rows[1][0]) < 1e-9:
            raise ValueError('Non-singular 2x2 '+name+' required')
    if data['yaw_sign'] not in (-1, 1) or type(data['yaw_sign']) is bool:
        raise ValueError('yaw_sign must be -1 or 1')
    for name in ('yaw_scale', 'max_speed_mps', 'max_yaw_rate_rps', 'jump_slack_m', 'jump_slack_rad'):
        value, = finite([data[name]], 1)
        if value <= 0:
            raise ValueError(name+' must be positive')
    finite([data['yaw_offset_rad']], 1)
    if (data['max_yaw_rate_rps']*.2+data['jump_slack_rad'])/data['yaw_scale'] >= math.pi:
        raise ValueError('Heading wrap ambiguous at maximum input gap')
    finite(data['sdk_point_to_base_m'], 2)
    for name in ('pose_variances', 'twist_variances'):
        if any(v <= 0 for v in finite(data[name], 6)):
            raise ValueError(name+' must contain positive variances')
    return data


def transform(matrix, xy):
    return tuple(sum(row[i]*xy[i] for i in range(2)) for row in matrix)


class Odometry:
    def __init__(self, config):
        self.config = calibration(deepcopy(config))
        self.previous = self.origin = None
        self.fault = None

    def update(self, snapshot):
        if self.fault:
            return None
        try:
            return self._update(snapshot)
        except (ValueError, TypeError, KeyError, IndexError, OverflowError) as error:
            self.fault = str(error) or type(error).__name__
            return None

    def _update(self, sample):
        cfg = self.config
        values, stamps = sample['values'], sample['source_stamps_ns']
        for name, size in SIZES.items():
            finite(values[name], size)
            if type(stamps[name]) is not int or stamps[name] <= 0:
                raise ValueError('Invalid source stamp')
        if (sample['stamp_ns'] != max(stamps.values())
                or max(stamps.values())-min(stamps.values()) > 25_000_000):
            raise ValueError('Invalid synchronized snapshot')
        point = transform(cfg['position_matrix'], values['position'])
        raw_yaw = math.radians(values['attitude'][0])
        yaw = cfg['yaw_sign']*cfg['yaw_scale']*raw_yaw+cfg['yaw_offset_rad']
        omega = 0.
        if self.previous:
            previous = self.previous
            for name in SIZES:
                dt = (stamps[name]-previous['stamps'][name])/1e9
                if not 0 < dt <= .2:
                    raise ValueError('Input gap or reversed time; reinitialize odometry')
            dt_yaw = (stamps['attitude']-previous['stamps']['attitude'])/1e9
            delta = cfg['yaw_sign']*cfg['yaw_scale']*wrap(raw_yaw-previous['raw_yaw'])
            if abs(delta) > cfg['max_yaw_rate_rps']*dt_yaw+cfg['jump_slack_rad']:
                raise ValueError('Heading jump; possible SDK reset')
            yaw = previous['yaw']+delta
            omega = delta/dt_yaw
            dt_pos = (stamps['position']-previous['stamps']['position'])/1e9
            if math.dist(point, previous['point']) > cfg['max_speed_mps']*dt_pos+cfg['jump_slack_m']:
                raise ValueError('Position jump; possible SDK reset')
        offset = rotate(yaw, cfg['sdk_point_to_base_m'])
        base = point[0]+offset[0], point[1]+offset[1]
        velocity = transform(cfg['velocity_matrix'], values['velocity_body'])
        ox, oy = cfg['sdk_point_to_base_m']
        velocity = velocity[0]-omega*oy, velocity[1]+omega*ox
        if math.hypot(*velocity) > cfg['max_speed_mps'] or abs(omega) > cfg['max_yaw_rate_rps']:
            raise ValueError('Measured speed exceeds calibration limits')
        first = self.previous is None
        origin = (base, yaw) if first else self.origin
        xy = rotate(-origin[1], (base[0]-origin[0][0], base[1]-origin[0][1]))
        heading = wrap(yaw-origin[1])
        result = {'stamp_ns': sample['stamp_ns'], 'xy': xy, 'yaw': heading,
                  'quaternion': (0., 0., math.sin(heading/2), math.cos(heading/2)),
                  'velocity': velocity, 'omega': omega}
        finite([*xy, heading, *velocity, omega], 6)
        self.origin = origin
        self.previous = {'stamps': dict(stamps), 'point': point, 'yaw': yaw, 'raw_yaw': raw_yaw}
        # Angular velocity needs two attitude observations; never invent the first one.
        return None if first else result
