"""Viewing positions and tracking modes for a camera-only DJI gimbal."""
import json
import os
from pathlib import Path
import struct
import threading
import time

from std_srvs.srv import Trigger


STEPS = {
    'left': (-15, 0),
    'right': (15, 0),
    'up': (0, 4),
    'down': (0, -4),
}
YAW_LIMIT, PITCH_LIMIT = 90, 12
MODES = {'hold': 0, 'follow': 2}


class CameraView:
    def __init__(self, node, driver):
        self.driver = driver
        self.session = driver.session
        self.lock = threading.Lock()
        self.result = None
        self.pending = None
        self.action_done = threading.Event()
        self.action_error = ''
        self.sequence = 0
        self.mode = 'hold'  # The SDK session opens in DJI FREE mode.
        self.angle = None
        self.preset_file = Path.home() / '.config/rtkbot/camera-view.json'
        self.preset = None
        if os.environ.get('RTK_CAMERA_GIMBAL') != '1':
            return
        try:
            yaw, pitch = json.loads(self.preset_file.read_text())
            if abs(yaw) <= YAW_LIMIT and abs(pitch) <= PITCH_LIMIT:
                self.preset = yaw, pitch
        except (OSError, ValueError, TypeError):
            pass
        # The field SDK bundle includes DDS but omits the high-level gimbal module.
        from robomaster import dds

        class GimbalPosSubject(dds.Subject):
            name = dds.DDS_GIMBAL_POS
            uid = dds.SUB_UID_MAP[name]
            type = dds.DDS_SUB_TYPE_PERIOD
            angle = None

            def decode(self, buf):
                if len(buf) != 9:
                    self.angle = None
                    return
                yaw_ground, pitch_ground, yaw, _, _ = struct.unpack('<hhhhB', buf)
                self.angle = yaw / 10, pitch_ground / 10, yaw_ground / 10

            def data_info(self):
                return self.angle

        subject = GimbalPosSubject()
        subject.freq = 10
        try:
            if not self.session.subscriptions.add_subject_info(subject, self.update_angle, (), {}):
                node.get_logger().warning('Camera gimbal angle subscription rejected')
        except Exception as error:
            node.get_logger().warning(f'Camera gimbal angle subscription failed: {error}')
        self.session.control.add_handler(self, 'CameraView', CameraView.receive)
        for name in (*STEPS, *MODES, 'center', 'save', 'recall'):
            node.create_service(Trigger, '/camera/view/' + name,
                                lambda req, res, command=name: self.submit(command, res))
        node.create_service(Trigger, '/camera/view/status', self.status)

    def update_angle(self, value):
        if value is not None:
            self.angle = time.monotonic(), *value

    def submit(self, command, response):
        with self.lock:
            if self.pending is not None:
                response.message = 'Камера уже перемещается'
                return response
            if self.session.tripped.value or not self.session.healthy():
                response.message = 'Нет связи с подвесом'
                return response
            if (command in MODES or command == 'save') and not self.session.stopped(self.driver.stopped_since):
                response.message = ('Останови шасси, чтобы зафиксировать ракурс' if command == 'save'
                                    else 'Останови шасси для смены режима подвеса')
                return response
            if self.mode != 'hold' and command in ('left', 'right', 'recall'):
                response.message = 'Для поворота камеры включи удержание направления'
                return response
            angle = self.angle
            if command in STEPS or command == 'save':
                if angle is None or time.monotonic() - angle[0] > 0.5:
                    response.message = 'Нет свежих данных об угле камеры'
                    return response
            target = (0, 0)
            if command in STEPS:
                dyaw, dpitch = STEPS[command]
                target = (max(-YAW_LIMIT, min(YAW_LIMIT, angle[1] + dyaw)) if dyaw else None,
                          max(-PITCH_LIMIT, min(PITCH_LIMIT, angle[2] + dpitch)) if dpitch else None)
            elif command == 'save':
                target = round(angle[1], 1), round(angle[2], 1)
                if abs(target[0]) > YAW_LIMIT or abs(target[1]) > PITCH_LIMIT:
                    response.message = 'Камера вне диапазона сохранения'
                    return response
            elif command == 'recall':
                if self.preset is None:
                    response.message = 'Положение ещё не сохранено'
                    return response
                target = self.preset
            self.sequence += 1
            self.pending = self.sequence % 255 + 1
            self.result = {'id': self.sequence, 'state': 'moving'}
            if command in MODES:
                worker, value = self.set_mode, command
            elif command == 'save':
                worker, value = self.save, (target, (angle[3], angle[2]))
            else:
                worker, value = self.move, target
            threading.Thread(target=worker, args=(value, self.pending), daemon=True).start()
            response.success = True
            response.message = json.dumps(self.result)
            return response

    def set_tracking(self, mode):
        protocol = self.session.protocol
        try:
            if self.session.tripped.value or not self.session.healthy():
                raise RuntimeError('Нет связи с подвесом')
            actual = self.session.request(protocol.ProtoGetRobotMode())._mode
            if actual != MODES[mode]:
                setting = protocol.ProtoSetRobotMode()
                setting._mode = MODES[mode]
                self.session.request(setting)
                actual = self.session.request(protocol.ProtoGetRobotMode())._mode
        except Exception:
            with self.lock:
                self.mode = None
            raise
        with self.lock:
            self.mode = next((name for name, value in MODES.items() if value == actual), None)
            if self.mode != mode:
                raise RuntimeError('DJI не подтвердил режим подвеса')

    def set_mode(self, command, action_id):
        try:
            self.set_tracking(command)
        except Exception as error:
            with self.lock:
                self.finish(action_id, 'error', str(error))
        else:
            with self.lock:
                self.finish(action_id, 'done')

    def save(self, angles, action_id):
        preset, ground_angles = angles
        tmp = self.preset_file.with_suffix('.tmp')
        try:
            if not self.session.stopped(self.driver.stopped_since):
                raise RuntimeError('Останови шасси, чтобы зафиксировать ракурс')
            self.set_tracking('hold')
            # Keep the direction captured at the button press in DJI's ground frame.
            self.rotate(*ground_angles, action_id, coordinate=0)
            tmp.write_text(json.dumps(preset) + '\n')
            tmp.replace(self.preset_file)
            with self.lock:
                self.preset = preset
                self.finish(action_id, 'done')
        except Exception as error:
            with self.lock:
                self.finish(action_id, 'error', 'Не удалось запомнить ракурс: ' + str(error))

    def move(self, target, action_id):
        yaw, pitch = target
        if self.mode != 'hold':
            yaw = None
        try:
            self.rotate(yaw, pitch, action_id, coordinate=4)
        except Exception as error:
            with self.lock:
                self.finish(action_id, 'error', str(error))
        else:
            with self.lock:
                self.finish(action_id, 'done')

    def rotate(self, yaw, pitch, action_id, *, coordinate):
        if self.session.tripped.value or not self.session.healthy():
            raise RuntimeError('Нет связи с подвесом')
        protocol = self.session.protocol
        proto = protocol.ProtoGimbalRotate()
        proto._action_id = action_id
        proto._coordinate = coordinate
        proto._yaw_valid, proto._pitch_valid = int(yaw is not None), int(pitch is not None)
        proto._yaw, proto._pitch = round((yaw or 0) * 10), round((pitch or 0) * 10)
        proto._yaw_speed, proto._pitch_speed = 150, 45
        self.action_error = ''
        self.action_done.clear()
        ack = self.session.request(proto, protocol.host2byte(4, 0))
        if ack._accept == 2:
            return
        if ack._accept != 0:
            raise RuntimeError('Подвес отклонил команду')
        if not self.action_done.wait(8):
            raise RuntimeError('Подвес не подтвердил завершение')
        if self.action_error:
            raise RuntimeError(self.action_error)

    def receive(self, message):
        packet = message.get_proto()
        if not isinstance(packet, self.session.protocol.ProtoGimbalActionPush):
            return
        if packet._action_state in (1, 2):
            with self.lock:
                if self.pending == packet._action_id and not self.action_done.is_set():
                    self.action_error = 'Ошибка движения подвеса' if packet._action_state == 2 else ''
                    self.action_done.set()

    def finish(self, action_id, state, error=''):
        if self.pending == action_id:
            self.pending = None
            self.result = {'id': self.sequence, 'state': state, 'error': error}

    def status(self, request, response):
        with self.lock:
            angle = self.angle
            response.success = True
            response.message = json.dumps({
                **(self.result or {'state': 'idle'}),
                'mode': self.mode,
                'angle': angle[1:3] if angle and time.monotonic() - angle[0] <= 0.5 else None,
                'preset': self.preset,
                'ready': not self.session.tripped.value and self.session.healthy(),
            })
            return response
