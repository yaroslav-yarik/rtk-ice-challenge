"""Official DJI drive_wheels stand test; never changes arm registration.

Uses an isolated, reviewed DJI SDK source directory. Wheels must be suspended.
SDK enable/disable is temporary; Robot.initialize/reset are deliberately not used.
"""
import argparse
import ipaddress
import json
import multiprocessing as mp
from pathlib import Path
import socket
import struct
import sys
import threading
import time
from types import SimpleNamespace


def report(event, **data):
    print(json.dumps(dict(event=event, **data)), flush=True)


def decode(data, protocol, algo):
    if len(data) < 13 or data[0] != 0x55:
        raise ValueError('Invalid header')
    if (data[2] & 3) * 256 + data[1] != len(data):
        raise ValueError('Invalid frame length')
    if algo.crc8_calc(data[:3]) != data[3]:
        raise ValueError('Invalid header CRC')
    if algo.crc16_calc(data[:-2]) != struct.unpack_from('<H', data, len(data)-2)[0]:
        raise ValueError('Invalid frame CRC')
    message, rest = protocol.decode_msg(bytearray(data))
    if message is None or rest:
        raise ValueError('Incomplete message')
    return message


def switch_route(sock, message, remote, protocol, algo, local_ip, timeout=5):
    sock.settimeout(timeout)
    sock.sendto(message.pack(), remote)
    data, peer = sock.recvfrom(1024)
    response = decode(data, protocol, algo)
    if (peer != remote or not response.is_ack or response._seq_id != message._seq_id
            or response._receiver != message._sender or response._sender != message._receiver
            or (response.cmdset, response.cmdid) != (message.cmdset, message.cmdid)
            or not response.unpack_protocol()):
        return False, None
    return response.get_proto()._state in (0, 2), local_ip


def watchdog(channel, stop_packet, ready, done, seconds):
    """Independent process retains the UDP socket even if the worker dies."""
    ready.set()
    deadline = time.monotonic() + seconds
    parent = mp.parent_process()
    while not done.wait(0.02) and time.monotonic() < deadline and parent.is_alive():
        pass
    try:
        for _ in range(5):
            channel.send(stop_packet)
            time.sleep(0.04)
        report('WATCHDOG_STOP_SENT')
    finally:
        channel.close()


def pulse(api, rpm, sleep=time.sleep):
    if type(rpm) is not int or rpm not in (0, 35, 150, 200):
        raise ValueError('Stand RPM must be 0, 35, 150 or 200')
    try:
        if not api.drive_wheels(rpm, rpm, rpm, rpm, timeout=1.0):
            raise RuntimeError('Wheel command rejected')
        sleep(0.7)
    finally:
        if not api.drive_wheels(0, 0, 0, 0):
            raise RuntimeError('Normal stop not acknowledged; watchdog remains active')


def stopped(samples, since):
    recent = [s for s in samples if s[0] >= since]
    if len(recent) < 2:
        return False
    first, last = recent[-2:]
    now = time.monotonic()
    if not (0 < last[0] - first[0] <= .2 and 0 <= now-last[0] and now-first[0] < .5):
        return False
    return all(len(row[1]) == 4 and all(abs(v) <= 8 for v in row[1]) for row in (first, last))


