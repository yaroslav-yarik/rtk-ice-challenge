"""Passive odometry pane for the competition desk on the fleet's existing origin."""

from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit


PORT_BY_BOARD = {"rdk-x5": 18794, "pi-1": 18795}
ROUTES = {"odometry/": "/", "odometry/state": "/state",
          "odometry/mark": "/mark", "odometry/reset": "/reset"}
STYLE = b"""<style>
  main {width:calc(100% - 16px); margin:10px auto}
  header {gap:5px; margin-bottom:8px} h1 {font-size:1.04rem}
  .layout {grid-template-columns:1fr; gap:7px}
  .bar, .side {padding:.52rem .6rem} .bar h2 {display:none}
  .side {gap:.4rem} .side > h2, .side > .readout:last-child, .controls {display:none}
  .readout {padding-top:.28rem}
  canvas {height:clamp(150px, 51vh, 550px)}
</style>"""


def add_odometry(page):
    fragment = Path(__file__).with_name("desk_embed.html").read_bytes()
    return page.replace(b"</body>", fragment + b"</body>", 1)


def serve_odometry(handler, name, post, upstream, port):
    if name not in ROUTES:
        return handler.error(404, "Страница одометрии не найдена.")
    if post != (name in ("odometry/mark", "odometry/reset")):
        return handler.error(405, "Метод не поддерживается.")
    path = ROUTES[name]
    query = urlsplit(handler.path).query
    if query and path == "/state":
        path += "?" + query
    body = None
    headers = None
    if post:
        if (handler.headers.get("Origin") != "http://" + handler.headers["Host"]
                or handler.headers.get("Content-Type") != "application/json"):
            return handler.error(403, "Открой одометрию из пульта робота.")
        try:
            size = int(handler.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if not 0 < size <= 1024:
            return handler.error(400, "Некорректная метка.")
        body = handler.rfile.read(size)
        headers = {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"}
    try:
        status, content = upstream(port, "POST" if post else "GET", path, body, headers, limit=900000)
    except (OSError, HTTPException):
        return handler.error(503, "Нет связи с одометрией.")
    if path == "/" and status == 200:
        return handler.send_body(200, content.replace(b"</head>", STYLE + b"</head>", 1), "text/html",
                                 policy="default-src 'self'; style-src 'unsafe-inline'; "
                                        "script-src 'unsafe-inline'; frame-ancestors 'self'; form-action 'none'")
    return handler.send_body(status, content, "application/json")
