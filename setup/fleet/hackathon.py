"""Start the local practice simulator on demand and expose its fixed preview endpoints."""

from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time


PORT = 17935
ORIGIN = f"http://127.0.0.1:{PORT}"
STATIC = {
    "/hackathon.css": ("hackathon.css", "text/css"),
    "/hackathon.js": ("hackathon.js", "text/javascript"),
}
GET = {
    "/api/hackathon/state": ("/api/state", "application/json", 16_384),
    "/api/hackathon/options": ("/api/options", "application/json", 8_192),
    "/api/hackathon/camera.jpg": ("/preview/camera.jpg", "image/jpeg", 512_000),
    "/api/hackathon/map.jpg": ("/preview/map.jpg", "image/jpeg", 512_000),
}
START = "/api/hackathon/start"
RESET = "/api/hackathon/reset"
APP_SCRIPT = Path("setup/hackathon_sim/app.py")
PREFERENCE = Path("tmp/fleet.hackathon-script.txt")


class RouteError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def simulator_script(repo):
    preferences = repo / PREFERENCE
    try:
        configured = preferences.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        configured = ""
    except (OSError, UnicodeError) as error:
        raise RouteError(503, f"Не удалось прочитать {PREFERENCE.as_posix()}.") from error
    if configured:
        return (repo / Path(configured).expanduser()).resolve()
    candidates = (
        repo / APP_SCRIPT,
        repo.parent / "hackathon-simulator" / APP_SCRIPT,
        repo / "tmp/hackathon-simulator" / APP_SCRIPT,
    )
    return next((path for path in candidates if path.is_file()), candidates[0])


def is_simulator(connection):
    connection.request("GET", "/health")
    response = connection.getresponse()
    if response.status != 200 or response.getheader("Content-Type", "").split(";", 1)[0] != "application/json":
        return False
    data = response.read(1025)
    if len(data) > 1024:
        return False
    try:
        identity = json.loads(data)
    except (ValueError, RecursionError):
        return False
    return (isinstance(identity, dict) and identity.get("application") == "rtk-hackathon-simulator"
            and identity.get("status") == "ready")


def identity():
    # Windows can time out connecting to an unused loopback port before reporting refusal.
    # An exclusive bind distinguishes that case from an unresponsive existing listener.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", PORT))
        except OSError:
            pass
        else:
            return "missing"
    with closing(HTTPConnection("127.0.0.1", PORT, timeout=0.5)) as connection:
        try:
            connection.connect()
        except ConnectionRefusedError:
            return "missing"
        except OSError:
            return "occupied"
        try:
            return "ready" if is_simulator(connection) else "occupied"
        except (OSError, HTTPException):
            return "occupied"


def unexpected_listener():
    return RouteError(409, f"Порт {PORT} занят другой службой.")


class Launcher:
    def __init__(self, repo):
        self.repo = repo
        self.lock = threading.Lock()
        self.process = None

    def start(self):
        with self.lock:
            current = identity()
            if current == "ready":
                return
            if current == "occupied":
                raise unexpected_listener()
            if self.process is None or self.process.poll() is not None:
                self.spawn()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                current = identity()
                if current == "ready":
                    return
                if current == "occupied":
                    raise unexpected_listener()
                if self.process.poll() is not None:
                    raise RouteError(503, "Тренажёр завершился при запуске. Проверь окружение Python рядом с app.py.")
                time.sleep(0.1)
            raise RouteError(503, "Тренажёр ещё запускается. Попробуй подключиться снова.")

    def spawn(self):
        script = simulator_script(self.repo)
        if not script.is_file():
            raise RouteError(503, f"Тренажёр не найден. Укажи путь к {APP_SCRIPT.as_posix()} в {PREFERENCE.as_posix()}.")
        windows = os.name == "nt"
        python = script.parent / (".venv/Scripts/python.exe" if windows else ".venv/bin/python")
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                 | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if windows else 0
        try:
            self.process = subprocess.Popen(
                [str(python) if python.is_file() else sys.executable, "-B", "-u", str(script), "--port", str(PORT)],
                cwd=script.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags, start_new_session=not windows,
            )
        except OSError as error:
            raise RouteError(503, "Не удалось запустить Python тренажёра.") from error


def relay(method, target, mime, limit, payload=None):
    with closing(HTTPConnection("127.0.0.1", PORT, timeout=1.5)) as connection:
        try:
            if not is_simulator(connection):
                raise unexpected_listener()
            headers = {"Content-Type": "application/json"} if payload is not None else {}
            connection.request(method, target, body=payload, headers=headers)
            response = connection.getresponse()
            if response.status == 400 and method == "POST":
                message = response.read(384).decode("utf-8", errors="replace")
                raise RouteError(400, message or "Тренажёр отклонил параметры поля.")
            if response.status != 200 or response.getheader("Content-Type", "").split(";", 1)[0] != mime:
                raise RouteError(502, "Тренажёр не смог выполнить запрос.")
            data = response.read(limit + 1)
            if not 0 < len(data) <= limit:
                raise RouteError(502, "Тренажёр вернул некорректный ответ.")
            return data
        except ConnectionRefusedError as error:
            raise RouteError(503, "Тренажёр выключен. Запусти его из пульта.") from error
        except (OSError, HTTPException) as error:
            raise RouteError(502, "Связь с тренажёром потеряна.") from error


def serve_get(handler, path):
    try:
        target, mime, limit = GET[path]
        data = relay("GET", target, mime, limit)
    except RouteError as error:
        return handler.error(error.status, str(error))
    return handler.send_body(200, data, mime)


def serve_post(handler, path, body):
    try:
        if path == START:
            if body:
                raise RouteError(400, "Некорректная команда запуска.")
            handler.server.hackathon.start()
            return handler.json(200, {"ok": True})
        if (set(body) != {"mode", "mirrored", "start_index"} or body["mode"] not in ("city", "snow")
                or type(body["mirrored"]) is not bool or type(body["start_index"]) is not int
                or not 0 <= body["start_index"] < 16):
            raise RouteError(400, "Проверь поле, сторону и стартовую позицию.")
        data = relay("POST", "/api/reset", "application/json", 16_384, json.dumps(body).encode())
    except RouteError as error:
        return handler.error(error.status, str(error))
    return handler.send_body(200, data, "application/json")
