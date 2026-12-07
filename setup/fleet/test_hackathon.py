import json
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import os
import socket
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch

import hackathon
from server import create_server
from test_server import FakeWorker, profile_rows


class LauncherTests(unittest.TestCase):
    def test_free_loopback_port_needs_no_tcp_timeout_before_start(self):
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        with patch("hackathon.PORT", port), patch("hackathon.HTTPConnection") as connect:
            self.assertEqual(hackathon.identity(), "missing")
        connect.assert_not_called()

    def test_unresponsive_listener_cannot_be_started_over(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            with patch("hackathon.PORT", listener.getsockname()[1]):
                self.assertEqual(hackathon.identity(), "occupied")

    def test_explicit_and_sibling_paths(self):
        with tempfile.TemporaryDirectory() as root:
            parent = Path(root)
            repo = parent / "fleet"
            preferences = repo / hackathon.PREFERENCE
            preferences.parent.mkdir(parents=True)
            sibling = parent / "hackathon-simulator" / hackathon.APP_SCRIPT
            sibling.parent.mkdir(parents=True)
            sibling.touch()
            self.assertEqual(hackathon.simulator_script(repo), sibling)
            preferences.write_text("../hackathon-simulator/setup/hackathon_sim/app.py\n", encoding="utf-8-sig")
            self.assertEqual(hackathon.simulator_script(repo), sibling)

    def test_start_reuses_ready_process_and_rejects_another_listener(self):
        launcher = hackathon.Launcher(Path.cwd())
        with patch("hackathon.identity", side_effect=["ready", "occupied"]), patch("hackathon.subprocess.Popen") as spawn:
            launcher.start()
            with self.assertRaises(hackathon.RouteError) as error:
                launcher.start()
            self.assertEqual(error.exception.status, 409)
        spawn.assert_not_called()

    def test_launcher_prefers_the_simulator_virtual_environment(self):
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root)
            script = repo / hackathon.APP_SCRIPT
            python = script.parent / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
            python.parent.mkdir(parents=True)
            python.touch()
            script.touch()
            process = Mock()
            process.poll.return_value = None
            launcher = hackathon.Launcher(repo)
            with patch("hackathon.identity", side_effect=["missing", "ready", "ready"]), \
                    patch("hackathon.subprocess.Popen", return_value=process) as spawn:
                launcher.start()
                launcher.start()
            spawn.assert_called_once()
            args = spawn.call_args.args[0]
            self.assertEqual(args, [str(python), "-B", "-u", str(script), "--port", str(hackathon.PORT)])
            self.assertEqual(spawn.call_args.kwargs["cwd"], script.parent)


class FakeSim(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def respond(self, mime, body):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.calls.append(("GET", self.path, None))
        if self.path == "/health":
            self.respond("application/json", b'{"application":"rtk-hackathon-simulator","status":"ready"}')
        elif self.path == "/api/options":
            self.respond("application/json", b'{"city":[["A"],["B"]],"snow":[["C"],["D"]]}')
        elif self.path == "/api/state":
            self.respond("application/json", b'{"mode":"city","progress":"test"}')
        elif self.path in ("/preview/camera.jpg", "/preview/map.jpg"):
            self.respond("image/jpeg", b"\xff\xd8fake\xff\xd9")
        else:
            self.send_error(404)

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(("POST", self.path, data))
        if self.path == "/api/reset":
            self.respond("application/json", json.dumps(data).encode())
        else:
            self.send_error(404)


class FleetPracticeRoutes(unittest.TestCase):
    def setUp(self):
        self.sim = ThreadingHTTPServer(("127.0.0.1", 0), FakeSim)
        self.sim.calls = []
        self.addCleanup(self.sim.server_close)
        self.addCleanup(self.sim.shutdown)
        Thread(target=self.sim.serve_forever, daemon=True).start()
        self.fleet = create_server(profile_rows(), worker_factory=FakeWorker, port=0)
        self.addCleanup(self.fleet.server_close)
        self.addCleanup(self.fleet.shutdown)
        Thread(target=self.fleet.serve_forever, daemon=True).start()
        port = patch("hackathon.PORT", self.sim.server_port)
        port.start()
        self.addCleanup(port.stop)
        self.origin = f"http://127.0.0.1:{self.fleet.server_port}"

    def request(self, method, path, body=None, origin=None):
        with closing(HTTPConnection("127.0.0.1", self.fleet.server_port, timeout=3)) as connection:
            headers = {} if body is None else {"Content-Type": "application/json", "Origin": origin or self.origin}
            connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()

    def test_home_and_assets_do_not_start_or_poll_the_simulator(self):
        status, headers, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'id="hackathon"', page)
        self.assertIn("frame-src http://127.0.0.1:17935", headers["Content-Security-Policy"])
        self.assertEqual(self.request("GET", "/hackathon.js")[0], 200)
        self.assertEqual(self.request("GET", hackathon.START)[0], 404)
        self.assertEqual(self.sim.calls, [])

    def test_reuses_simulator_and_proxies_exact_views_state_and_reset(self):
        with patch("hackathon.subprocess.Popen") as spawn:
            self.assertEqual(self.request("POST", hackathon.START, {})[0], 200)
        spawn.assert_not_called()
        for route in ("state", "options", "camera.jpg?v=13", "map.jpg?v=14"):
            status, headers, _ = self.request("GET", f"/api/hackathon/{route}")
            self.assertEqual(status, 200)
            if ".jpg" in route:
                self.assertEqual(headers["Content-Type"], "image/jpeg")
        payload = {"mode": "snow", "mirrored": True, "start_index": 0}
        status, _, data = self.request("POST", hackathon.RESET, payload)
        self.assertEqual((status, json.loads(data)), (200, payload))
        targets = [(method, path) for method, path, _ in self.sim.calls if path != "/health"]
        self.assertEqual(targets, [("GET", "/api/state"), ("GET", "/api/options"),
                                   ("GET", "/preview/camera.jpg"), ("GET", "/preview/map.jpg"),
                                   ("POST", "/api/reset")])

    def test_forbids_cross_origin_and_invalid_requests_before_upstream(self):
        self.assertEqual(self.request("POST", hackathon.START, {}, "https://example.org")[0], 403)
        self.assertEqual(self.request("POST", hackathon.START, {"port": 8080})[0], 400)
        self.assertEqual(self.request("POST", hackathon.RESET, {"mode": "snow", "mirrored": True, "start_index": True})[0], 400)
        self.assertEqual(self.request("GET", "/api/hackathon/http://elsewhere.test")[0], 404)
        self.assertEqual(self.sim.calls, [])


if __name__ == "__main__":
    unittest.main()