def run(args, sdk):
    protocol, algo, client, conn, chassis, dds, battery = sdk
    # Compatibility for the unmodified 2020 SDK on current Python.
    if not hasattr(threading.Event, 'isSet'):
        threading.Event.isSet = threading.Event.is_set

    class CheckedUDP(conn.Connection):
        def create(self):
            super().create()
            self._sock.connect(self._target_addr)
            self._sock.settimeout(0.2)
            self._reported_drop = False

        def recv(self):
            try:
                data = self._sock.recv(2048)
            except socket.timeout:
                return None
            try:
                message = decode(data, protocol, algo)
                if (message.cmdset, message.cmdid) == (0x3f, 0x20):
                    report('WHEEL_REPLY', sender=message._sender, receiver=message._receiver,
                           seq=message._seq_id, ack=message.is_ack)
                if message._receiver != protocol.host2byte(9, 6):
                    if not self._reported_drop:
                        report('UNEXPECTED_RECEIVER', receiver=message._receiver,
                               cmdset=message.cmdset, cmdid=message.cmdid)
                        self._reported_drop = True
                    return None
                if not message.unpack_protocol():
                    return None
                return message
            except (ValueError, IndexError, struct.error):
                return None

        def send_self(self, _data):
            pass  # recv timeout wakes Client.stop; connected UDP rejects self traffic.

        def send(self, data):
            self._sock.send(data)

    conn.config.LOCAL_IP_STR = args.local_ip
    conn.config.ROBOT_IP_STR = args.robot_ip
    class CheckedRoute(conn.SdkConnection):
        def switch_remote_route(self, message, remote, timeout=5):
            return switch_route(self._sock, message, remote, protocol, algo, args.local_ip, timeout)
    route = CheckedRoute()
    try:
        accepted, local, remote = route.request_connection(protocol.host2byte(9, 6), conn.CONNECTION_WIFI_STA, 'udp')
    finally:
        route.close()
    if not accepted:
        raise RuntimeError('SDK route unavailable; no motor command sent')
    channel = CheckedUDP(local, remote)
    control = client.Client(9, 6, channel)
    control.start()
    api = chassis.Chassis(SimpleNamespace(client=control, action_dispatcher=None))
    robot = SimpleNamespace(client=control)
    subscriptions = dds.Subscriber(robot)
    robot.dds = subscriptions
    subscriptions.start()
    samples, charge = [], []
    heartbeat_done = threading.Event()
    enabled = False
    original_mode = None
    guardian = None

    def request(proto, receiver=9):
        response = control.send_sync_msg(protocol.Msg(control.hostbyte, receiver, proto), timeout=2)
        allowed = (0, 0x50) if isinstance(proto, protocol.ProtoSubscribeAddNode) else (0,)
        if response is None or response.get_proto()._retcode not in allowed:
            raise RuntimeError('SDK request rejected or timed out: ' + type(proto).__name__)
        return response.get_proto()

    def heartbeat():
        while not heartbeat_done.wait(0.5):
            control.send_msg(protocol.Msg(control.hostbyte, 9, protocol.ProtoSdkHeartBeat()))

    def read_arm():
        values = []
        for index in (1, 2):
            proto = protocol.ProtoServoGetAngle()
            proto._id = (index << 5) + 0x19
            values.append(request(proto, protocol.host2byte(3, 5))._angle)
        report('ARM_SERVO_ANGLES', sdk_degrees=values)

    def esc_callback(data):
        counters = tuple(data[2])
        if not samples or samples[-1][2] != counters:
            samples.append((time.monotonic(), list(data[0]), counters))

    beat = threading.Thread(target=heartbeat, daemon=True)
    try:
        read_arm()
        enabled = True  # A lost ACK can still mean the controller switched modes.
        request(protocol.ProtoSetSdkMode())
        original_mode = request(protocol.ProtoGetRobotMode())._mode
        free = protocol.ProtoSetRobotMode()
        free._mode = 0
        request(free)
        report('TEMPORARY_FREE_MODE', original_mode=original_mode)
        beat.start()
        reset = protocol.ProtoSubNodeReset()
        reset._node_id = control.hostbyte
        request(reset)
        node = protocol.ProtoSubscribeAddNode()
        node._node_id = control.hostbyte
        request(node)
        esc_subject = chassis.EscSubject()
        esc_subject.freq = 20
        battery_subject = battery.BatterySubject()
        battery_subject.freq = 5
        if not subscriptions.add_subject_info(esc_subject, esc_callback, (), {}):
            raise RuntimeError('ESC subscription rejected')
        if not subscriptions.add_subject_info(battery_subject, lambda p: charge.append(p), (), {}):
            raise RuntimeError('Battery subscription rejected')
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (not stopped(samples, 0) or not charge):
            time.sleep(0.05)
        if not charge or not 10 <= charge[-1] <= 100:
            raise RuntimeError('Fresh battery telemetry unavailable or too low')
        if not stopped(samples, 0):
            raise RuntimeError('Fresh initial wheel stop not verified')
        report('INITIAL_STOP_VERIFIED', battery=charge[-1], rpm=samples[-1][1])
        stop_packet = protocol.Msg(control.hostbyte, api._host, protocol.ProtoSetWheelSpeed()).pack()
        ready, done = mp.Event(), mp.Event()
        guardian = mp.Process(target=watchdog, args=(channel._sock, stop_packet, ready, done, 1.5))
        guardian.start()
        if not ready.wait(3):
            raise RuntimeError('Watchdog not ready; no motor pulse sent')
        started = time.monotonic()
        try:
            if args.zero_watchdog:
                if not api.drive_wheels(0, 0, 0, 0):
                    raise RuntimeError('Zero command rejected')
                time.sleep(1.9)  # Test independent timeout with zero speeds only.
            else:
                pulse(api, args.rpm)
        finally:
            if not api.drive_wheels(0, 0, 0, 0):
                report('NORMAL_STOP_ACK_MISSING')
            done.set()
            guardian.join(3)
        if guardian.exitcode != 0:
            raise RuntimeError('Independent stop process did not finish successfully')
        stop_time = time.monotonic()
        deadline = stop_time + 2
        while time.monotonic() < deadline and not stopped(samples, stop_time):
            time.sleep(0.05)
        if not stopped(samples, stop_time):
            raise RuntimeError('Final physical stop telemetry not verified')
        moving = [s[1] for s in samples if started <= s[0] < started + 0.7]
        report('FINAL_STOP_VERIFIED', rpm=samples[-1][1], pulse_samples=moving)
        read_arm()
        if args.rpm and not any(all(abs(v) >= args.rpm * 0.4 for v in row) for row in moving):
            raise RuntimeError('Wheel motion not confirmed by ESC telemetry')
    finally:
        if enabled:
            api.drive_wheels(0, 0, 0, 0)
        if guardian is not None and guardian.is_alive():
            done.set()
            guardian.join(3)
        api.stop()
        subscriptions.stop()
        heartbeat_done.set()
        if beat.is_alive():
            beat.join(2)
        try:
            if enabled:
                reset = protocol.ProtoSubNodeReset()
                reset._node_id = control.hostbyte
                cleanup = [('SDK_NODE_CLEARED', reset)]
                if original_mode is not None:
                    restore = protocol.ProtoSetRobotMode()
                    restore._mode = original_mode
                    cleanup.append(('ROBOT_MODE_RESTORED', restore))
                disable = protocol.ProtoSetSdkMode()
                disable._enable = 0
                cleanup.append(('SDK_DISABLED_MANUAL_CONTROL_RESTORED', disable))
                failures = []
                for event, command in cleanup:
                    try:
                        request(command)
                        report(event)
                    except Exception as error:
                        failures.append(event)
                        report('CLEANUP_FAILED', step=event, error=str(error))
                if failures:
                    raise RuntimeError('Cleanup incomplete: ' + ', '.join(failures))
        finally:
            control.stop()


