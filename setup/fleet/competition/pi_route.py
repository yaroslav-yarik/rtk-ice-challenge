"""Same-origin access to the snow route service through its dedicated SSH forward."""
from http.client import HTTPException
import json
import math


PI_ROUTE_PORT = 18797
MAX_REQUEST_BYTES = 4096
MAX_REPLY_BYTES = 8192
METHODS = {"status": "GET", "start": "POST", "stop": "POST"}
APPROACH_CELLS = {"А2", "А4", "Г2", "Г4"}


def serve_pi_route(handler, name, post, upstream, origin, *, port=PI_ROUTE_PORT):
    def fail(status, message):
        return handler.json(status, {"state": "unavailable", "message": message})

    action = name.removeprefix("pi-route/")
    method = "POST" if post else "GET"
    if METHODS.get(action) != method:
        return fail(405, "Неверный метод запроса маршрута.")

    body = headers = None
    upstream_action = action
    if post:
        if handler.headers.get("Origin") != origin:
            return fail(403, "Открой управление маршрутом из снежного пульта.")
        content_lengths = handler.headers.get_all("Content-Length", [])
        try:
            size = int(content_lengths[0]) if len(content_lengths) == 1 else 0
            if (not 0 < size <= MAX_REQUEST_BYTES
                    or handler.headers.get("Transfer-Encoding") is not None
                    or handler.headers.get_content_type() != "application/json"):
                raise ValueError
            raw = handler.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            data = json.loads(raw)
            if action == "start":
                if (not isinstance(data, dict) or type(data.get("speed")) not in (int, float)
                        or not math.isfinite(data["speed"])):
                    raise ValueError
                route_keys = set(data) - {"speed", "straight", "approaches", "turning", "speech"}
                if (route_keys not in (set(), {"commands"}, {"preset"})
                        or ("straight" in data and (
                            not route_keys or data["straight"] not in ("encoders", "gyro")))
                        or ("turning" in data and (not route_keys or data["turning"] not in ("relative", "field")))
                        or ("speech" in data and (not route_keys or type(data["speech"]) is not bool))
                        or ("commands" in data and not isinstance(data["commands"], list))
                        or ("preset" in data and data["preset"] not in ("route1", "route2", "route3", "route4", "route5"))):
                    raise ValueError
                if "approaches" in data:
                    approaches = data["approaches"]
                    if (data.get("preset") not in ("route3", "route5")
                            or not isinstance(approaches, dict) or set(approaches) != APPROACH_CELLS
                            or any(type(depth) is not int or not 0 <= depth <= 40 for depth in approaches.values())):
                        raise ValueError
                if route_keys:
                    upstream_action = "start-commands"
            elif data != {}:
                raise ValueError
            body = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
            if len(body) > MAX_REQUEST_BYTES:
                raise ValueError
        except (ValueError, OverflowError, RecursionError):
            return fail(400, "Некорректные данные маршрута.")
        headers = {"Content-Type": "application/json"}

    try:
        status, reply = upstream(port, method, "/" + upstream_action, body, headers,
                                 limit=MAX_REPLY_BYTES + 1, timeout=6 if action == "status" else 3)
    except ConnectionRefusedError:
        if action == "start":
            return handler.json(503, {"state": "unavailable", "delivered": False,
                                      "message": "Маршрут не отправлен: нет туннеля к Pi."})
        return fail(503, "Сервис маршрута на Pi недоступен.")
    except (OSError, HTTPException):
        message = ("Сервис маршрута на Pi не отвечает. Проверь текущее состояние."
                   if post else "Сервис маршрута на Pi недоступен.")
        return fail(503, message)
    try:
        if len(reply) > MAX_REPLY_BYTES:
            raise ValueError
        result = json.loads(reply)
        if (not 200 <= status <= 599 or not isinstance(result, dict)
                or not isinstance(result.get("state"), str)
                or not isinstance(result.get("message"), str)):
            raise ValueError
        if upstream_action == "start-commands" and (
                status == 404 or result["message"] == "Pi не распознала действие маршрута"):
            return fail(503, "Обнови сервис маршрута на Pi для выбора маршрута и прямого хода.")
        response = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, UnicodeError):
        return fail(502, "Не удалось прочитать подтверждение сервиса маршрута.")
    return handler.send_body(status, response, "application/json")
