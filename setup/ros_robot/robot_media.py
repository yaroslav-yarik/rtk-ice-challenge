"""Loopback LED and speaker endpoint using the driver's existing DJI SDK session."""
from contextlib import contextmanager
from ftplib import FTP
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
import re
import threading
import wave

MAX_AUDIO = 1_500_000
AUDIO_SECONDS = 15
DJI_ADDRESS = "192.168.42.2"


def validate_audio(data):
    with wave.open(BytesIO(data), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 48000):
            raise ValueError("Нужен WAV с одним каналом, 16 бит, 48 кГц.")
        frames = wav.getnframes()
        if not 0 < frames <= 48000 * AUDIO_SECONDS or len(wav.readframes(frames)) != 2 * frames:
            raise ValueError("Нужна полная запись до 15 секунд.")


class RobotMedia:
    def __init__(self, session):
        self.session = session
        self.slot = 0

    def request(self, proto):
        session = self.session
        if session.tripped.value or not session.healthy():
            raise RuntimeError("DJI сейчас недоступен.")
        return session.request(proto, session.protocol.host2byte(9, 0))

    def led(self, rgb):
        if not re.fullmatch(r"[0-9a-fA-F]{6}", rgb):
            raise ValueError("Некорректный цвет.")
        proto = self.session.protocol.ProtoSetSystemLed()
        proto._ctrl_mode, proto._comp_mask = 7, 0x3f
        proto._r, proto._g, proto._b = (int(rgb[i:i+2],16) for i in (0,2,4))
        proto._effect_mode = int(rgb != "000000")
        self.request(proto)

    def play(self, data):
        validate_audio(data)
        self.slot = (self.slot + 1) % 10
        with FTP(DJI_ADDRESS, timeout=4) as ftp:
            ftp.storbinary(f"STOR /python/sdk_audio_{self.slot}.wav", BytesIO(data))
        from robomaster.action import Action
        proto = self.session.protocol.ProtoPlaySound()
        proto._action_id = Action()._get_next_action_id()
        proto._sound_id, proto._play_times = 0xe0 + self.slot, 1
        response = self.request(proto)
        if response._accept not in (0, 2):
            raise RuntimeError("DJI не принял воспроизведение.")


@contextmanager
def serve_robot_media(session, port):
    if not port:
        yield
        return
    media = RobotMedia(session)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(4)
            super().setup()

        def log_message(self, format, *args):
            pass

        def reply(self, status, message):
            body = json.dumps({"message":message}, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/status":
                return self.reply(404,"Нет такого запроса.")
            if session.tripped.value or not session.healthy():
                return self.reply(503,"DJI сейчас недоступен.")
            return self.reply(200,"DJI на связи.")

        def do_POST(self):
            entries = {"/led":("text/plain",6), "/play":("audio/wav",MAX_AUDIO)}
            if self.path not in entries:
                return self.reply(404,"Нет такого запроса.")
            content_type, limit = entries[self.path]
            try:
                size = int(self.headers.get("Content-Length","0"))
                if not 0 < size <= limit or self.headers.get("Content-Type") != content_type:
                    raise ValueError("Некорректный размер или формат.")
                payload = self.rfile.read(size)
                if len(payload) != size:
                    raise ValueError("Данные переданы не полностью.")
                if self.path == "/led":
                    media.led(payload.decode("ascii"))
                    message = "DJI подтвердил цвет."
                else:
                    media.play(payload)
                    message = "DJI принял команду воспроизведения."
            except (ValueError, wave.Error, EOFError) as error:
                return self.reply(400,str(error))
            except Exception as error:
                return self.reply(502,str(error))
            return self.reply(200,message)

    server = HTTPServer(("127.0.0.1",int(port)), Handler)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval":.2}, daemon=True)
    worker.start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
