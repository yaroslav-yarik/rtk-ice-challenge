"""One reviewed binary DJI SDK session; no Robot.initialize or arm reset."""
from collections import deque
import fcntl
import hashlib
import json
import math
import multiprocessing as mp
from pathlib import Path
import runpy
import socket
import struct
import sys
import threading
import time
from types import SimpleNamespace
from safety import wheel_proto, zero_guardian


class Session:
    def __init__(self, root):
        self.root = Path(root)
        self.samples, self.charge = deque(maxlen=100), deque(maxlen=20)
        self.imu = deque(maxlen=20)
        self.motion = {name: deque(maxlen=200) for name in ('position', 'attitude', 'velocity')}
        self.motion_status = {name: 'not requested' for name in self.motion}
        self.enabled = False
        self.send_fault = False
        self.video_started = False
        self.original_mode = None
        self.control = self.subscriptions = self.guardian = None
        self.control_stream = False
        self.wheel_channel = None
        self.subjects = ()
        self.last_heartbeat = None
        self.heartbeat_done = threading.Event()
        self.mode_file = Path.home() / '.config/rtkbot/ros-driver-original-mode.json'

    def request(self, proto, receiver=9):
        response = self.control.send_sync_msg(self.protocol.Msg(self.control.hostbyte, receiver, proto), timeout=2)
        allowed = (0, 0x50) if isinstance(proto, self.protocol.ProtoSubscribeAddNode) else (0,)
        if response is None or response.get_proto()._retcode not in allowed:
            raise RuntimeError('DJI request failed: ' + type(proto).__name__)
        return response.get_proto()

    def begin_gripper(self, proto, receiver):
        """Send now; consume the matching ACK only after the pause has been dispatched."""
        if not self.control._running or self.tripped.value or not self.healthy():
            raise RuntimeError('SDK connection unavailable for gripper pulse')
        message = self.protocol.Msg(self.control.hostbyte, receiver, proto)
        event = self.control._ack_register_identify(message)
        if event is None:
            raise RuntimeError('No SDK acknowledgement slot for gripper')
        try:
            self.control.send_msg(message)
        except BaseException:
            self.control._ack_unregister_identify(event._ident)
            event._valid = False
            raise
        return event

    def finish_gripper(self, event):
        # CheckedUDP already unpacked the reply. Keep the SDK request slot until consumed.
        try:
            received = event._event.wait(2)
            reply = self.control._ack_unregister_identify(event._ident)
            if not received or not isinstance(reply, self.protocol.Msg) or reply.get_proto()._retcode:
                raise RuntimeError('Gripper start acknowledgement missing or rejected')
        finally:
            event._valid = False

    def valid_subject(self, message):
        if (message.cmdset, message.cmdid) != (0x48, 8):
            return True
        push = message.get_proto()
        return any(getattr(subject, '_subject_id', None) == push._msg_id and len(push._data_buf) == size
                   for subject, size in self.subjects)

    def heartbeat(self):
        while not self.heartbeat_done.wait(.5):
            try:
                self.control.send_msg(self.protocol.Msg(self.control.hostbyte, 9, self.protocol.ProtoSdkHeartBeat()))
            except Exception:
                self.send_fault = True
                self.tripped.value = True
                return
            self.last_heartbeat = time.monotonic()

    def open(self):
        self.mode_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = (self.mode_file.parent / 'ros-driver.lock').open('w')
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if self.mode_file.exists():
            raise RuntimeError('Previous SDK cleanup incomplete; inspect original-mode marker before restarting')
        manifest = json.loads((self.root / 'dji-drive-wheels-source.json').read_text())
        sdk_path = self.root / 'dji-wheel-sdk-20261029'
        for item in manifest['files']:
            if hashlib.sha256((sdk_path / item['path']).read_bytes()).hexdigest() != item['sha256']:
                raise RuntimeError('SDK source checksum mismatch: ' + item['path'])
        sys.path.insert(0, str(sdk_path))
        from robomaster import protocol, algo, client, conn, chassis, dds, battery
        self.protocol = protocol
        helper = runpy.run_path(str(self.root / 's1-drive-wheels-stand.py'))
        self.stopped = lambda since: helper['stopped'](list(self.samples), since)
        if not hasattr(threading.Event, 'isSet'):
            threading.Event.isSet = threading.Event.is_set

        class CheckedUDP(conn.Connection):
            def create(channel):
                super().create()
                channel._sock.connect(channel._target_addr)
                channel._sock.settimeout(0.2)

            def recv(channel):
                try:
                    data = channel._sock.recv(2048)
                except socket.timeout:
                    return None
                try:
                    message = helper['decode'](data, protocol, algo)
                    if message._receiver != protocol.host2byte(9, 6) or not message.unpack_protocol() or not self.valid_subject(message):
                        return None
                    return message
                except (ValueError, IndexError, struct.error):
                    return None

            def send(channel, data):
                if channel._sock.send(data) != len(data):
                    raise OSError("Incomplete UDP datagram")

            def send_self(channel, data):
                pass  # Receive timeout wakes Client.stop without self-datagrams.

        conn.config.LOCAL_IP_STR, conn.config.ROBOT_IP_STR = '192.168.42.3', '192.168.42.2'
        class CheckedRoute(conn.SdkConnection):
            def switch_remote_route(route, msg, remote_addr, timeout=5):
                return helper['switch_route'](route._sock, msg, remote_addr, protocol, algo, conn.config.LOCAL_IP_STR, timeout)

        route = CheckedRoute()
        try:
            accepted, local, remote = route.request_connection(protocol.host2byte(9, 6), conn.CONNECTION_USB_RNDIS, 'udp')
        finally:
            route.close()
        if not accepted:
            raise RuntimeError('USB binary SDK route rejected')
        self.channel = CheckedUDP(local, remote)
        class CheckedClient(client.Client):
            def send(control, data):
                control._conn.send(data)  # SDK's base implementation hides socket failures.

        self.control = CheckedClient(9, 6, self.channel)
        from robomaster.action import Action
        from sound import RecognizedSound
        self.sound = RecognizedSound(self, Action()._get_next_action_id())
        from manipulator import Manipulator
        self.manipulator = Manipulator(self)
        self.control.start()
        self.api = chassis.Chassis(SimpleNamespace(client=self.control, action_dispatcher=None))
        robot = SimpleNamespace(client=self.control)
        sizes = {dds.DDS_GIMBAL_POS: 9, dds.DDS_ESC: 36, dds.DDS_BATTERY: 10, dds.DDS_POSITION: 12, dds.DDS_ATTITUDE: 12,
                 dds.DDS_VELOCITY: 24, dds.DDS_IMU: 24, dds.DDS_ARM: 9}
        class CheckedSubscriber(dds.Subscriber):
            def add_subject_info(subscriber, subject, callback, *args):
                self.subjects += ((subject, sizes[subject.name]),)
                return super().add_subject_info(subject, callback, *args)
        self.subscriptions = CheckedSubscriber(robot)
        robot.dds = self.subscriptions
        self.subscriptions.start()
        context = mp.get_context('spawn')
        # Aligned scalars on this 64-bit Pi: a paused parent cannot retain a mutex needed by the guardian.
        self.lease = context.RawValue('d', time.monotonic() + 20)
        self.tripped = context.RawValue('b', False)
        self.done, ready = context.Event(), context.Event()
        packet = protocol.Msg(self.control.hostbyte, self.api._host, wheel_proto(protocol, [0] * 4)).pack()
        self.zero_packet = packet
        self.wheel_channel, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.wheel_channel.settimeout(.15)
        self.guardian = context.Process(target=zero_guardian, args=(
            self.channel._sock, packet, self.lease, self.tripped, self.done, ready, receiver))
        try:
            self.guardian.start()
        finally:
            receiver.close()
        if not ready.wait(4):
            raise RuntimeError('Independent zero guardian not ready')
        with self.mode_file.open('x') as marker:
            marker.write(json.dumps({'state': 'initializing', 'original_mode': None}))
            marker.flush()
            import os
            os.fsync(marker.fileno())
        self.mode_file.chmod(0o600)
        self.enabled = True  # Enable ACK loss still requires confirmed cleanup.
        self.request(protocol.ProtoSetSdkMode())
        self.original_mode = self.request(protocol.ProtoGetRobotMode())._mode
        self.mode_file.write_text(json.dumps({'original_mode': self.original_mode}))
        self.mode_file.chmod(0o600)
        free = protocol.ProtoSetRobotMode()
        free._mode = 0
        self.request(free)

        self.last_heartbeat = time.monotonic()
        self.beat = threading.Thread(target=self.heartbeat, daemon=True)
        self.beat.start()
        reset = protocol.ProtoSubNodeReset()
        reset._node_id = self.control.hostbyte
        self.request(reset)
        node = protocol.ProtoSubscribeAddNode()
        node._node_id = self.control.hostbyte
        self.request(node)
        esc, charge = chassis.EscSubject(), battery.BatterySubject()
        esc.freq, charge.freq = 20, 5
        if not self.subscriptions.add_subject_info(esc, self.record_esc, (), {}):
            raise RuntimeError('ESC subscription rejected')
        if not self.subscriptions.add_subject_info(charge, lambda value: self.charge.append((time.monotonic(), value)), (), {}):
            raise RuntimeError('Battery subscription rejected')
        self.send([0] * 4)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not (self.healthy() and self.stopped(0)):
            time.sleep(0.05)
        if not self.healthy() or not self.stopped(0) or self.tripped.value:
            raise RuntimeError('Fresh USB telemetry/initial stop not verified')

    def record_esc(self, value):
        counters = tuple(value[2])
        if self.samples and self.samples[-1][2] == counters:
            return
        self.samples.append((time.monotonic(), list(value[0]), counters))

    def record_motion(self, name, value):
        size = 6 if name == 'velocity' else 3
        try:
            values = tuple(float(item) for item in value)
            if len(values) != size or not all(math.isfinite(item) for item in values):
                raise ValueError('Invalid SDK motion values')
        except (TypeError, ValueError, OverflowError):
            self.motion_status[name] = 'invalid sample'
            return
        self.motion[name].append((time.monotonic(), time.time_ns(), values))
        self.motion_status[name] = 'receiving'

    def start_odometry(self):
        from robomaster import chassis
        for name, subject in (('position', chassis.PositionSubject(cs=1)),
                              ('attitude', chassis.AttiInfoSubject()),
                              ('velocity', chassis.VelocitySubject())):
            subject.freq = 20
            self.motion_status[name] = 'waiting for data'
            try:
                accepted = self.subscriptions.add_subject_info(subject,
                    lambda value, key=name: self.record_motion(key, value), (), {})
                if not accepted:
                    self.motion_status[name] = 'subscription rejected'
            except Exception as error:
                self.motion_status[name] = 'subscription error: ' + type(error).__name__
            print('SDK ' + name + ': ' + self.motion_status[name], flush=True)

    def workers_alive(self):
        dispatcher = getattr(self.subscriptions, '_dispatcher_thread', None)
        beat = getattr(self, 'beat', None)
        return (self.guardian is not None and self.guardian.is_alive()
                and dispatcher is not None and dispatcher.is_alive() and beat is not None and beat.is_alive()
                and self.last_heartbeat is not None and time.monotonic() - self.last_heartbeat < 2)

    def healthy(self):
        now = time.monotonic()
        return bool(not self.send_fault and self.workers_alive()
                    and self.samples and self.charge and now - self.samples[-1][0] < 0.3
                    and now - self.charge[-1][0] < 1 and 0 <= self.charge[-1][1] <= 100)

    def connection_lost(self):
        now = time.monotonic()
        return bool(self.send_fault or not self.workers_alive() or not self.samples or not self.charge
                    or now - self.samples[-1][0] > 3 or now - self.charge[-1][0] > 3)

    def record_imu(self, value):
        try:
            values = tuple(float(item) for item in value)
            if len(values) != 6 or not all(math.isfinite(item) for item in values):
                return
            self.imu.append((time.monotonic(), values))
        except (TypeError, ValueError, OverflowError):
            return

    def start_imu(self):
        from robomaster.chassis import ImuSubject
        subject = ImuSubject()
        subject.freq = 20
        try:
            if not self.subscriptions.add_subject_info(subject, self.record_imu, (), {}):
                print('SDK IMU subscription rejected', flush=True)
        except Exception as error:
            print('SDK IMU subscription error: ' + type(error).__name__, flush=True)

    def send(self, speeds):
        if any(speeds) and not self.control_stream:
            raise RuntimeError('Wheel control stream not started')
        deadline = time.monotonic() + (.35 if self.control_stream else 20)
        try:
            if not self.control._running:
                raise OSError('SDK command client stopped')
            message = self.protocol.Msg(self.control.hostbyte, self.api._host, wheel_proto(self.protocol, speeds))
            message._need_ack = 0
            frame = struct.pack('!d', deadline) + message.pack()
            self.wheel_channel.send(frame)
            if self.wheel_channel.recv(1) not in (b'K', b'Z'):
                raise OSError('Independent wheel sender failed')
        except Exception:
            self.send_fault = True
            self.tripped.value = True
            raise

    def video_control(self, control, enabled):
        command = self.protocol.ProtoStreamCtrl()
        command._ctrl, command._state = control, int(enabled)
        command._conn_type, command._resolution = 1, 0  # USB RNDIS, native 720p.
        self.request(command, self.protocol.host2byte(1, 0))

    def start_video(self):
        self.video_started = True
        for control in (1, 2):
            self.video_control(control, True)

    def close(self):
        errors = []
        auto_recoverable = False
        try:
            stopping_since = time.monotonic()
            if self.enabled:
                try:
                    self.send([0] * 4)
                except Exception as error:
                    errors.append('Zero send failed: ' + str(error))
            if hasattr(self, 'sound'):
                self.sound.close()
            if hasattr(self, 'manipulator'):
                try:
                    self.manipulator.close()
                except Exception as error:
                    errors.append('Manipulator cleanup failed: ' + str(error))
                else:
                    auto_recoverable = (not self.manipulator.fault
                                        and not self.manipulator.arm_pending
                                        and not self.manipulator.gripper_pending
                                        and self.original_mode is not None)
            if self.guardian is not None:
                if not self.guardian.is_alive() and self.enabled:
                    # A dead child cannot send its final zero. Parent may send only this fixed stop packet.
                    try:
                        self.channel._sock.send(self.zero_packet)
                    except OSError as error:
                        errors.append('Fallback zero failed: ' + str(error))
                self.done.set()
                self.guardian.join(3)
                if self.guardian.is_alive():
                    raise RuntimeError('Zero guardian still running')
            if self.enabled and hasattr(self, 'stopped'):
                deadline = time.monotonic() + 0.8
                while time.monotonic() < deadline and not self.stopped(stopping_since):
                    time.sleep(0.02)
                if not self.stopped(stopping_since):
                    errors.append('Fresh ESC stop not confirmed during cleanup')
            if self.subscriptions:
                self.subscriptions.stop()
            if self.video_started:
                for control in (2, 1):
                    try:
                        self.video_control(control, False)
                    except Exception as error:
                        print('Camera cleanup warning: ' + str(error), flush=True)
                self.video_started = False
            if self.enabled:
                reset = self.protocol.ProtoSubNodeReset()
                reset._node_id = self.control.hostbyte
                cleanup = [reset]
                if self.original_mode is not None:
                    mode = self.protocol.ProtoSetRobotMode()
                    mode._mode = self.original_mode
                    cleanup.append(mode)
                disable = self.protocol.ProtoSetSdkMode()
                disable._enable = 0
                cleanup.append(disable)
                for command in cleanup:
                    try:
                        self.request(command)
                    except Exception as error:
                        errors.append(str(error))
                if not errors and self.mode_file.exists():
                    self.mode_file.unlink()
                elif self.mode_file.exists():
                    marker = json.loads(self.mode_file.read_text())
                    marker['auto_recoverable'] = auto_recoverable
                    self.mode_file.write_text(json.dumps(marker))
        finally:
            if getattr(self, 'wheel_channel', None) is not None:
                self.wheel_channel.close()
            self.heartbeat_done.set()
            if hasattr(self, 'beat'):
                self.beat.join(1)
            if self.control:
                self.control.stop()
            if hasattr(self, 'lock'):
                self.lock.close()
        if errors:
            raise RuntimeError('SDK cleanup incomplete: ' + '; '.join(errors))
