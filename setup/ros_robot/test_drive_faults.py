"""Fault injection for the physical driver. Uses in-process fakes and local datagrams only."""
from contextlib import ExitStack
import fcntl
import math
import multiprocessing as mp
from pathlib import Path
import runpy
import socket
import struct
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from driver import Driver
from lidar_startup import ScanWindow, launch_c1, stable
from manipulator import Manipulator
from robomaster import algo, client, protocol
from safety import Guard, NAMES, zero_guardian
from transport import Session
from verify_teleop_loss import observed_motion, recent_stop

SETUP = Path(__file__).resolve().parents[1]
STAND = runpy.run_path(str(SETUP/'s1-drive-wheels-stand.py'))


class DriverFaultTests(unittest.TestCase):
    def test_command_after_deadline_cannot_hide_timeout(self):
        g = Guard()
        g.arm(10,100,True,True,False,continuous=True)
        g.receive(NAMES,[8.]*4,100.01,10.01,100.01)
        self.assertTrue(any(g.step(10.02,.05,True,False)))
        g.receive(NAMES,[8.]*4,100.28,10.28,100.28)
        self.assertEqual(g.step(10.28,.05,True,False),[0]*4)
        self.assertEqual(g.reason,'COMMAND_OR_TELEMETRY_TIMEOUT')

    def test_child_owns_all_wheel_writes_and_discards_resume(self):
        ctx = mp.get_context('spawn')
        with ExitStack() as stack:
            parent, child, driver, robot = [stack.enter_context(s) for _ in range(2)
                                           for s in socket.socketpair(socket.AF_UNIX,socket.SOCK_DGRAM)]
            parent.settimeout(2); robot.settimeout(2)
            ready, done = ctx.Event(), ctx.Event()
            lease, trip = ctx.RawValue('d',time.monotonic()+3), ctx.RawValue('b',False)
            task = ctx.Process(target=zero_guardian,args=(driver,b'ZERO',lease,trip,done,ready,child))
            task.start()
            try:
                self.assertTrue(ready.wait(2))
                def submit(payload):
                    parent.send(struct.pack('!d',time.monotonic()+.15)+payload)
                    return parent.recv(1)
                self.assertEqual(submit(b'MOVE'),b'K')
                self.assertEqual(robot.recv(32),b'MOVE')
                self.assertEqual(robot.recv(32),b'ZERO')  # independent expiry, parent sends nothing
                self.assertTrue(trip.value)
                self.assertEqual(submit(b'STALE MOVE'),b'Z')
                for _ in range(3):
                    self.assertEqual(robot.recv(32),b'ZERO')
            finally:
                done.set(); task.join(3)
                if task.is_alive():task.kill();task.join()
            self.assertEqual(task.exitcode,0)

    def test_temporary_stop_send_errors_do_not_end_guardian(self):
        failures = []
        sock = Mock(); done = threading.Event()
        def send(packet):
            failures.append(packet)
            if len(failures) < 8:
                raise OSError('USB unavailable')
            done.set()
            return len(packet)
        sock.send.side_effect = send
        with patch('safety.mp.parent_process',return_value=NS(is_alive=lambda:True)), patch('safety.time.sleep'):
            zero_guardian(sock,b'ZERO',NS(value=0),NS(value=True),done,threading.Event())
        self.assertGreaterEqual(len(failures),8)
        self.assertEqual(set(failures),{b'ZERO'})

    def test_lost_worker_or_heartbeat_requires_reconnect(self):
        s=Session('/unused');now=time.monotonic()
        s.charge.append((now,70));s.samples.append((now,[0]*4))
        s.guardian=Mock();s.guardian.is_alive.return_value=True
        s.subscriptions=NS(_dispatcher_thread=Mock());s.beat=Mock();s.last_heartbeat=now
        self.assertTrue(s.healthy())
        s.guardian.is_alive.return_value=False
        self.assertTrue(s.connection_lost())
        s.guardian.is_alive.return_value=True
        s.tripped=NS(value=False);s.protocol=protocol;s.control=Mock(hostbyte=9)
        s.control.send_msg.side_effect=OSError('lost heartbeat')
        with patch.object(s.heartbeat_done,'wait',return_value=False):s.heartbeat()
        self.assertTrue(s.tripped.value);self.assertTrue(s.connection_lost());self.assertFalse(s.healthy())

    def test_gripper_pause_before_slow_ack_and_mutual_exclusion(self):
        calls=[]; release=threading.Event(); paused=threading.Event()
        def start(proto,receiver):
            calls.append(('open',time.monotonic())); return object()
        def request(proto,receiver):
            self.assertEqual(proto._power,0)
            calls.append(('pause',time.monotonic())); paused.set(); return NS()
        s=NS(control=Mock(),protocol=protocol,healthy=lambda:True,tripped=NS(value=False),
             begin_gripper=start,finish_gripper=lambda ack:release.wait(2),request=request)
        m=Manipulator(s)
        try:
            self.assertTrue(m.submit('open',open_once=True)[0])
            self.assertTrue(m.blocks_chassis())
            self.assertTrue(paused.wait(1.5))
            self.assertLess(calls[1][1]-calls[0][1],1.)
            self.assertTrue(m.blocks_chassis())
        finally:
            release.set();m.close()
        self.assertEqual(m.result['state'],'PULSE_STOP_REQUESTED')
        g=Guard()
        driver=NS(guard=g,get_parameter=lambda _:NS(value=False),count_publishers=lambda _:1,
                  session=NS(manipulator=NS(blocks_chassis=lambda:True)))
        self.assertFalse(Driver.arm(driver,None,NS()).success)
        self.assertFalse(g.armed)

    def test_pinned_sdk_matches_delayed_open_ack_after_pause(self):
        session=Session('/unused')
        channel=Mock()
        sdk=client.Client(9,6,channel)
        sdk.initialize()  # In-memory fake channel; real SDK ACK registration/dispatch.
        sdk._running=True
        sdk._thread=Mock();sdk._thread.is_alive.return_value=False
        session.control, session.protocol, session.tripped=sdk, protocol, NS(value=False)
        session.healthy=lambda:True
        controller=Manipulator(session)
        timeline=[];pending=[]
        def acknowledge(request):
            ack_proto=protocol.ProtoGripperCtrl()
            ack_proto.pack_resp=lambda:b'\x00'
            ack=protocol.Msg(request._receiver,request._sender,ack_proto)
            ack._seq_id=request._seq_id;ack._is_ack=True
            reply=STAND['decode'](ack.pack(is_ack=True),protocol,algo)
            self.assertTrue(reply.unpack_protocol())
            sdk._dispatch_to_send_sync(reply)
        def wire(data):
            message=STAND['decode'](data,protocol,algo)
            if message._buf[1]:  # byte 0 = gripper id, byte 1 = control
                pending.append(message);timeline.append('open')
            else:
                timeline.append('pause')
                acknowledge(message);acknowledge(pending.pop())
                timeline.append('delayed open ACK')
        channel.send.side_effect=wire
        with patch.object(controller.cancelled,'wait',return_value=False), \
             patch.object(threading.Event,'isSet',threading.Event.is_set,create=True):
            controller.run('open',open_once=True)
        self.assertEqual(timeline,['open','pause','delayed open ACK'])
        self.assertEqual(controller.result['state'],'PULSE_STOP_REQUESTED')
        self.assertFalse(sdk._wait_ack_list)
        self.assertFalse(any(event._valid for event in sdk._event_list))
        sdk.stop()

    def test_esc_stop_needs_two_independent_fresh_measurements(self):
        with patch('time.monotonic',return_value=20.):
            self.assertFalse(STAND['stopped']([(1.,[0]*4),(19.99,[0]*4)],0))
            self.assertTrue(STAND['stopped']([(19.94,[0]*4),(19.99,[0]*4)],0))
        s=Session('/unused')
        s.record_esc(([0]*4,[],[1]*4,[]));s.record_esc(([0]*4,[],[1]*4,[]))
        self.assertEqual(len(s.samples),1)

    def test_malformed_dds_never_enters_dispatch(self):
        s=Session('/unused');s.subjects=((NS(_subject_id=3),36),)
        def packet(payload):
            p=protocol.ProtoPushPeriodMsg();p.pack_req=lambda:bytes([0,3])+payload
            message=STAND['decode'](protocol.Msg(9,201,p).pack(),protocol,algo)
            self.assertTrue(message.unpack_protocol())
            return message
        self.assertFalse(s.valid_subject(packet(bytes(1))))
        self.assertTrue(s.valid_subject(packet(bytes(36))))

    def test_binary_stand_disables_sdk_even_on_lost_enable_ack(self):
        class FakeRoute:
            def request_connection(self,*args):return True, 'local', 'remote'
            def close(self):pass
        client=Mock();client.hostbyte=201
        sent=[]
        def answer(message,timeout):
            cmd=message.get_proto()
            sent.append(cmd)
            if isinstance(cmd,protocol.ProtoSetSdkMode) and cmd._enable:
                return None
            return NS(get_proto=lambda:NS(_retcode=0,_angle=90))
        client.send_sync_msg.side_effect=answer
        fake_sdk=(protocol,algo,NS(Client=Mock(return_value=client)),
                  NS(Connection=Mock,SdkConnection=FakeRoute,config=NS(),CONNECTION_WIFI_STA='sta'),
                  NS(Chassis=Mock()),NS(Subscriber=Mock()),None)
        with self.assertRaisesRegex(RuntimeError,'ProtoSetSdkMode'):
            STAND['run'](NS(local_ip='local',robot_ip='remote'),fake_sdk)
        self.assertEqual([p._enable for p in sent if isinstance(p,protocol.ProtoSetSdkMode)],[1,0])

    def test_verify_without_pulse_creates_no_command_endpoints(self):
        import verify
        node=Mock()
        with patch('sys.argv',['verify.py']), patch.object(verify,'Node',return_value=node), \
             patch.object(verify.rclpy,'init'), patch.object(verify.rclpy,'shutdown'), \
             patch.object(verify.rclpy,'spin_once',side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            verify.main()
        node.create_publisher.assert_not_called()
        node.create_client.assert_not_called()

    def test_valid_sdk_route_ack_states_and_matching_peer(self):
        msg=protocol.Msg(201,9,protocol.ProtoSetSdkConnection())
        def response(state):
            p=protocol.ProtoSetSdkConnection();p.pack_resp=lambda:bytes([0,state,192,168,42,3])
            reply=protocol.Msg(9,201,p);reply._seq_id=msg._seq_id;reply._is_ack=True
            return reply.pack(is_ack=True)
        for state,allowed,peer in [(0,True,('a',1)),(2,True,('a',1)),(1,False,('a',1)),(0,False,('b',1))]:
            sock=Mock();sock.recvfrom.return_value=response(state),peer
            self.assertEqual(STAND['switch_route'](sock,msg,('a',1),protocol,algo,'local')[0],allowed)

    def test_clock_epoch_resets_ingress_watermark_after_rollback(self):
        s=Mock(tripped=NS(value=False));g=Guard();g.arm(10,100,True,True,False,teleop=True)
        driver=NS(guard=g,session=s,previous=10.,previous_wall=100.,get_clock=lambda:NS(now=lambda:NS(nanoseconds=90_000_000_000)),
                  teleop_ingress=NS(last_stamp=100.),count_publishers=lambda _:1,get_parameter=lambda _:NS(value=False),
                  publish_motion=Mock(side_effect=StopIteration))
        with patch('driver.time.monotonic',return_value=11.),self.assertRaises(StopIteration):
            Driver.tick(driver)
        self.assertEqual(driver.teleop_ingress.last_stamp,90.)
        self.assertFalse(g.armed);s.send.assert_called_once_with([0]*4)

    def test_lidar_rejects_old_replayed_invalid_and_mixed_sources(self):
        w=ScanWindow()
        m=NS(header=NS(frame_id='laser',stamp=NS(sec=100,nanosec=0)),angle_min=0.,angle_max=3.59,angle_increment=.01,
             range_min=.1,range_max=20.,ranges=[1.]*360)
        for i in range(320):
            ns=100*10**9+i*10_000_000
            m.header.stamp.sec,m.header.stamp.nanosec=divmod(ns,10**9)
            w.add(m,'A',1,ns,i*.01)
        self.assertTrue(stable(w.samples,3.2))
        w.add(m,'A',1,ns,3.2);self.assertFalse(w.samples)
        for invalid in ('old','nan','multiple'):
            w=ScanWindow()
            m.ranges = ([math.nan]*360 if invalid=='nan' else [1.]*360)
            w.add(m,'A',2 if invalid=='multiple' else 1,ns+(1_000_000_000 if invalid=='old' else 0),4.)
            self.assertFalse(w.samples)

    def test_loss_probe_does_not_reuse_pre_motion_rpm(self):
        self.assertFalse(observed_motion([(1.1,[12]*4)],1.,2.))
        self.assertTrue(observed_motion([(1.1,[12]*4),(1.15,[12]*4)],1.,2.))
        self.assertFalse(recent_stop([(1.0,[0]*4),(1.05,[0]*4)],1.8,2.))
        self.assertTrue(recent_stop([(1.90,[0]*4),(1.95,[0]*4)],1.8,2.))

    def test_starting_c1_cannot_overlap_active_sdk_or_release_before_fresh_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)/'.config/rtkbot';state.mkdir(parents=True)
            sdk=(state/'ros-driver.lock').open('a');self.addCleanup(sdk.close)
            fcntl.flock(sdk,fcntl.LOCK_EX)
            entered=threading.Event();real_flock=fcntl.flock;child=Mock()
            child.poll.return_value=None;child.wait.return_value=0
            def acquire(fd,how):
                entered.set()
                return real_flock(fd,how)
            def stable_scan():
                with self.assertRaises(BlockingIOError):
                    real_flock(sdk,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with patch('lidar_startup.Path.home',return_value=Path(tmp)),patch('lidar_startup.DEVICE',NS(exists=lambda:True)),\
                 patch('fcntl.flock',side_effect=acquire),patch('lidar_startup.subprocess.Popen',return_value=child) as launch,\
                 patch('lidar_startup.wait',side_effect=stable_scan):
                result=[];thread=threading.Thread(target=lambda:result.append(launch_c1()));thread.start()
                self.assertTrue(entered.wait(1));launch.assert_not_called()
                real_flock(sdk,fcntl.LOCK_UN);thread.join(2)
                self.assertEqual(result,[0]);launch.assert_called_once()


if __name__ == '__main__':
    unittest.main()
