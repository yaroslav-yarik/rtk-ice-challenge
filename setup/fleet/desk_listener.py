"""Serve competition views on their own origin using the fleet's existing connections."""
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit


DESK_PORT = 18083


def start_listener(fleet, handler_class, port=DESK_PORT):
    class Desk(handler_class):
        def do_GET(self):
            if not self.local_request():
                return self.error(403, "Открой пульт через localhost.")
            if self.path == "/":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{fleet.server_port}/")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            if urlsplit(self.path).path.startswith("/competition/"):
                return super().do_GET()
            return self.error(404, "Пульт не найден.")

        def do_POST(self):
            if urlsplit(self.path).path.startswith("/competition/"):
                return super().do_POST()
            return self.error(404, "Пульт не найден.")

    desk = ThreadingHTTPServer(("127.0.0.1", port), Desk)
    desk.fleet = fleet
    Thread(target=desk.serve_forever, daemon=True).start()
    return desk
