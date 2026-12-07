"""Existing SDK owner only: finite commands, passive position and explicit stop evidence."""
from collections import deque
import struct
import threading
import time

STEPS = {'up': (0, 5), 'down': (0, -5), 'forward': (5, 0), 'back': (-5, 0)}
COMMANDS = (*STEPS, 'open', 'close')
CONTROL_ENABLED = False  # Re-enable only after a separately authorized physical arm test.
TRIAL_ENABLED = False  # Whine recurred after the authorized2mm trial; inspect mechanism before another trial.


def decode_position(data):
    if len(data) != 9:
        raise ValueError('Expected nine-byte SDK arm telemetry')
    x, y = struct.unpack_from('<II', data, 1)
    if x > 1000 or y > 1000:
        raise ValueError('Implausible arm coordinate; not a mechanical travel limit')
    return x, y, data[0]


class Manipulator:
    def __init__(self, session):
        self.session, self.worker = session, None
        self.lock = threading.Lock()
        self.cancelled, self.completed, self.position_changed = (threading.Event() for _ in range(3))
        self.closing = self.fault = self.arm_pending = self.gripper_pending = False
        self.action_id = self.push = None
        self.positions = deque(maxlen=20)
        self.last_push = None
        self.trial_used = False
        self.open_once_used = False
        self.telemetry_state = 'not requested'
        self.result = {'state': 'IDLE' if CONTROL_ENABLED else 'DISABLED'}
        session.control.add_handler(self, 'rtk_manipulator', Manipulator.receive)

    def start_telemetry(self):
        from robomaster import dds
        class Position(dds.Subject):
            name, uid, type = dds.DDS_ARM, dds.SUB_UID_MAP[dds.DDS_ARM], dds.DDS_SUB_TYPE_PERIOD
            value = None
            def decode(self, data):
                try:
                    self.value = decode_position(data)
                except (ValueError, struct.error):
                    self.value = None  # Malformed arm telemetry must not terminate shared DDS dispatch.
            def data_info(self):
                return self.value
        subject = Position()
        subject.freq = 10
        try:
            accepted = self.session.subscriptions.add_subject_info(subject, self.record_position, (), {})
            self.telemetry_state = 'waiting' if accepted else 'rejected'
        except Exception as error:
            self.telemetry_state = 'error: ' + type(error).__name__

    def record_position(self, value):
        if value is not None:
            self.positions.append((time.monotonic(), value))
            self.telemetry_state = 'receiving'
            self.position_changed.set()

    def fresh_position(self, since=0):
        if self.positions:
            stamp, value = self.positions[-1]
            if stamp > since and 0 <= time.monotonic()-stamp <= .3:
                return value[:2]
        return None

    def status(self):
        result = dict(self.result, control_enabled=CONTROL_ENABLED, fault=self.fault,
                      telemetry_state=self.telemetry_state, last_push=self.last_push, trial_used=self.trial_used,
                      trial_enabled=TRIAL_ENABLED, open_once_used=self.open_once_used)
        if self.positions:
            stamp, value = self.positions[-1]
            result.update(position_mm=list(value[:2]), position_age_s=round(time.monotonic()-stamp,3),
                          flags_raw=value[2])
        return result

    def receive(self, message):
        proto = message.get_proto()
        p = self.session.protocol
        if not isinstance(proto, p.ProtoRoboticArmMovePush):
            return
        # Device UDP peer and receiver are checked by CheckedUDP before dispatch.
        # Physical trial31.10: the controller's completion sender is (3,0), not the request target(3,6).
        accepted = (message._sender in (p.host2byte(3,0), p.host2byte(3,6), p.host2byte(27,2))
                    and proto._action_id == self.action_id
                    and proto._action_state in (0,1,2,3) and 0 <= proto._percent <= 100)
        self.last_push = dict(sender=message._sender, action_id=proto._action_id,
                              state=proto._action_state, percent=proto._percent, accepted=accepted)
        if accepted and proto._action_state in (1,2):
            self.push = (proto._action_state, proto._percent)
            self.completed.set()

    def submit(self, command, *, open_once=False):
        if command not in COMMANDS:
            return False, 'Unknown manipulator command'
        with self.lock:
            if open_once and (command != 'open' or self.open_once_used):
                return False, 'Only one gripper opening is permitted per SDK session'
            if not CONTROL_ENABLED and not open_once:
                return False, 'Manipulator disabled; physical validation pending'
            if self.closing or self.fault or self.arm_pending or self.gripper_pending or (self.worker and self.worker.is_alive()):
                return False, 'Manipulator busy or previous result uncertain'
            if not self.session.healthy() or self.session.tripped.value:
                return False, 'SDK connection is not healthy'
            if open_once:
                self.open_once_used = True  # Lost ACK must not cause another opening attempt.
            self.cancelled.clear()
            self.completed.clear()
            self.push = self.last_push = None
            self.result = {'state': 'BUSY', 'command': command}
            self.worker = threading.Thread(target=self.run, args=(command,),
                                           kwargs={'open_once': open_once}, daemon=True)
            self.worker.start()
            return True, 'Finite command queued; see manipulator status'

    def blocks_chassis(self):
        with self.lock:
            return (self.closing or self.fault or self.arm_pending or self.gripper_pending
                    or bool(self.worker and self.worker.is_alive()))

    def stop(self):
        self.cancelled.set()
        self.completed.set()
        self.position_changed.set()
        with self.lock:
            if not self.worker or not self.worker.is_alive():
                self.worker = threading.Thread(target=self.finish_stop, daemon=True)
                self.worker.start()
        return True, 'Hardware stop queued; ACK and physical stop are different; inspect status'

    def trial_up_2mm(self):
        with self.lock:
            if not TRIAL_ENABLED:
                return False, 'Trial disabled after recurrent whine; inspect hardware before another step'
            if (self.trial_used or self.closing or self.fault or self.arm_pending or self.gripper_pending
                    or (self.worker and self.worker.is_alive())):
                return False, 'Single test already used, busy, or previous result uncertain'
            if not self.session.healthy() or self.session.tripped.value or self.fresh_position() is None:
                return False, 'Fresh position and healthy SDK required'
            self.trial_used = True  # Consume before dispatch; an uncertain response must never repeat the step.
            self.cancelled.clear()
            self.completed.clear()
            self.push = self.last_push = None
            self.result = {'state': 'BUSY', 'command': 'trial_up_2mm'}
            self.worker = threading.Thread(target=self.run, args=('up',), kwargs={'trial': True}, daemon=True)
            self.worker.start()
            return True, 'Single upward 2 mm step queued; normal controls remain disabled'

    def halt(self):
        evidence = {'physical_stop_verified': False, 'errors': []}
        p = self.session.protocol
        if self.arm_pending:
            proto = p.ProtoRoboticArmMoveCtrl()
            proto._action_id, proto._action_ctrl = self.action_id, 1
            try:
                response = self.session.request(proto, p.host2byte(3,6))
                evidence['arm_cancel_accept'] = response._accept
                if response._accept not in (0,2):
                    raise RuntimeError('Arm cancellation rejected')
                if response._accept == 2:
                    self.arm_pending = False
            except Exception as error:
                evidence['errors'].append('Arm cancel: ' + str(error))
        try:
            proto = p.ProtoGripperCtrl()
            proto._control, proto._power = 0, 0
            self.session.request(proto, p.host2byte(3,6))
            evidence['gripper_pause_ack'] = True
            self.gripper_pending = False
        except Exception as error:
            evidence['errors'].append('Gripper pause: ' + str(error))
        return evidence

    def finish_stop(self):
        evidence = self.halt()
        if evidence['errors']:
            self.fault = True
        self.result = dict(state='ERROR_OR_UNCERTAIN' if self.fault else 'STOP_REQUESTED', stop=evidence,
                           previous_error=self.result.get('error'), command=self.result.get('command'))
        print('MANIPULATOR_STOP ' + str(self.result), flush=True)

    def verify_position(self, target, since, tolerance=(2,2)):
        deadline = time.monotonic()+.5
        while time.monotonic() < deadline and not self.cancelled.is_set():
            self.position_changed.clear()
            position = self.fresh_position(since)
            if position is not None and all(abs(a-b) <= limit for a,b,limit in zip(position,target,tolerance)):
                return True
            self.position_changed.wait(.05)
        return False

    def run(self, command, trial=False, open_once=False):
        try:
            if command not in COMMANDS:
                raise ValueError('Unknown manipulator command')
            if (not CONTROL_ENABLED and not trial and not (open_once and command == 'open')) or self.cancelled.is_set():
                self.result = {'state': 'DISABLED' if not CONTROL_ENABLED else 'CANCELLED'}
                return
            p = self.session.protocol
            if command in STEPS:
                before = self.fresh_position()
                if before is None:
                    raise RuntimeError('Fresh arm position required before movement')
                from robomaster.action import Action
                self.action_id = Action()._get_next_action_id()
                self.push = None
                self.completed.clear()
                proto = p.ProtoRoboticArmMoveCtrl()
                proto._action_id = self.action_id
                proto._mode, proto._mask = 0, 3
                delta = (0,2) if trial else STEPS[command]
                proto._x, proto._y = delta
                self.result.update(before_mm=list(before), delta_mm=list(delta), trial=trial)
                sent = time.monotonic()
                self.arm_pending = True  # ACK loss does not mean the controller did not start.
                response = self.session.request(proto, p.host2byte(3,6))
                self.result['start_accept'] = response._accept
                if response._accept not in (0,2):
                    raise RuntimeError('Arm action rejected')
                if response._accept == 0:
                    self.completed.wait(2)
                    if not self.cancelled.is_set() and self.push != (1,100):
                        raise RuntimeError('Arm completion push missing or failed')
                target = tuple(a+b for a,b in zip(before,delta))
                if self.cancelled.is_set():
                    self.finish_stop()
                    return
                if not self.verify_position(target,sent,tolerance=(1,.5) if trial else (2,2)):
                    raise RuntimeError('SDK position did not confirm requested arm displacement')
                self.arm_pending = False
                self.result = dict(self.result,state='SDK_POSITION_CONFIRMED',command=command,position_mm=self.fresh_position())
            else:
                self.gripper_pending = True
                proto = p.ProtoGripperCtrl()
                proto._control, proto._power = (1 if command=='open' else 2), 330
                deadline = time.monotonic() + .6
                event = self.session.begin_gripper(proto, p.host2byte(3,6))
                try:
                    self.cancelled.wait(max(0, deadline-time.monotonic()))
                finally:
                    evidence = self.halt()
                    self.result['stop'] = evidence
                    self.session.finish_gripper(event)
                if evidence['errors']:
                    self.fault = True
                self.result = dict(state='ERROR_OR_UNCERTAIN' if self.fault else 'PULSE_STOP_REQUESTED',
                                   command=command,stop=evidence)
        except Exception as error:
            self.fault = True
            evidence = self.halt() if self.arm_pending or self.gripper_pending else self.result.get('stop')
            self.result = dict(self.result,state='ERROR_OR_UNCERTAIN',command=command,error=str(error),
                               stop=evidence,last_push=self.last_push)
        finally:
            print('MANIPULATOR_RESULT '+str(self.result),flush=True)

    def close(self):
        self.closing = True
        if self.arm_pending or self.gripper_pending:
            self.stop()
        else:
            self.cancelled.set()
            self.completed.set()
        if self.worker:
            self.worker.join(7)
            if self.worker.is_alive():
                raise RuntimeError('Manipulator worker did not stop')
        if self.arm_pending or self.gripper_pending:
            raise RuntimeError('Manipulator hardware stop remains unconfirmed')
