"""Ingress tests with inert driver; never opens SDK or drives hardware."""
import ast
import math
from pathlib import Path
import unittest
from unittest.mock import Mock
from types import SimpleNamespace as NS
from safety import Guard, NAMES, twist_to_wheels


def load_callbacks(module, name, methods, clock):
    tree = ast.parse(Path(__file__).with_name(module + ".py").read_bytes())
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == name)
    cls.bases = []
    cls.body = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name in methods]
    env = dict(time=clock, math=math, NAMES=NAMES, twist_to_wheels=twist_to_wheels, Trigger=NS(Response=NS))
    exec(compile(ast.Module(body=[cls], type_ignores=[]), module, "exec"), env)
    return env[name]()


class IngressTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.
        self.clock = NS(monotonic=lambda: self.now)
        self.driver = load_callbacks("driver", "Driver",
            {"command", "arm", "halt", "send_stop", "stop", "stop_navigation"}, self.clock)
        self.ingress = load_callbacks("teleop", "Teleop",
            {"command", "cancel_input", "expire_takeover", "gripper_open_once"}, self.clock)
        self.guard = Guard()
        self.driver.guard, self.driver.teleop_ingress = self.guard, self.ingress
        self.driver.get_clock = lambda: NS(now=lambda: NS(nanoseconds=self.stamp_ns()))
        self.driver.count_publishers = lambda topic: 1
        self.driver.get_parameter = lambda name: NS(value=False)
        self.driver.stopped_since, self.driver.navigation_released_at = 0., None
        self.driver.session = NS(stopped=Mock(return_value=True), healthy=lambda: True, tripped=NS(value=False),
                                send=Mock(), manipulator=NS(blocks_chassis=lambda: False))
        self.ingress.driver = self.driver
        self.ingress.last_stamp = 0.
        self.ingress.source = self.ingress.neutral_after = None
        self.ingress.takeover_started = self.ingress.takeover_last_frame = None
        self.ingress.get_logger = lambda: NS(warning=lambda text: None)
        self.publishers = [NS(endpoint_gid=b"graph", topic_type="geometry_msgs/msg/TwistStamped")]
        self.ingress.get_publishers_info_by_topic = lambda topic: self.publishers

    def stamp_ns(self):
        return round((1000. + self.now) * 1e9)

    def command(self, x=0., y=0., stamp=None, writer=b"opaque writer"):
        self.now += .05
        sec, nanosec = divmod(self.stamp_ns() if stamp is None else stamp, 10**9)
        message = NS(header=NS(frame_id="base_link", stamp=NS(sec=sec, nanosec=nanosec)),
                     twist=NS(linear=NS(x=x, y=y, z=0.), angular=NS(x=0., y=0., z=0.)))
        self.ingress.command(message, {"publisher_gid": {"data": writer}})

    def test_auto_start_strafe_zero_and_next_input(self):
        self.command(y=1.)
        self.assertTrue(self.guard.armed)
        self.assertEqual([value>0 for value in self.guard.target],[False,True,False,True])
        self.command()
        self.assertEqual(self.guard.target,[0]*4)
        self.assertFalse(self.guard.armed)
        self.command()
        self.command(x=1.)
        self.assertTrue(self.guard.armed)

    def test_stale_replay_and_multiple_publishers_do_not_move(self):
        self.command(x=1., stamp=self.stamp_ns() - 10**9)
        self.assertFalse(self.guard.armed)
        self.command()
        self.command(x=1.)
        self.assertTrue(self.guard.armed)
        self.command(x=1., stamp=self.stamp_ns())
        self.assertFalse(self.guard.armed)
        self.publishers.append(self.publishers[0])
        self.command(x=1.)
        self.assertFalse(self.guard.armed)

    def test_one_hold_replaces_navigation_after_confirmed_rest_in_either_callback_order(self):
        for observer_first in (True, False):
            with self.subTest(observer_first=observer_first):
                self.setUp()
                self.assertTrue(self.driver.arm(None, NS(), continuous=True).success)
                self.driver.session.stopped.return_value = False
                if observer_first:
                    self.driver.stop_navigation(None, NS())
                self.command()
                self.assertFalse(self.guard.armed)
                self.assertIsNotNone(self.ingress.takeover_started)
                self.command(x=1.)
                self.assertFalse(self.guard.armed)
                self.assertFalse(self.driver.arm(None, NS(), continuous=True).success)
                self.driver.session.stopped.return_value = True
                self.command(x=1.)
                self.assertTrue(self.guard.teleop)
                target = self.guard.target
                self.driver.stop_navigation(None, NS())
                self.driver.command(NS())
                self.assertTrue(self.guard.teleop)
                self.assertEqual(self.guard.target, target)
                self.driver.session.send.assert_called_once_with([0] * 4)

    def test_a_suspended_or_released_hold_and_global_stop_require_a_new_gesture(self):
        for interrupt in ("release", "gap", "stop", "writer_change"):
            with self.subTest(interrupt=interrupt):
                self.setUp()
                self.assertTrue(self.driver.arm(None, NS(), continuous=True).success)
                self.driver.session.stopped.return_value = False
                self.command()
                self.command(x=1.)
                if interrupt == "release":
                    self.command()
                elif interrupt == "gap":
                    self.now += .21
                elif interrupt == "stop":
                    self.driver.stop(None, NS())
                else:
                    self.command(x=1., writer=b"new writer")
                self.driver.session.stopped.return_value = True
                self.command(x=1.)
                self.assertFalse(self.guard.armed)
                self.command()
                self.command(x=1.)
                self.assertTrue(self.guard.teleop)

    def test_gripper_open_once_requires_disarmed_and_fresh_stop(self):
        driver = self.ingress.driver
        driver.stopped_since = 1.
        driver.session = NS(stopped=Mock(return_value=False),
                            manipulator=NS(submit=Mock(return_value=(True, 'queued'))))
        response = NS()
        self.ingress.gripper_open_once(None, response)
        self.assertFalse(response.success)
        driver.session.manipulator.submit.assert_not_called()
        driver.session.stopped.return_value = True
        driver.guard.armed = True
        self.ingress.gripper_open_once(None, response)
        self.assertFalse(response.success)
        driver.session.manipulator.submit.assert_not_called()
        driver.guard.armed = False
        self.ingress.gripper_open_once(None, response)
        self.assertTrue(response.success)
        driver.session.manipulator.submit.assert_called_once_with('open', open_once=True)


if __name__=='__main__':
    unittest.main()
