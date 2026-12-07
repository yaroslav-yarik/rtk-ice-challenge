import math
import multiprocessing as mp
import socket
import time
import unittest
from safety import Guard, NAMES, zero_guardian, wheel_proto, twist_to_wheels


class SafetyTest(unittest.TestCase):
    def test_navigation_has_no_five_second_ceiling_but_lost_commands_stop(self):
        guard=Guard();guard.arm(10,100,True,True,False,continuous=True)
        for index in range(1,401):
            now=10+index*.05;wall=100+index*.05
            guard.receive(NAMES,[2.]*4,wall,now,wall)
            guard.step(now,.05,True,False)
            self.assertTrue(guard.armed)
        guard.step(30.25,.05,True,False)
        self.assertFalse(guard.armed)

    def test_camera_commands_use_same_sdk_and_usb_target(self):
        import sys
        from pathlib import Path
        from unittest.mock import Mock
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dji-wheel-sdk-20261029'))
        from robomaster import protocol
        from transport import Session
        session = Session('/unused')
        session.protocol, session.request = protocol, Mock()
        session.start_video()
        self.assertEqual([call.args[0].pack_req() for call in session.request.call_args_list],
                         [b'\x01\x11\x00', b'\x02\x11\x00'])
        self.assertTrue(all(call.args[1] == protocol.host2byte(1,0) for call in session.request.call_args_list))
        session.video_control(2, False)
        self.assertEqual(session.request.call_args.args[0].pack_req(), b'\x02\x10\x00')

    def test_teleop_geometry_and_bounds(self):
        self.assertEqual(twist_to_wheels([0.] * 6), [0.] * 4)
        self.assertTrue(all(value < 0 for value in twist_to_wheels([.08,0,0,0,0,0])))
        self.assertTrue(all(value > 0 for value in twist_to_wheels([-.08,0,0,0,0,0])))
        right, left, rear_left, rear_right = twist_to_wheels([0,0,0,0,0,.3])
        self.assertGreater(right, 0)
        self.assertGreater(rear_right, 0)
        self.assertLess(left, 0)
        self.assertLess(rear_left, 0)
        sideways = twist_to_wheels([0,1,0,0,0,0])
        self.assertEqual([value > 0 for value in sideways], [False,True,False,True])
        self.assertEqual(twist_to_wheels([0,-1,0,0,0,0]), [-value for value in sideways])
        combined = twist_to_wheels([2,2,0,0,0,10])
        self.assertAlmostEqual(max(abs(value*30/math.pi) for value in combined),1000)
        self.assertTrue(all(value<0 for value in twist_to_wheels([.01,0,0,0,0,0])))
        for values in ([3.51,0,0,0,0,0], [0,0,0,0,0,11], [0,0,1,0,0,0], [math.nan]*6):
            with self.assertRaises(ValueError):
                twist_to_wheels(values)

    def test_teleop_zero_idle_and_loss_of_moving_stream(self):
        guard = Guard()
        guard.arm(10, 100, True, True, False, teleop=True)
        self.assertEqual(guard.step(12, .05, True, False), [0]*4)
        self.assertTrue(guard.armed)
        guard.receive(NAMES, [1.]*4, 102.01, 12.01, 102.01)
        self.assertTrue(any(guard.step(12.05, .05, True, False)))
        guard.step(12.22, .05, True, False)
        self.assertFalse(guard.armed)
        guard.arm(20, 110, True, True, False, teleop=True)
        guard.step(80.01, .05, True, False)
        self.assertTrue(guard.armed)

    def test_official_wheel_packet(self):
        import struct
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dji-wheel-sdk-20261029'))
        from robomaster import protocol
        self.assertEqual(wheel_proto(protocol, [1, 2, 3, 4]).pack_req(), struct.pack('<hhhh', 1, -2, -3, 4))
        for speeds in ([1001] * 4, [1.0] * 4, [0] * 3):
            with self.assertRaises(ValueError):
                wheel_proto(protocol, speeds)

    def armed(self):
        guard = Guard()
        guard.arm(10, 100, True, True, False)
        return guard

    def test_admission(self):
        for healthy, stopped, tripped in [(False, True, False), (True, False, False), (True, True, True)]:
            with self.assertRaises(ValueError):
                Guard().arm(10, 100, healthy, stopped, tripped)

    def test_invalid_or_replayed_commands_stop(self):
        for names, velocities, stamp in [(NAMES, [math.nan] * 4, 100.01),
                (NAMES, [1000.] * 4, 100.01), (NAMES, [1.] * 4, 99),
                (NAMES, [1.] * 4, 100), (NAMES[:3], [1.] * 4, 100.01),
                (NAMES, [1.] * 3, 100.01), (NAMES, [1.] * 4, 101)]:
            guard = self.armed()
            guard.receive(names, velocities, stamp, 10.01, 100.01)
            self.assertFalse(guard.armed)
            self.assertEqual(guard.step(10.02, .05, True, False), [0] * 4)

    def test_ramp_timeout_and_latched_stop(self):
        guard = self.armed()
        guard.receive(NAMES, [2.] * 4, 100.01, 10.01, 100.01)
        self.assertEqual(guard.step(10.05, .05, True, False), [4] * 4)
        self.assertEqual(guard.step(10.22, .05, True, False), [0] * 4)
        guard.receive(NAMES, [2.] * 4, 100.23, 10.23, 100.23)
        self.assertFalse(guard.armed)

    def test_navigation_brakes_immediately_and_stops_before_reversal(self):
        guard=Guard();guard.arm(10,100,True,True,False,continuous=True)
        guard.receive(NAMES,[10.]*4,100.01,10.01,100.01)
        self.assertEqual(guard.step(10.05,.05,True,False),[15]*4)
        guard.current=[100.]*4
        guard.receive(NAMES,[2.]*4,100.06,10.06,100.06)
        self.assertEqual(guard.step(10.1,.05,True,False),[19]*4)
        guard.receive(NAMES,[-2.]*4,100.11,10.11,100.11)
        self.assertEqual(guard.step(10.15,.05,True,False),[0]*4)
        self.assertEqual(guard.step(10.2,.05,True,False),[-15]*4)
        guard.receive(NAMES,[0.]*4,100.21,10.21,100.21)
        self.assertEqual(guard.step(10.25,.05,True,False),[0]*4)

    def test_health_watchdog_and_five_second_ceiling(self):
        for healthy, tripped, now in [(False, False, 10.02), (True, True, 10.02), (True, False, 15.01)]:
            guard = self.armed()
            guard.receive(NAMES, [2.] * 4, 105.01, now, 105.01)
            self.assertEqual(guard.step(now, .05, healthy, tripped), [0] * 4)
            self.assertFalse(guard.armed)

    def test_independent_guardian_lease_latches(self):
        context = mp.get_context('spawn')
        receive = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receive.bind(('127.0.0.1', 0))
        receive.settimeout(2)
        send = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        send.connect(receive.getsockname())
        lease = context.RawValue('d', time.monotonic() + 0.4)
        trip = context.RawValue('b', False)
        self.assertFalse(hasattr(lease, 'get_lock'))
        self.assertFalse(hasattr(trip, 'get_lock'))
        done, ready = context.Event(), context.Event()
        process = context.Process(target=zero_guardian, args=(send, b'ZERO', lease, trip, done, ready))
        process.start()
        try:
            self.assertTrue(ready.wait(2))
            self.assertEqual(receive.recv(20), b'ZERO')
            self.assertTrue(trip.value)
            lease.value = time.monotonic() + 10
            self.assertEqual(receive.recv(20), b'ZERO')
        finally:
            done.set()
            process.join(3)
            self.assertFalse(process.is_alive())
            send.close()
            receive.close()


if __name__ == '__main__':
    unittest.main()
