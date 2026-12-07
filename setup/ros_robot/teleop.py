"""Explicit bounded control ingress from viewer domain 43 into the hardware driver."""
import time
import math
import json
import os
from camera_view import CameraView
from manipulator import COMMANDS
from geometry_msgs.msg import TwistStamped
from rclpy.duration import Duration
from rclpy.node import Node
from rclpy.qos import QoSProfile
from std_srvs.srv import Trigger
from safety import NAMES, twist_to_wheels


class Teleop(Node):
    def __init__(self, driver, context):
        super().__init__('s1_teleop_ingress', context=context)
        self.driver = driver
        self.last_stamp = 0.
        self.translation_sign = -1 if os.environ.get('RTK_TELEOP_REVERSE_XY') == '1' else 1
        self.create_subscription(TwistStamped, '/teleop/cmd_vel', self.command,
                                 QoSProfile(depth=1, lifespan=Duration(seconds=0.15)))
        self.create_service(Trigger, '/teleop/stop', driver.stop)
        self.camera_view = CameraView(self, driver)
        for command in COMMANDS:
            self.create_service(Trigger, '/manipulator/' + command,
                                lambda request, response, name=command: self.manipulate(name, response))
        self.create_service(Trigger, '/manipulator/status', self.manipulator_status)
        self.create_service(Trigger, '/manipulator/stop', self.manipulator_stop)
        # Local ROS only: deliberately absent from the browser service whitelist.
        self.create_service(Trigger, '/manipulator/trial_up_2mm', self.manipulator_trial)
        self.create_service(Trigger, '/manipulator/open_once', self.gripper_open_once)

    def gripper_open_once(self, request, response):
        if self.driver.guard.armed or not self.driver.session.stopped(self.driver.stopped_since):
            response.success, response.message = False, 'Fresh chassis stop required for gripper opening'
        else:
            response.success, response.message = self.driver.session.manipulator.submit('open', open_once=True)
        return response

    def manipulate(self, command, response):
        response.success, response.message = self.driver.session.manipulator.submit(command)
        return response

    def manipulator_status(self, request, response):
        response.success = True
        response.message = json.dumps(self.driver.session.manipulator.status())
        return response

    def manipulator_stop(self, request, response):
        response.success, response.message = self.driver.session.manipulator.stop()
        return response

    def manipulator_trial(self, request, response):
        if self.driver.guard.armed or not self.driver.session.stopped(self.driver.stopped_since):
            response.success, response.message = False, 'Fresh chassis stop required for arm trial'
        else:
            response.success, response.message = self.driver.session.manipulator.trial_up_2mm()
        return response

    def command(self, message):
        guard = self.driver.guard
        if guard.armed and not guard.teleop:
            guard.stop('MIXED_COMMAND_INPUT')
            return
        try:
            if message.header.frame_id != 'base_link' or self.count_publishers('/teleop/cmd_vel') != 1:
                raise ValueError('Exactly one Teleop publisher and base_link required')
            value = message.twist
            wheels = twist_to_wheels([self.translation_sign * value.linear.x,
                                      self.translation_sign * value.linear.y, value.linear.z,
                                      value.angular.x, value.angular.y, value.angular.z])
            stamp = message.header.stamp.sec + message.header.stamp.nanosec / 1e9
            wall = self.driver.get_clock().now().nanoseconds / 1e9
            if not math.isfinite(stamp) or not -0.05 <= wall-stamp <= 0.15 or stamp <= self.last_stamp:
                raise ValueError('Stale or repeated command')
            self.last_stamp = stamp
            if not guard.armed:
                if not any(wheels):
                    return
                response = self.driver.arm(None, Trigger.Response(), teleop=True)
                if not response.success:
                    return
                # The first fresh command precedes the internal start by a few ms.
                guard.last_stamp = stamp - 0.001
            guard.receive(NAMES, wheels, stamp, time.monotonic(),
                          wall)
            if not guard.armed:
                age = self.driver.get_clock().now().nanoseconds / 1e9 - stamp
                self.get_logger().warning(f'Teleop rejected: {guard.reason}; input age={age:.3f}s')
        except ValueError as error:
            guard.stop('INVALID_TELEOP: ' + str(error))
