"""Qualify real C1 scans and serialize C1 motor startup against the SDK session."""
import argparse
import math
from pathlib import Path
import subprocess
import time

DEVICE = Path('/dev/serial/by-id/usb-Silicon_Labs_CP2102N_USB_to_UART_Bridge_Controller_2ae60ff6846eef119da9e5c2c169b110-if00-port0')


def stable(samples, now):
    return (len(samples) >= 30 and samples[-1]-samples[0] >= 3
            and 0 <= now-samples[-1] < .3 and all(0 < b-a < .3 for a,b in zip(samples,samples[1:])))


class ScanWindow:
    def __init__(self):
        self.samples = []
        self.source = self.stamp = None

    def add(self, msg, source, publishers, wall_ns, monotonic):
        stamp = msg.header.stamp.sec*10**9 + msg.header.stamp.nanosec
        n = len(msg.ranges)
        geometry = (msg.angle_min, msg.angle_max, msg.angle_increment, msg.range_min, msg.range_max)
        valid = (publishers == 1 and source and msg.header.frame_id == 'laser' and n >= 360
                 and all(math.isfinite(v) for v in geometry)
                 and msg.angle_increment > 0 and 0 <= msg.range_min < msg.range_max
                 and abs(msg.angle_max-msg.angle_min-(n-1)*msg.angle_increment) <= 1.5*msg.angle_increment
                 and any(math.isfinite(r) and msg.range_min <= r <= msg.range_max for r in msg.ranges)
                 and stamp > 0 and -50_000_000 <= wall_ns-stamp <= 300_000_000)
        if (not valid or source != self.source or self.stamp is not None and stamp <= self.stamp
                or self.samples and monotonic-self.samples[-1] >= .3):
            self.samples.clear()
        if valid and (source != self.source or self.stamp is None or stamp > self.stamp):
            self.samples.append(monotonic)
            while self.samples and monotonic-self.samples[0] > 3.5:
                self.samples.pop(0)
            self.source, self.stamp = source, stamp


def wait():
    import rclpy
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from sensor_msgs.msg import LaserScan
    rclpy.init(domain_id=42)
    node = Node('c1_startup_gate', enable_rosout=False, start_parameter_services=False)
    window = ScanWindow()
    def receive(message, info):
        gid = info['publisher_gid']
        source = (gid['implementation_identifier'], bytes(gid['data'])) if gid else None
        window.add(message, source, node.count_publishers('/scan'), time.time_ns(), time.monotonic())
    node.create_subscription(LaserScan, '/scan', receive, qos_profile_sensor_data)
    start = time.monotonic()
    try:
        while time.monotonic()-start < 15:
            rclpy.spin_once(node, timeout_sec=.05)
            if stable(window.samples, time.monotonic()):
                print('C1_READY: stable scan for 3 seconds before SDK startup', flush=True)
                return
        raise RuntimeError('C1 is connected but stable scan missing; SDK startup blocked')
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


def launch_c1():
    import fcntl  # Linux hardware launcher; the passive scan checks also run offline.
    # Active SDK holds this same flock until cleanup. A hotplug/restart must wait.
    while not DEVICE.exists():
        time.sleep(1)
    state = Path.home()/'.config/rtkbot'
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state/'ros-driver.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if any((state/name).exists() for name in ('ros-driver-original-mode.json', 'ros-driver-recovery-original-mode.json')):
            raise RuntimeError('SDK cleanup incomplete; refusing C1 motor startup')
        child = subprocess.Popen(['ros2', 'launch', 'sllidar_ros2', 'sllidar_c1_launch.py',
                                  'serial_port:='+str(DEVICE)])
        try:
            wait()
            if child.poll() is not None:
                raise RuntimeError('C1 launcher exited before startup confirmation')
        except BaseException:
            # Retain the interlock until the failed start is fully torn down.
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            raise
    try:
        return child.wait()
    except KeyboardInterrupt:
        # systemd also delivers the stop signal to the whole C1 control group.
        child.terminate()
        return child.wait()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--launch-c1', action='store_true', help='start the physical lidar under the SDK lock')
    if parser.parse_args().launch_c1:
        raise SystemExit(launch_c1())
    wait()
