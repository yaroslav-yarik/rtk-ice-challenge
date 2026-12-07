"""Passive SDK telemetry -> planar Odometry/TF; physical use requires calibration."""
import argparse
from functools import partial
import json
import time
import rclpy
from rclpy.node import Node
from diagnostic_msgs.msg import DiagnosticArray, DiagnosticStatus, KeyValue
from geometry_msgs.msg import Vector3Stamped, TransformStamped
from nav_msgs.msg import Odometry as OdometryMessage
from tf2_ros import TransformBroadcaster
from odometry import Odometry
from odometry_inputs import OdometryInputs

TOPICS = {'position': 'position_m', 'attitude': 'attitude_deg', 'velocity_body': 'velocity_body_mps'}


class OdometryNode(Node):
    def __init__(self, config, test_mode=False):
        domain = rclpy.get_default_context().get_domain_id()
        if ((test_mode and domain in (42, 43)) or (not test_mode and domain != 42)
                or (not test_mode and config.get('calibrated') is not True)):
            raise ValueError('Physical use requires calibrated config/domain42; tests must avoid42/43')
        self.core = Odometry(config)
        super().__init__('s1_odometry')
        if self.get_parameter('use_sim_time').value:
            raise ValueError('Receipt timestamps require real clock')
        self.inputs = OdometryInputs()
        self.test_mode = test_mode
        self.parent, self.child = ('test_odom', 'test_base_link') if test_mode else ('odom', 'base_link')
        self.publisher = self.create_publisher(OdometryMessage, '/test/odom' if test_mode else '/odom', 5)
        self.raw = None if test_mode else self.create_publisher(OdometryMessage, '/s1/odom_raw', 5)
        self.tf = TransformBroadcaster(self)
        self.diagnostics = self.create_publisher(DiagnosticArray, '/s1/odometry_diagnostics', 5)
        self.gids = {}
        self.last_output = self.last_diagnostic = 0.
        self.outputs = 0
        for name, topic in TOPICS.items():
            self.create_subscription(Vector3Stamped, '/s1/sdk/'+topic,
                partial(self.receive, name), 5)
        self.create_timer(.01, self.tick)

    def receive(self, name, message, info):
        if self.count_publishers('/s1/sdk/'+TOPICS[name]) > 1:
            self.inputs.fault = 'Multiple SDK publishers; reinitialize odometry'
        identity = info['publisher_gid']
        if not identity:
            self.inputs.fault = 'SDK publisher identity unavailable'
            return
        gid = identity['implementation_identifier'], bytes(identity['data'])
        if name in self.gids and self.gids[name] != gid:
            self.inputs.fault = 'SDK ROS publisher changed; reinitialize odometry'
        self.gids[name] = gid
        stamp = message.header.stamp.sec*10**9+message.header.stamp.nanosec
        self.inputs.add(name, stamp, time.monotonic(),
                        [message.vector.x, message.vector.y, message.vector.z])

    def tick(self):
        now = time.monotonic()
        if self.get_parameter('use_sim_time').value:
            self.inputs.fault = 'use_sim_time changed; real clock required'
        snapshot = self.inputs.take(now, time.time_ns())
        result = self.core.update(snapshot) if snapshot else None
        if result:
            message = OdometryMessage()
            message.header.stamp.sec, message.header.stamp.nanosec = divmod(result['stamp_ns'], 10**9)
            message.header.frame_id, message.child_frame_id = self.parent, self.child
            pose = message.pose.pose
            pose.position.x, pose.position.y = result['xy']
            pose.orientation.x, pose.orientation.y, pose.orientation.z, pose.orientation.w = result['quaternion']
            message.twist.twist.linear.x, message.twist.twist.linear.y = result['velocity']
            message.twist.twist.angular.z = result['omega']
            # shortcut: fixed diagonal covariance; revise after travel-error measurements.
            for index in range(6):
                message.pose.covariance[index*7] = self.core.config['pose_variances'][index]
                message.twist.covariance[index*7] = self.core.config['twist_variances'][index]
            transform = TransformStamped()
            transform.header, transform.child_frame_id = message.header, self.child
            transform.transform.translation.x, transform.transform.translation.y = result['xy']
            transform.transform.rotation = pose.orientation
            self.publisher.publish(message)
            if self.raw:
                self.raw.publish(message)
            self.tf.sendTransform(transform)
            self.last_output = now
            self.outputs += 1
        if now-self.last_diagnostic >= 1:
            self.report(now)
            self.last_diagnostic = now

    def report(self, now):
        fault = self.inputs.fault or self.core.fault
        if any(self.count_publishers('/s1/sdk/'+topic) > 1 for topic in TOPICS.values()):
            self.inputs.fault = fault = 'Multiple SDK publishers; reinitialize odometry'
        state = 'FAULT' if fault else ('READY' if now-self.last_output <= .2
                                       else 'STALE' if self.outputs else 'WAITING')
        status = DiagnosticStatus(name='S1 / odometry', hardware_id='s1',
            level=DiagnosticStatus.ERROR if fault else DiagnosticStatus.WARN if self.test_mode or state != 'READY'
            else DiagnosticStatus.OK,
            message=state+('; TEST ONLY, uncalibrated' if self.test_mode else ''))
        status.values = [KeyValue(key=key, value=str(value)) for key, value in {
            'reason': fault or self.inputs.reason, 'outputs': self.outputs,
            'last_output_age_s': now-self.last_output if self.outputs else 'none',
            **{name+'_receipt_age_s': now-value[1] for name, value in self.inputs.latest.items()}
        }.items()]
        array = DiagnosticArray(status=[status])
        array.header.stamp = self.get_clock().now().to_msg()
        self.diagnostics.publish(array)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--calibration', required=True)
    parser.add_argument('--test-mode', action='store_true')
    options = parser.parse_args()
    with open(options.calibration, encoding='utf-8') as source:
        config = json.load(source)
    rclpy.init()
    node = None
    try:
        node = OdometryNode(config, options.test_mode)
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        if node:
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