def self_test(sdk):
    from unittest.mock import Mock
    protocol, algo, _client, _conn, chassis, _dds, _battery = sdk
    now = time.monotonic()
    assert stopped([(now-.05, [0, 0, 0, 0]), (now, [1, -2, 3, -4])], now-.06)
    assert not stopped([(now-.05, [0, 0, 0, 0]), (now, [9, 0, 0, 0])], now-.06)
    assert not stopped([(now-1, [0, 0, 0, 0]), (now-1, [0, 0, 0, 0])], 0)
    fake = Mock()
    pulse(fake, 200, sleep=lambda _: None)
    assert fake.drive_wheels.call_args_list[0].args == (200, 200, 200, 200)
    assert fake.drive_wheels.call_args_list[-1].args == (0, 0, 0, 0)
    fake.reset_mock()
    fake.drive_wheels.side_effect = [RuntimeError('send failed'), True]
    try:
        pulse(fake, 35, sleep=lambda _: None)
    except RuntimeError:
        pass
    assert fake.drive_wheels.call_args_list[-1].args == (0, 0, 0, 0)
    for rpm in (-1, 201, 1000, float('nan')):
        try:
            pulse(Mock(), rpm)
        except ValueError:
            pass
        else:
            raise AssertionError('Unsafe stand RPM accepted')
    captured = []
    fake_client = SimpleNamespace(hostbyte=201, send_sync_msg=lambda msg: (
        captured.append(msg) or SimpleNamespace(get_proto=lambda: SimpleNamespace(_retcode=0))))
    actual_api = chassis.Chassis(SimpleNamespace(client=fake_client, action_dispatcher=None))
    assert actual_api.drive_wheels(200, 200, 200, 200)
    assert captured[0].get_proto().pack_req() == struct.pack('<hhhh', 200, -200, -200, 200)
    frame = captured[0].pack()
    assert decode(frame, protocol, algo).cmdid == 0x20
    frame[-1] ^= 1
    try:
        decode(frame, protocol, algo)
    except ValueError:
        pass
    else:
        raise AssertionError('Bad CRC accepted')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(('127.0.0.1', 0))
        receiver.settimeout(3)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.connect(receiver.getsockname())
            ready, done = mp.Event(), mp.Event()
            guard = mp.Process(target=watchdog, args=(sender, b'zero-test', ready, done, 0.1))
            guard.start()
            assert ready.wait(3)
            assert receiver.recv(100) == b'zero-test'
            guard.join(3)
            assert guard.exitcode == 0
    report('DRIVE_WHEELS_STAND_SELF_TEST_OK')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sdk_directory', type=Path)
    parser.add_argument('--robot-ip', type=ipaddress.IPv4Address)
    parser.add_argument('--local-ip', type=ipaddress.IPv4Address)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--self-test', action='store_true')
    modes.add_argument('--zero-watchdog', action='store_true')
    modes.add_argument('--rpm', type=int, choices=(35, 150, 200))
    args = parser.parse_args()
    for name in ('robot_ip', 'local_ip'):
        address = getattr(args, name)
        if address is None:
            if args.self_test:
                continue
            parser.error('--robot-ip and --local-ip must be explicit for robot tests')
        if not address.is_private or address.is_unspecified or address.is_loopback:
            parser.error('Explicit private LAN addresses required')
        setattr(args, name, str(address))
    sys.path.insert(0, str(args.sdk_directory.resolve()))
    from robomaster import protocol, algo, client, conn, chassis, dds, battery
    sdk = (protocol, algo, client, conn, chassis, dds, battery)
    if args.self_test:
        self_test(sdk)
    else:
        run(args, sdk)
