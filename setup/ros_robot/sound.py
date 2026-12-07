"""One recognized beep per driver process, via its existing SDK connection."""
import json
import threading

SOUND_ID = 0x104


class RecognizedSound:
    def __init__(self, session, action_id):
        if not 1 <= action_id <= 255:
            raise ValueError('SDK action ID required')
        self.session, self.action_id = session, action_id
        self.used, self.worker = False, None
        self.done = threading.Event()
        self.result = {'sound_id': SOUND_ID, 'action_id': action_id, 'push_completed': False}
        # Register before Client.start: its dispatcher iterates the handler dictionary.
        session.control.add_handler(self, 'rtk_recognized_sound', RecognizedSound.receive)

    def start(self):
        if self.used:
            return False
        self.used = True
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()
        return True

    def receive(self, message):
        proto = message.get_proto()
        protocol = self.session.protocol
        if not isinstance(proto, protocol.ProtoSoundPush) or proto._action_id != self.action_id:
            return
        sound = proto._sound_id
        if isinstance(sound, tuple) and len(sound) == 1:
            sound = sound[0]  # Pinned SDK unpack_req leaves struct.unpack_from's tuple.
        if sound != SOUND_ID or message._sender != protocol.host2byte(9, 0):
            return
        self.result.update(push_state=proto._action_state, percent=proto._percent,
                           error_reason=proto._error_reason)
        if proto._action_state in (1, 2):
            self.result['push_completed'] = (proto._action_state == 1 and proto._percent == 100
                                             and proto._error_reason == 0)
            self.done.set()

    def run(self):
        try:
            protocol = self.session.protocol
            proto = protocol.ProtoPlaySound()
            proto._action_id, proto._sound_id, proto._play_times = self.action_id, SOUND_ID, 1
            response = self.session.request(proto, protocol.host2byte(9, 0))
            self.result.update(retcode=response._retcode, accept=response._accept)
            if response._accept not in (0, 2):
                raise RuntimeError('Sound rejected by SDK')
            self.done.wait(3)
            if self.result['push_completed']:
                state = 'SDK_COMPLETED'
            elif self.result.get('push_state') == 2 or self.result.get('error_reason', 0):
                state = 'SDK_FAILED'
            else:
                state = 'SDK_REPORTED_SUCCESS' if response._accept == 2 else 'SDK_ACCEPTED_NO_COMPLETION'
            self.result['state'] = state
        except Exception as error:
            self.result.update(state='ERROR_OR_UNCERTAIN', error=str(error))
        finally:
            print('SOUND_RESULT '+json.dumps(self.result), flush=True)

    def close(self):
        self.done.set()
        if self.worker:
            self.worker.join(2.5)
