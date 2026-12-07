"""Real RoboMaster USB driver, domain42; bounded stamped Teleop ingress from43."""
import math
import os
from pathlib import Path
import time

import rclpy
from rclpy.node import Node
from rclpy.executors import ExternalShutdownException, SingleThreadedExecutor
from rclpy.context import Context
from rclpy.signals import SignalHandlerOptions
from rclpy.qos import QoSProfile
from rclpy.duration import Duration
from diagnostic_msgs.msg import DiagnosticArray, DiagnosticStatus, KeyValue
from geometry_msgs.msg import Vector3Stamped
from sensor_msgs.msg import BatteryState, JointState
from std_msgs.msg import Float64MultiArray, MultiArrayDimension, MultiArrayLayout
from std_srvs.srv import Trigger
from safety import Guard
from transport import Session
from teleop import Teleop
from robot_media import serve_robot_media


class Driver(Node):
    def __init__(self, session):
        super().__init__('s1_driver')
        self.session, self.guard = session, Guard()
        self.teleop_ingress = None
        self.previous = time.monotonic()
        self.previous_wall = self.get_clock().now().nanoseconds / 1e9
        self.last_esc = self.last_battery = self.last_diagnostic = 0
        self.last_imu = 0
        self.imu = self.create_publisher(Float64MultiArray, '/s1/sdk/imu_raw', 5)
        self.motion_seen = {name: 0 for name in session.motion}
        self.motion_publishers = {name: self.create_publisher(Vector3Stamped, '/s1/sdk/' + name, 5)
            for name in ('position_m', 'attitude_deg', 'velocity_world_mps', 'velocity_body_mps')}
        self.stopped_since = self.previous
        self.navigation_released_at = None
        self.rpm = self.create_publisher(Float64MultiArray, '/s1/esc/rpm', 5)
        self.battery = self.create_publisher(BatteryState, '/s1/battery', 5)
        self.diagnostics = self.create_publisher(DiagnosticArray, '/s1/driver_diagnostics', 5)
        qos = QoSProfile(depth=1, lifespan=Duration(seconds=0.15))
        self.create_subscription(JointState, '/s1/wheel_command', self.command, qos)
        self.create_service(Trigger, '/drive/arm', self.arm)
        self.create_service(Trigger, '/drive/arm_navigation', lambda request,response:self.arm(request,response,continuous=True))
        self.create_service(Trigger, '/drive/stop', self.stop)
        self.create_service(Trigger, '/drive/stop_navigation', self.stop_navigation)
        self.create_service(Trigger, '/s1/sound/recognized', self.recognized_sound)

    def recognized_sound(self, request, response):
        if (self.guard.armed or not self.session.healthy() or self.session.tripped.value
                or not self.session.stopped(self.stopped_since)):
            response.success, response.message = False, 'Fresh stop and idle healthy driver required'
        else:
            response.success = self.session.sound.start()
            response.message = 'One beep queued; completion in driver journal' if response.success else 'Already attempted; no retry'
        return response

    def command(self, message):
        if self.guard.armed and self.guard.teleop:
            # A wheel command may still be in flight after cancelling navigation.
            return
        stamp = message.header.stamp.sec + message.header.stamp.nanosec / 1e9
        self.guard.receive(message.name, message.velocity, stamp, time.monotonic(),
                           self.get_clock().now().nanoseconds / 1e9)

    def arm(self, request, response, teleop=False,continuous=False):
        try:
            if self.guard.armed or (not teleop and self.teleop_ingress is not None
                                    and self.teleop_ingress.takeover_started is not None):
                raise ValueError('The chassis already has a controller')
            if self.get_parameter('use_sim_time').value or self.count_publishers('/s1/wheel_command') > 1:
                raise ValueError('Real clock and at most one command publisher required')
            if self.session.manipulator.blocks_chassis():
                raise ValueError('Manipulator is busy or has an unresolved fault')
            self.guard.arm(time.monotonic(), self.get_clock().now().nanoseconds / 1e9,
                           self.session.healthy(), self.session.stopped(self.stopped_since),
                           bool(self.session.tripped.value), teleop=teleop,continuous=continuous)
            self.navigation_released_at = None
            response.success = True
            response.message = ('Automatic Teleop active; release and stream loss stop the chassis'
                                if teleop else 'ARMED: navigation until target or stop' if continuous
                                else 'ARMED: fresh command within 200 ms; maximum 5 seconds')
        except ValueError as error:
            response.success, response.message = False, str(error)
        return response

    def halt(self, reason):
        self.guard.stop(reason)
        self.navigation_released_at = None
        if self.teleop_ingress is not None:
            self.teleop_ingress.cancel_input()

    def send_stop(self, response):
        self.session.send([0] * 4)
        self.stopped_since = time.monotonic()
        response.success, response.message = True, 'Stop dispatched; verify fresh ESC feedback'
        return response

    def stop(self, request, response):
        self.halt('ROS_STOP')
        return self.send_stop(response)

    def stop_navigation(self, request, response):
        if not self.guard.armed or self.guard.teleop:
            response.success, response.message = True, 'Navigation already released the wheels'
            return response
        self.guard.stop('NAVIGATION_STOP')
        result = self.send_stop(response)
        self.navigation_released_at = self.stopped_since
        return result

    def tick(self):
        now = time.monotonic()
        wall = self.get_clock().now().nanoseconds / 1e9
        dt = now - self.previous
        if abs((wall - self.previous_wall) - dt) > 0.1 or self.get_parameter('use_sim_time').value:
            self.halt('CLOCK_CHANGED')
            if self.teleop_ingress is not None:
                self.teleop_ingress.last_stamp = wall
        if self.count_publishers('/s1/wheel_command') > 1:
            self.halt('MULTIPLE_COMMAND_PUBLISHERS')
        if self.teleop_ingress is not None:
            self.teleop_ingress.expire_takeover(now)
        if self.guard.teleop and self.session.manipulator.blocks_chassis():
            self.halt('MANIPULATOR_BLOCKED')
        was_manual = self.guard.teleop
        speeds = self.guard.step(now, dt, self.session.healthy(), bool(self.session.tripped.value))
        if was_manual and not self.guard.armed:
            self.halt(self.guard.reason)
        try:
            self.session.send(speeds)
        except Exception:
            self.halt('COMMAND_SEND_FAILED')
            self.session.tripped.value = True
        self.previous, self.previous_wall = now, wall
        self.publish_motion(now)
        if self.session.imu and self.session.imu[-1][0] > self.last_imu:
            self.last_imu, values = self.session.imu[-1]
            if now - self.last_imu <= .2:
                self.imu.publish(Float64MultiArray(data=list(values), layout=MultiArrayLayout(
                    dim=[MultiArrayDimension(label='SDK_native_acc_xyz_gyro_xyz', size=6, stride=6)])))
        if any(speeds):
            self.stopped_since = now
        if self.session.samples and self.session.samples[-1][0] > self.last_esc:
            self.last_esc, values = self.session.samples[-1][:2]
            self.rpm.publish(Float64MultiArray(data=[float(v) for v in values],
                layout=MultiArrayLayout(
                    dim=[MultiArrayDimension(label='raw_sdk_esc_1_2_3_4_rpm', size=4, stride=4)])))
        if self.session.charge and self.session.charge[-1][0] > self.last_battery:
            self.last_battery, value = self.session.charge[-1]
            message = BatteryState(voltage=math.nan, current=math.nan, charge=math.nan,
                capacity=math.nan, design_capacity=math.nan, temperature=math.nan,
                percentage=value / 100., present=True)
            message.header.stamp = self.get_clock().now().to_msg()
            self.battery.publish(message)
        if now - self.last_diagnostic > 0.2:
            self.last_diagnostic = now
            status = DiagnosticStatus(name='S1 / real wheel driver', hardware_id='RoboMaster USB',
                level=DiagnosticStatus.ERROR if self.session.tripped.value or not self.session.healthy()
                    else DiagnosticStatus.WARN if self.guard.armed else DiagnosticStatus.OK,
                message='READY' if self.guard.reason in ('DISARMED', 'ROS_STOP') and self.session.healthy()
                    and not self.session.tripped.value else self.guard.reason,
                values=[KeyValue(key=key, value=str(value)) for key, value in {
                    'armed': self.guard.armed, 'independent_watchdog': bool(self.session.tripped.value),
                    'stop_verified': self.session.stopped(self.stopped_since),
                    'esc_age_s': round(now - self.last_esc, 3), 'battery_age_s': round(now - self.last_battery, 3),
                    'profile': 'automatic manual control; DJI range 1000 RPM; nominal geometry; no autonomous navigation',
                    'teleop_session': self.guard.teleop}.items()])
            motion_values = {}
            for name, samples in self.session.motion.items():
                age = now - samples[-1][0] if samples else math.inf
                motion_values[name + '_age_s'] = round(age, 3)
                motion_values[name + '_state'] = self.session.motion_status[name]
            live = all(samples and now-samples[-1][0] <= .2
                       and self.session.motion_status[name] == 'receiving'
                       for name, samples in self.session.motion.items())
            motion = DiagnosticStatus(name='S1 / SDK odometry inputs', hardware_id='RoboMaster USB',
                level=DiagnosticStatus.WARN if live else DiagnosticStatus.STALE,
                message='Raw SDK only; ROS axes and floor accuracy uncalibrated' if live
                    else 'SDK odometry inputs missing, invalid or stale',
                values=[KeyValue(key=key, value=str(value)) for key, value in motion_values.items()])
            diagnostic = DiagnosticArray(status=[status, motion])
            diagnostic.header.stamp = self.get_clock().now().to_msg()
            self.diagnostics.publish(diagnostic)

    def publish_motion(self, now):
        for name, samples in self.session.motion.items():
            if not samples:
                continue
            monotonic, stamp, values = samples[-1]
            if monotonic <= self.motion_seen[name] or now-monotonic > .2:
                continue
            self.motion_seen[name] = monotonic
            parts = [('position_m' if name == 'position' else 'attitude_deg', values)]
            if name == 'velocity':
                parts = [('velocity_world_mps', values[:3]), ('velocity_body_mps', values[3:])]
            for topic, vector in parts:
                message = Vector3Stamped()
                message.header.stamp.sec, message.header.stamp.nanosec = divmod(stamp, 10**9)
                # SDK-native components, not a calibrated ROS frame or a TF vector.
                message.vector.x, message.vector.y, message.vector.z = vector
                self.motion_publishers[topic].publish(message)


