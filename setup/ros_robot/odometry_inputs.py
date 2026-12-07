"""Bounded SDK input synchronizer; no transforms, guessed axes, ROS or motors."""
import math

SIZES = {'position': 3, 'attitude': 3, 'velocity_body': 3}


class OdometryInputs:
    def __init__(self):
        self.latest, self.used = {}, {}
        self.fault = None
        self.reason = 'waiting for inputs'
        self.clock_offset = None

    def add(self, name, stamp_ns, received, values):
        if self.fault:
            return False
        try:
            values = tuple(float(value) for value in values)
            if (name not in SIZES or len(values) != SIZES[name]
                    or not all(math.isfinite(value) for value in values)
                    or type(stamp_ns) is not int or stamp_ns <= 0
                    or not math.isfinite(received)):
                raise ValueError('invalid input')
            if name in self.latest and stamp_ns <= self.latest[name][0]:
                raise ValueError('measurement time repeated or reversed')
        except (ValueError, TypeError, OverflowError) as error:
            self.fault = self.reason = str(error)
            return False
        self.latest[name] = (stamp_ns, received, values)
        return True

    def take(self, now, wall_ns):
        if self.fault:
            return None
        offset = wall_ns / 1e9 - now
        if self.clock_offset is not None and abs(offset-self.clock_offset) > .05:
            self.fault = self.reason = 'clock discontinuity; restart input synchronizer'
            return None
        self.clock_offset = offset
        if self.latest.keys() != SIZES.keys():
            self.reason = 'waiting for inputs'
            return None
        stamps = [value[0] for value in self.latest.values()]
        if any(not 0 <= now-value[1] <= .2 or not -.05 <= (wall_ns-value[0])/1e9 <= .2
               for value in self.latest.values()):
            self.reason = 'stale or future input'
            return None
        if max(stamps)-min(stamps) > 25_000_000:
            self.reason = 'input skew exceeds 25 ms'
            return None
        if any(value[0] <= self.used.get(name, 0) for name, value in self.latest.items()):
            self.reason = 'waiting for a new measurement from every input'
            return None
        self.used = {name: value[0] for name, value in self.latest.items()}
        self.reason = 'synchronized SDK inputs; axes uncalibrated'
        return {'stamp_ns': max(stamps), 'source_stamps_ns': dict(self.used),
                'skew_s': (max(stamps)-min(stamps))/1e9,
                'values': {name: value[2] for name, value in self.latest.items()}}
