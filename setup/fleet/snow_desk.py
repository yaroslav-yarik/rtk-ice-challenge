"""Run Robot 2's snow desk and a single pinned SSH worker for its Raspberry Pi."""
import argparse
import json
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

from competition import site
from server import FleetServer, Handler
from transport import Worker


BOARD = "pi-1"
PREFIX = "/competition/pi-1/snow/"
LOCAL_PORTS = {
    "http_port": 18261,
    "nav_port": 18262,
    "control_port": 18263,
    "odometry_port": 18265,
    "media_port": 18266,
    "route_port": 18267,
}


class SnowDesk(Handler):
    def do_GET(self):
        if not self.local_request():
            return self.error(403, "Открой пульт через localhost.")
        if self.path == "/":
            self.send_response(302)
            self.send_header("Location", PREFIX)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if urlsplit(self.path).path.startswith(PREFIX):
            return site.serve(self)
        return self.error(404, "Пульт Робота 2.")

    def do_POST(self):
        if not self.local_request():
            return self.error(403, "Открой пульт через localhost.")
        if urlsplit(self.path).path.startswith(PREFIX):
            return site.serve(self, post=True)
        return self.error(404, "Пульт Робота 2.")


def create_snow_desk(profile, port=18091, worker_factory=Worker):
    if profile.get("id") != BOARD or not profile.get("hostname") or not profile.get("user"):
        raise ValueError("Укажи профиль pi-1, hostname и пользователя Raspberry Pi.")
    profile = {**profile, **LOCAL_PORTS, "video_preview": True}
    profile.pop("manual_port", None)
    worker = worker_factory(profile)
    server = FleetServer(("127.0.0.1", port), SnowDesk)
    server.assignment_lock = Lock()
    server.assignments = (None, BOARD)
    server.slots = (None, {"label": "Робот 2"})
    server.by_id = {BOARD: profile}
    server.workers = {BOARD: worker}
    worker.start()
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True, help="Local JSON profile of pi-1")
    args = parser.parse_args()
    profile = json.loads(args.profile.read_text(encoding="utf-8-sig"))
    known_hosts = Path(profile["known_hosts"]).expanduser()
    if not known_hosts.is_absolute():
        known_hosts = args.profile.parent / known_hosts
    profile["known_hosts"] = str(known_hosts.resolve(strict=True))
    site.assets()
    with create_snow_desk(profile) as server:
        print(f"http://127.0.0.1:{server.server_port}{PREFIX}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