def main():
    if os.environ.get('ROS_DOMAIN_ID') != '42':
        raise RuntimeError('Real hardware requires ROS_DOMAIN_ID=42')
    session, node, teleop, viewer_executor = Session(Path(__file__).resolve().parents[1]), None, None, None
    viewer_context = Context()
    rclpy.init()
    try:
        session.open()
        try:
            session.start_video()
        except RuntimeError as error:
            print('Camera startup warning: ' + str(error), flush=True)
        session.start_odometry()
        session.start_imu()
        session.manipulator.start_telemetry()
        node = Driver(session)
        rclpy.init(context=viewer_context, domain_id=43, signal_handler_options=SignalHandlerOptions.NO)
        teleop = Teleop(node, viewer_context)
        viewer_executor = SingleThreadedExecutor(context=viewer_context)
        viewer_executor.add_node(teleop)
        node.teleop_ingress = teleop
        session.control_stream = True
        with serve_robot_media(session, os.environ.get('RTK_MEDIA_PORT')):
            while rclpy.ok():
                viewer_executor.spin_once(timeout_sec=0)
                if teleop.count_publishers('/teleop/cmd_vel') > 1 and node.guard.teleop:
                    node.halt('MULTIPLE_TELEOP_PUBLISHERS')
                rclpy.spin_once(node, timeout_sec=0.01)
                node.tick()
                if session.connection_lost():
                    raise RuntimeError('SDK link lost; closing session before USB reconnect')
                time.sleep(0.04)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        try:
            session.close()
        finally:
            if viewer_executor:
                viewer_executor.shutdown()
            if teleop:
                teleop.destroy_node()
            if viewer_context.ok():
                viewer_context.shutdown()
            if node:
                node.destroy_node()
            if rclpy.ok():
                rclpy.shutdown()


if __name__ == '__main__':
    main()
