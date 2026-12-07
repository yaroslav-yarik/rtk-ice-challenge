"""Exercise the competition desk through the loopback fleet HTTP entry point."""

import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import test_server as harness
from competition import site


class CompetitionSiteTests(unittest.TestCase):
    start_server = harness.FleetHttpTests.start_server

    def setUp(self):
        self.server = self.start_server()
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"

    def test_dedicated_port_uses_the_selected_board_and_existing_fleet(self):
        from desk_listener import start_listener
        from server import Handler
        desk = start_listener(self.server, Handler, port=0)
        self.addCleanup(desk.server_close)
        self.addCleanup(desk.shutdown)
        self.server.desk_port = desk.server_port
        fleet = self.json_get("/api/fleet")
        for index, role in enumerate(("city", "snow")):
            target = urlsplit(fleet["robots"][index]["desks"][role])
            self.assertEqual(target.port, desk.server_port)
            conn = HTTPConnection(target.hostname, target.port, timeout=3)
            self.addCleanup(conn.close)
            conn.request("GET", target.path)
            response = conn.getresponse()
            self.assertEqual(response.status, 302)
            query = parse_qs(urlsplit(response.getheader("Location")).query)
            board = self.server.by_id[fleet["robots"][index]["id"]]
            self.assertEqual(query["ds.url"], [f"ws://127.0.0.1:{board['nav_port']}"])

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to exercise the generated player")
    def test_hidden_player_unsubscribes_live_streams_and_resumes_current_topics(self):
        _, assets = site.assets()
        main_application, = (data for key, data in assets.items() if key.startswith("2132."))
        start = main_application.index(b"const rtkLiveStreams=")
        end = main_application.index(b'class Nx{id="foxglove-websocket"', start)
        harness = b"""
const assert = require("node:assert/strict");
const document = new EventTarget();
const ignored = () => {};
const timers = [];
const setTimeout = fn => timers.push(fn), clearTimeout = ignored;
const Le = {A: () => 1}, Re = {re: fn => fn}, At = {R: {}}, jn = {info: ignored};
const Vo = class {clear() {} addAlert() {}};
const Pi = () => ({datatypes: new Map()});
const Za = new TextEncoder();
const clients = [];
const Es = {MJ: class {
  constructor() { clients.push(this); this.handlers = new Map(); this.subscriptions = new Set(); }
  on(event, fn) { this.handlers.set(event, fn); }
  emit(event, data) { this.handlers.get(event)(data); }
  subscribe(channel) { this.subscriptions.add(channel); return channel; }
  unsubscribe(channel) { this.subscriptions.delete(channel); }
  close() {}
}};
const WebSocket = class {};
"""
        check = b"""
const camera = "/s1/camera/video", preview = "/s1/camera/preview";
const scan = "/navigation/scan", rawScan = "/scan", diagnostics = "/diagnostics", map = "/mapping/map";
const channels = [camera, preview, scan, rawScan, diagnostics, map].map((topic, index) => ({
  topic, id: index + 1, encoding: "json", schema: "{}", schemaName: "test",
}));
const player = new jx({url: "ws://localhost", metricsCollector: {playerConstructed() {}}});
const socket = clients[0];
const visibility = hidden => {
  document.hidden = hidden;
  document.dispatchEvent(new Event("visibilitychange"));
};
const subscriptions = (...topics) => player.setSubscriptions(topics.map(topic => ({topic})));
socket.emit("open");
socket.emit("advertise", channels);
subscriptions(camera, scan, diagnostics, map);
assert.deepEqual([...socket.subscriptions], [1, 3, 5, 6]);
visibility(true);
assert.deepEqual([...socket.subscriptions], [5, 6]);
subscriptions(preview, rawScan, diagnostics, map);
assert.deepEqual([...socket.subscriptions], [5, 6]);
visibility(false);
assert.deepEqual([...socket.subscriptions], [5, 6, 2, 4]);
player.close();
visibility(true);
assert.deepEqual([...socket.subscriptions], [5, 6, 2, 4]);

const hiddenPlayer = new jx({url: "ws://localhost", metricsCollector: {playerConstructed() {}}});
const hiddenSocket = clients[1];
hiddenPlayer.setSubscriptions([{topic: camera}, {topic: diagnostics}]);
hiddenSocket.emit("open");
hiddenSocket.emit("advertise", channels);
assert.deepEqual([...hiddenSocket.subscriptions], [5]);
visibility(false);
assert.deepEqual([...hiddenSocket.subscriptions], [5, 1]);
hiddenSocket.emit("close");
visibility(true);
timers.at(-1)();
const reconnectSocket = clients[2];
reconnectSocket.emit("open");
reconnectSocket.emit("advertise", channels);
assert.deepEqual([...reconnectSocket.subscriptions], [5]);
visibility(false);
assert.deepEqual([...reconnectSocket.subscriptions], [5, 1]);
hiddenPlayer.close();
"""
        subprocess.run(["node", "-"], input=harness + main_application[start:end] + check,
                       check=True, timeout=5)

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def json_get(self, path):
        status, _, raw = self.request("GET", path)
        self.assertEqual(status, 200)
        return json.loads(raw)

    def canonical_page(self, board, role, query=""):
        path = f"/competition/{board}/{role}/"
        expected_layout = f"{path}rtk-{role}-v1.json"
        status, headers, raw = self.request("GET", path + query)
        self.assertEqual((status, raw), (302, b""))
        location = urlsplit(headers["Location"])
        self.assertEqual((location.scheme, location.netloc, location.path),
                         ("http", f"127.0.0.1:{self.port}", path))
        self.assertEqual(parse_qs(location.query), {
            "ds": ["foxglove-websocket"],
            "ds.url": [f"ws://127.0.0.1:{self.server.by_id[board]['nav_port']}"],
            "layoutUrl": [self.origin + expected_layout],
        })
        status, headers, raw = self.request("GET", location.path + "?" + location.query)
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        return headers, raw.decode()

    def test_odometry_uses_its_board_port_and_requires_same_origin_for_marks(self):
        path = "/competition/field-2/snow/odometry/"
        with patch.dict(site.PORT_BY_BOARD, {"field-2": 18795}), patch.object(site, "upstream") as proxy:
            _, page = self.canonical_page("field-2", "snow")
            self.assertIn('data-src="odometry/?cockpit=1"', page)
            proxy.return_value = (200, b'{"status":"ready"}')
            self.assertEqual(self.json_get(path + "state?after=12"), {"status": "ready"})
            proxy.assert_called_once_with(18795, "GET", "/state?after=12", None, None, limit=900000)
            status, _, _ = self.request("POST", path + "mark", b'{"label":"one"}', {
                "Origin": "http://example.test", "Content-Type": "application/json",
            })
            self.assertEqual(status, 403)
            self.assertEqual(proxy.call_count, 1)

    def test_control_origin_keeps_the_video_data_source(self):
        self.server.by_id["field-1"]["control_port"] = 18114
        headers, page = self.canonical_page("field-1", "city")
        self.assertIn('data-control="ws://127.0.0.1:18114/"', page)
        self.assertIn('data-control-ros="lyrical"', page)
        self.assertIn("ws://127.0.0.1:18114/", headers["Content-Security-Policy"])

    def test_preview_topic_is_selected_only_for_a_configured_board(self):
        def image_topic(board, role):
            layout = self.json_get(f"/competition/{board}/{role}/rtk-{role}-v1.json")
            return layout["configById"]["Image!camera"]["imageMode"]["imageTopic"]

        self.assertEqual(image_topic("field-1", "city"), "/s1/camera/video")
        self.server.by_id["field-1"]["video_preview"] = True
        self.assertEqual(image_topic("field-1", "city"), "/s1/camera/preview")
        self.assertEqual(image_topic("hotel", "city"), "/s1/camera/video")
        self.server.by_id["field-2"]["video_preview"] = True
        self.assertEqual(image_topic("field-2", "snow"), "/s1/camera/preview")

    @patch.object(site, "upstream")
    def test_role_links_target_the_assigned_tunnel_and_work_offline(self, upstream):
        robots = {item["id"]: item for item in self.json_get("/api/fleet")["robots"]}
        for board, roles in (("field-1", ("city",)), ("field-2", ("snow",)),
                             ("hotel", ("city", "snow"))):
            self.assertEqual(robots[board]["desks"], {
                role: f"{self.origin}/competition/{board}/{role}/" for role in roles
            })
        for board, role, title in (
            ("field-1", "city", "Мегаполис"), ("field-2", "snow", "Ледяной вызов"),
            ("hotel", "city", "Мегаполис"),
        ):
            with self.subTest(board=board):
                headers, page = self.canonical_page(board, role, "?ds.url=ws://example.invalid:22")
                self.assertIn(f'<html lang="ru" data-role="{role}" data-board="{board}"', page)
                self.assertIn(f"<h1>{title}</h1>", page)
                self.assertIn("← Роботы", page)
                self.assertIn('role="status"', page)
                self.assertNotRegex(page, r"<form\b|requestPayload|CallService!")
                policy = headers["Content-Security-Policy"]
                self.assertIn(f"ws://127.0.0.1:{self.server.by_id[board]['nav_port']}", policy)
                self.assertNotIn("example.invalid", policy)
                self.assertIn("form-action 'none'", policy)
        self.assertEqual(self.json_get("/competition/hotel/city/state"),
                         {"online": False, "web": False, "navigation": False, "launcher": None, "bridge": False})
        upstream.assert_not_called()

    @patch.object(site, "upstream")
    def test_wrong_role_and_unassigned_board_are_rejected(self, upstream):
        for path in ("/competition/field-1/snow/", "/competition/field-2/city/state",
                     "/competition/spare/city/desk.css"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 409)
        self.assertEqual(self.request("GET", "/competition/field-1/unknown/")[0], 404)
        self.assertEqual(self.request("GET", "/competition/field-1/city/../snow/")[0], 404)

        state = self.json_get("/api/fleet")
        changed = {"previous": state["assignments"], "boards": ["spare", "field-1", "hotel"]}
        status, _, _ = self.request("POST", "/api/assignments", json.dumps(changed), {
            "Origin": self.origin, "Content-Type": "application/json", "X-RTK-Token": state["token"]
        })
        self.assertEqual(status, 200)
        self.assertEqual(self.request("GET", "/competition/field-1/city/state")[0], 409)
        self.assertEqual(self.request("GET", "/competition/spare/city/state")[0], 200)
        _, page = self.canonical_page("field-1", "snow")
        self.assertIn('<html lang="ru" data-role="snow" data-board="field-1"', page)
        upstream.assert_not_called()

    @patch.object(site, "upstream")
    def test_loader_assets_and_role_layout_come_from_the_same_page(self, upstream):
        base = "/competition/field-1/city/"
        _, page = self.canonical_page("field-1", "city")
        main_name = re.search(r'<script defer src="(main\.[a-f0-9]{20}\.js)"', page)[1]
        status, headers, main = self.request("GET", base + main_name)
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["Content-Type"])
        self.assertEqual(main_name, "main." + hashlib.sha256(main).hexdigest()[:20] + ".js")
        chunk_id = re.search(rb'6879:"([a-f0-9]{20})"', main)[1].decode()
        status, _, chunk = self.request("GET", base + "6879." + chunk_id + ".js")
        self.assertEqual(status, 200)
        self.assertEqual(chunk_id, hashlib.sha256(chunk).hexdigest()[:20])
        self.assertTrue(b"context.rtkSyncClock" in chunk)
        self.assertTrue(b"fetch('robot-time'" in chunk)
        self.assertTrue(b"rtkTaskStop" in chunk)
        self.assertIn(b"/navigation/lease", chunk)
        self.assertIn(b"/navigation/snow_route", chunk)
        image_id = re.search(rb'3085:"([a-f0-9]{20})"', main)[1].decode()
        status, _, image = self.request("GET", base + f"3085.{image_id}.js")
        self.assertEqual(status, 200)
        self.assertEqual(image_id, hashlib.sha256(image).hexdigest()[:20])
        self.assertIn(b"RtkCameraFreshness", image)
        self.assertEqual(image.count(b"fetch('robot-time'"), 2)
        self.assertNotIn(b"fetch('/robot-time'", image)
        for filename, marker in (("desk.css", b"#competition-header"), ("session.js", b'fetch("state"')):
            status, _, raw = self.request("GET", base + filename)
            self.assertEqual(status, 200)
            self.assertIn(marker, raw)

        city = self.json_get(base + "rtk-city-v1.json")
        snow = self.json_get("/competition/field-2/snow/rtk-snow-v1.json")
        real_panels = {"Image!camera", "3D!c1", "Teleop!chassis"}
        self.assertEqual(set(city["configById"]), real_panels | {"Teleop!sensors"})
        self.assertEqual(set(snow["configById"]), {"Teleop!field", "Image!camera", "Image!snow_vision", "Teleop!chassis", "Teleop!inspection"})
        cameras = snow["layout"]["first"]["first"]
        self.assertEqual(cameras["direction"], "column")
        self.assertEqual((cameras["first"], cameras["second"]), ("Image!snow_vision", "Image!camera"))
        vision = snow["configById"]["Image!snow_vision"]
        self.assertEqual(vision["imageMode"]["imageTopic"], "/vision/preview/compressed")
        self.assertFalse(vision["imageMode"]["synchronize"])
        self.assertEqual(city["configById"]["Teleop!sensors"]["rtkTaskRole"], "city")
        self.assertEqual(snow["configById"]["Teleop!inspection"]["rtkTaskRole"], "snow")
        self.assertNotIn("topic", snow["configById"]["Teleop!inspection"])
        self.assertEqual(set(city["configById"]["3D!c1"]["topics"]), {"/navigation/scan"})
        self.assertEqual(city["configById"]["3D!c1"]["followTf"], "nav_laser")
        lidar = json.loads(site.board_layout("city", False))["configById"]["3D!c1"]
        self.assertEqual((lidar["followTf"], list(lidar["topics"])), ("laser", ["/scan"]))
        for relay in (True, False):
            desk = json.loads(site.board_layout("snow", relay))
            self.assertEqual(desk["layout"]["first"]["second"], "Teleop!field")
            self.assertEqual(desk["configById"]["Teleop!field"]["rtkTaskRole"], "snow-field")
        for layout in (city, snow):
            self.assertNotIn("CallService!", json.dumps(layout))
        for filename in (main_name + ".map", "rtk-field-navigation-layout-v6.json",
                         "rtk-inspection-report-20261031.mcap"):
            self.assertEqual(self.request("GET", base + filename)[0], 404)
        upstream.assert_not_called()

    @patch.object(site, "upstream")
    def test_state_and_clock_report_only_the_selected_online_board(self, upstream):
        base = "/competition/field-1/city/"
        self.assertEqual(self.json_get(base + "state"),
                         {"online": True, "web": True, "navigation": True, "launcher": None, "bridge": False})
        worker = self.server.workers["field-1"]
        snapshot = worker.snapshot()
        snapshot["services"]["rtk-navigation-browser.service"] = "active"
        with patch.object(worker, "snapshot", return_value=snapshot):
            self.assertEqual(self.json_get(base + "state"),
                             {"online": True, "web": True, "navigation": True, "launcher": None, "bridge": True})

        upstream.return_value = (200, b'{"unix":1796069261.5}')
        self.assertEqual(self.json_get(base + "robot-time"), {"unix": 1796069261.5})
        upstream.assert_called_once_with(self.server.by_id["field-1"]["http_port"], "GET", "/robot-time", limit=256)
        upstream.reset_mock()
        self.assertEqual(self.request("GET", "/competition/hotel/snow/robot-time")[0], 503)
        upstream.assert_not_called()
        upstream.return_value = (200, b'{"unix":"invalid"}')
        self.assertEqual(self.request("GET", base + "robot-time")[0], 503)

    @patch.object(site, "upstream")
    def test_connect_checks_local_origin_and_targets_only_the_selected_loader(self, upstream):
        base = "/competition/field-2/snow/"
        local = {"Origin": self.origin, "Content-Type": "application/json"}
        self.assertEqual(self.request("POST", base + "connect", "{}", {**local, "Origin": "https://example.invalid"})[0],
                         403)
        self.assertEqual(self.request("POST", base + "connect", '{"anything":0}', local)[0], 403)
        self.assertEqual(self.request("POST", "/competition/hotel/city/connect", "{}", local)[0], 503)
        self.assertEqual(self.request("POST", "/competition/field-2/city/connect", "{}", local)[0], 409)
        upstream.assert_not_called()

        upstream.side_effect = [(200, b'<input type="hidden" name="token" value="stub-token">'), (200, b"")]
        self.assertEqual(self.request("POST", base + "connect", "{}", local)[0], 200)
        get_call, post_call = upstream.call_args_list
        profile = self.server.by_id["field-2"]
        port, method, route = get_call.args
        self.assertEqual((port, method), (profile["http_port"], "GET"))
        self.assertEqual(urlsplit(route).path, "/navigation.html")
        self.assertEqual(parse_qs(urlsplit(route).query)["ds.url"], [f"ws://127.0.0.1:{profile['nav_port']}"])
        self.assertEqual(post_call.args[:4], (port, "POST", route, "token=stub-token"))
        self.assertEqual(post_call.args[4], {
            "Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/x-www-form-urlencoded",
        })
        self.assertEqual(post_call.kwargs, {"limit": 1})


if __name__ == "__main__":
    unittest.main()
