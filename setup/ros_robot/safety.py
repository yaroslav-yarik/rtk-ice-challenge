"""Low-speed admission checks; nominal kinematics are not floor calibration."""
import math
import multiprocessing as mp
import socket
import struct
import time

NAMES = ['front_right_wheel_joint', 'front_left_wheel_joint',
         'rear_left_wheel_joint', 'rear_right_wheel_joint']
MAX_RPM = 1000  # Official DJI WHEEL_SPD_CHECKER range.


class Guard:
    def __init__(self):
        self.stop('DISARMED')

    def stop(self, reason):
        self.armed, self.reason = False, reason
        self.teleop = False
        self.navigation = False
        self.target = [0] * 4
        self.current = [0.] * 4

    def arm(self, now, wall, healthy, stopped, tripped, teleop=False, continuous=False):
        if not healthy or not stopped or tripped:
            raise ValueError('Fresh battery/ESC and confirmed stop required; watchdog must not be tripped')
        self.stop('ARMED')
        self.armed = True
        self.teleop = teleop
        self.navigation = continuous
        self.limit = math.inf if teleop or continuous else 5
        self.last_command, self.last_stamp, self.armed_at = now, wall, now

    def receive(self, names, velocities, stamp, now, wall):
        if not self.armed:
            return
        if now - self.last_command > .2 and (not self.teleop or any(self.target)):
            self.stop('COMMAND_OR_TELEMETRY_TIMEOUT')
            return
        if (list(names) != NAMES or len(velocities) != 4 or not math.isfinite(stamp)
                or not -0.05 <= wall - stamp <= 0.15 or stamp <= self.last_stamp
                or any(not math.isfinite(v) or abs(v * 30 / math.pi) > MAX_RPM + 0.001 for v in velocities)):
            self.stop('INVALID_OR_STALE_COMMAND')
            return
        self.target = [round(v * 30 / math.pi) for v in velocities]
        self.last_command, self.last_stamp = now, stamp

    def step(self, now, dt, healthy, tripped):
        if tripped:
            self.stop('INDEPENDENT_WATCHDOG')
        if self.armed:
            if not healthy or (now - self.last_command > 0.2 and (not self.teleop or any(self.target))):
                self.stop('COMMAND_OR_TELEMETRY_TIMEOUT')
            elif now - self.armed_at > self.limit:
                self.stop('ARM_SESSION_EXPIRED')
        if not self.armed or not any(self.target):
            self.current = [0.] * 4
        elif self.teleop:
            self.current = list(self.target)
        elif self.navigation:
            # MPPI already limits acceleration; do not delay braking behind a second slow ramp.
            increment = 300 * min(max(dt, 0), 0.05)
            self.current = [0. if v*goal<0 else float(goal) if abs(goal)<abs(v)
                            else v+max(-increment,min(increment,goal-v))
                            for v,goal in zip(self.current,self.target)]
        else:
            increment = 70 * min(max(dt, 0), 0.05)
            self.current = [v + max(-increment, min(increment, goal - v)) for v, goal in zip(self.current, self.target)]
        return [round(value) for value in self.current]


def twist_to_wheels(values):
    if (len(values) != 6 or any(not math.isfinite(value) for value in values)
            or any(values[index] != 0 for index in (2, 3, 4))
            or math.hypot(values[0], values[1]) > 3.500001 or abs(values[5]) > math.radians(600) + 0.000001):
        raise ValueError('DJI range: linear 3.5 m/s, yaw 600 deg/s; planar motion only')
    # Operator verified both translations reversed on this chassis; yaw is correct.
    x, y, yaw = -values[0], -values[1], values[5]
    # Nominal EP reference geometry; distance/turn accuracy still needs floor calibration.
    wheels = [(x+y+0.2*yaw)/0.05, (x-y-0.2*yaw)/0.05,
              (x+y-0.2*yaw)/0.05, (x-y+0.2*yaw)/0.05]
    peak = max(abs(value * 30 / math.pi) for value in wheels)
    scale = min(1., MAX_RPM / peak) if peak else 1.
    return [value * scale for value in wheels]


def wheel_proto(protocol, speeds):
    if len(speeds) != 4 or any(type(value) is not int or abs(value) > MAX_RPM for value in speeds):
        raise ValueError('Wheel packet exceeds DJI hardware range')
    proto = protocol.ProtoSetWheelSpeed()
    proto._w1_spd, proto._w2_spd, proto._w3_spd, proto._w4_spd = speeds[0], -speeds[1], -speeds[2], speeds[3]
    return proto


def zero_guardian(sock, packet, lease, tripped, done, ready, commands=None):
    """Only this process transmits wheel datagrams. An expired lease cannot be renewed."""
    parent = mp.parent_process()
    if commands is not None:
        commands.settimeout(.02)
    ready.set()
    try:
        while not done.is_set() and parent.is_alive():
            frame = None
            if commands is not None:
                try:
                    frame = commands.recv(1024)
                except socket.timeout:
                    pass
            else:
                done.wait(.02)
            now = time.monotonic()
            if now > lease.value:
                tripped.value = True
            if frame is not None:
                deadline = struct.unpack_from('!d', frame)[0]
                if now > deadline:
                    tripped.value = True
            if not tripped.value and frame is None:
                continue
            try:
                data = packet if tripped.value else frame[8:]
                if sock.send(data) != len(data):
                    raise OSError('Incomplete wheel datagram')
                result = b'Z' if tripped.value else b'K'
                if not tripped.value:
                    lease.value = deadline
            except OSError:
                tripped.value = True
                result = b'E'
            if frame is not None:
                try:
                    commands.send(result)
                except OSError:
                    tripped.value = True
    finally:
        for _ in range(5):
            try:
                sock.send(packet)
            except OSError:
                pass
            time.sleep(0.04)
        sock.close()
        if commands is not None:
            commands.close()
