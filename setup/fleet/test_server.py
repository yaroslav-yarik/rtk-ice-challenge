"""Exercise the loopback fleet API without SSH, systemd or robot hardware."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from server import create_server, validate_profiles


UNIT = "rtk-s1-video.service"
DEFAULT_ASSIGNMENTS = ["field-1", "field-2", "hotel"]
REPLACEMENT_ASSIGNMENTS = ["spare", "field-1", "hotel"]


def profile_rows(include_spare=True):
    boards = [
        ("field-1", "Плата 1", "Площадка"),
        ("field-2", "Плата 2", "Площадка"),
        ("hotel", "Плата 3", "Гостиница"),
    ]
    if include_spare:
        boards.append(("spare", "Запасная плата", "Резерв"))
    return [
        {
            "id": robot_id,
            "label": label,
            "location": location,
            "hosts": [f"192.0.2.{index}"] if robot_id != "hotel" else [],
            "user": "rtk",
            "hostname": f"rtk-{robot_id}",
            "host_key_alias": f"rtk-{robot_id}",
            "known_hosts": "fleet-known-hosts",
            "http_port": 18180 + index,
            "nav_port": 18190 + index,
        }
        for index, (robot_id, label, location) in enumerate(
            boards,
            1,
        )
    ]


class FakeWorker:
    def __init__(self, profile):
        self.profile = profile
        self.online = bool(profile["hosts"])
        self.service_state = "active"
        self.extra_services = {}
        self.result = (True, "Restarted")
        self.requests = []
        self.poweroff_calls = 0
        self.restart_entered = threading.Event()
        self.restart_release = threading.Event()
        self.restart_release.set()

    def start(self):
        pass

    def close(self):
        pass

    def snapshot(self):
        return {
            "online": self.online,
            "web": self.online,
            "navigation": self.online,
            "manual": self.online,
            "services": {UNIT: self.service_state, **self.extra_services} if self.online else {},
            "detail": "Connected" if self.online else "Offline",
            "endpoint": self.profile["hosts"][0] if self.online else None,
        }

    def update_connection(self, settings, save):
        if self.online and any(settings[key] != self.profile[key] for key in ("hostname", "user")):
            return False
        save()
        self.profile = {**self.profile, **settings}
        return True

    def restart(self, unit):
        self.requests.append(unit)
        self.restart_entered.set()
        if not self.restart_release.wait(3):
            return False, "Test did not release restart"
        return self.result

    def restart_group(self, group, expected_units=None):
        from transport import restart_groups

        units = restart_groups(self.snapshot())[group]["units"]
        if not units or (expected_units is not None and expected_units != units):
            return False, "Group changed"
        return self.restart(group)

    def poweroff(self):
        self.poweroff_calls += 1
        return True, "Poweroff scheduled"


class FleetConfigTests(unittest.TestCase):
    def test_accepts_three_or_four_boards_with_one_unconfigured(self):
        for include_spare in (False, True):
            with self.subTest(include_spare=include_spare):
                profiles = validate_profiles(profile_rows(include_spare=include_spare))
                expected = DEFAULT_ASSIGNMENTS + (["spare"] if include_spare else [])
                self.assertEqual([profile["id"] for profile in profiles], expected)
                self.assertEqual(profiles[2]["hosts"], [])

    def test_rejects_shared_robot_identity_and_forwarding_ports(self):
        for field in ("id", "hostname", "host_key_alias", "http_port", "nav_port"):
            with self.subTest(field=field):
                rows = profile_rows()
                rows[1][field] = rows[0][field]
                with self.assertRaises(ValueError):
                    validate_profiles(rows)

        rows = profile_rows()
        rows[1]["http_port"] = rows[0]["nav_port"]
        with self.assertRaises(ValueError):
            validate_profiles(rows)
        rows = profile_rows()
        rows[1]["control_port"] = rows[0]["nav_port"]
        with self.assertRaises(ValueError):
            validate_profiles(rows)


class FleetHttpTests(unittest.TestCase):
    def setUp(self):
        self.server = self.start_server()
        self.port = self.server.server_address[1]
        fleet = self.get_fleet()
        self.token = fleet["token"]
        self.assertTrue(self.token)
        self.assertIn(UNIT, fleet["components"])

    def start_server(self, assignments_path=None, connections_path=None):
        server = create_server(profile_rows(), worker_factory=FakeWorker, port=0,
                               assignments_path=assignments_path, connections_path=connections_path)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        return server

    def request(self, method, path, body=None, headers=None, server=None):
        port = (server or self.server).server_address[1]
        connection = HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            raw = response.read()
            content_type = response.getheader("Content-Type", "")
            if raw and content_type.startswith("application/json"):
                return response.status, json.loads(raw)
            return response.status, raw
        finally:
            connection.close()

    def post(self, path, payload, server=None, token=None, **headers):
        port = (server or self.server).server_address[1]
        request_headers = {
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
            "X-RTK-Token": token if token is not None else self.token,
        }
        for name, value in headers.items():
            if value is None:
                del request_headers[name]
            else:
                request_headers[name] = value
        return self.request("POST", path, json.dumps(payload), request_headers, server=server)

    def restart(self, robot_id, unit=UNIT, **headers):
        return self.post(f"/api/robots/{robot_id}/restart", {"unit": unit}, **headers)[0]

    def assign(self, boards, previous=DEFAULT_ASSIGNMENTS, **kwargs):
        return self.post("/api/assignments", {"boards": boards, "previous": previous}, **kwargs)

    def get_fleet(self, server=None):
        status, fleet = self.request("GET", "/api/fleet", server=server)
        self.assertEqual(status, 200)
        return fleet

    def get_board(self, board_id, server=None):
        return next(board for board in self.get_fleet(server=server)["boards"] if board["id"] == board_id)

    def connect_board(self, board_id, previous, **changes):
        prior = {key: previous[key] for key in ("hostname", "user", "hosts")}
        payload = {**prior, **changes, "previous": prior}
        return self.post(f"/api/boards/{board_id}/connection", payload)

    def get_robots(self):
        return {robot["id"]: robot for robot in self.get_fleet()["robots"]}

    def assert_restart_requests(self, **expected):
        for robot_id, worker in self.server.workers.items():
            self.assertEqual(worker.requests, expected.get(robot_id, []), robot_id)

    def test_read_only_polling_and_reconnect_preserve_robot_identity(self):
        rows = profile_rows()
        robots = self.get_robots()
        self.assertEqual(set(robots), {"field-1", "field-2", "hotel"})
        for profile in rows[:2]:
            robot = robots[profile["id"]]
            self.assertTrue(robot["online"])
            self.assertEqual(robot["endpoint"], profile["hosts"][0])
            self.assertEqual(robot["services"][UNIT], "active")
            self.assertIn(f":{profile['http_port']}", robot["operator_url"])
            self.assertIn(f":{profile['nav_port']}", robot["operator_url"])
            self.assertIn(f":{profile['http_port']}", robot["manual_url"])

        self.assertFalse(robots["hotel"]["online"])
        self.assertIsNone(robots["hotel"]["operator_url"])
        self.assertIsNone(robots["hotel"]["manual_url"])

        self.server.workers["field-1"].online = False
        offline = self.get_robots()
        self.assertFalse(offline["field-1"]["online"])
        self.assertIsNone(offline["field-1"]["operator_url"])
        self.assertEqual(offline["field-2"]["operator_url"], robots["field-2"]["operator_url"])

        self.server.workers["field-1"].online = True
        self.assertEqual(self.get_robots()["field-1"]["operator_url"], robots["field-1"]["operator_url"])
        self.assert_restart_requests()

    def test_poweroff_targets_only_the_selected_assigned_board(self):
        path = "/api/robots/field-2/poweroff"
        self.assertEqual(self.post(path, {"unit": UNIT})[0], 400)
        self.assertEqual(self.post(path, {}, token="stale")[0], 403)
        self.assertEqual(self.post("/api/robots/spare/poweroff", {})[0], 404)
        self.assertEqual(self.post(path, {})[0], 200)
        self.assertEqual([worker.poweroff_calls for worker in self.server.workers.values()], [0, 1, 0, 0])
        self.assert_restart_requests()


    def test_inventory_has_four_boards_and_three_operator_slots(self):
        fleet = self.get_fleet()
        self.assertEqual(fleet["assignments"], DEFAULT_ASSIGNMENTS)
        self.assertEqual([robot["id"] for robot in fleet["robots"]], DEFAULT_ASSIGNMENTS)
        self.assertEqual(len(fleet["slots"]), 3)
        self.assertTrue(all(slot["label"] and slot["location"] for slot in fleet["slots"]))
        inventory = {board["id"]: board for board in fleet["boards"]}
        self.assertEqual(set(inventory), set(DEFAULT_ASSIGNMENTS) | {"spare"})
        self.assertTrue(inventory["spare"]["label"])
        self.assertTrue(inventory["spare"]["configured"])
        self.assertFalse(inventory["hotel"]["configured"])

    def test_reassignment_keeps_board_identity_and_invalidates_old_commands(self):
        before = self.get_fleet()
        self.assertIn(self.restart("spare"), range(400, 500))
        status, result = self.assign(REPLACEMENT_ASSIGNMENTS)
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        after = self.get_fleet()
        self.assertEqual(after["assignments"], REPLACEMENT_ASSIGNMENTS)
        self.assertEqual(after["slots"], before["slots"])
        self.assertEqual([robot["id"] for robot in after["robots"]], REPLACEMENT_ASSIGNMENTS)
        self.assertNotEqual(after["token"], before["token"])
        self.assertEqual(after["robots"][1]["operator_url"], before["robots"][0]["operator_url"])
        spare = profile_rows()[3]
        self.assertIn(f":{spare['http_port']}", after["robots"][0]["operator_url"])
        self.assertIn(f":{spare['nav_port']}", after["robots"][0]["operator_url"])
        self.assertIn(self.restart("field-1", token=before["token"]), range(400, 500))
        self.assertIn(self.restart("field-2", token=after["token"]), range(400, 500))
        self.assertEqual(self.restart("spare", token=after["token"]), 200)
        self.assert_restart_requests(spare=[UNIT])

    def test_saving_current_assignment_preserves_token(self):
        status, result = self.assign(DEFAULT_ASSIGNMENTS)
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(self.get_fleet()["token"], self.token)
        self.assert_restart_requests()

    def test_rejects_invalid_or_stale_assignment_changes(self):
        for boards, headers in (
            (["spare", "spare", "hotel"], {}),
            (["spare", "missing", "hotel"], {}),
            (["spare", "hotel"], {}),
            (REPLACEMENT_ASSIGNMENTS, {"Origin": "http://example.invalid"}),
            (REPLACEMENT_ASSIGNMENTS, {"X-RTK-Token": None}),
        ):
            with self.subTest(boards=boards, headers=headers):
                status, _ = self.assign(boards, **headers)
                self.assertIn(status, range(400, 500))

        unchanged = self.get_fleet()
        self.assertEqual(unchanged["assignments"], DEFAULT_ASSIGNMENTS)
        self.assertEqual(unchanged["token"], self.token)
        self.assertEqual(self.assign(REPLACEMENT_ASSIGNMENTS)[0], 200)
        fresh = self.get_fleet()
        status, _ = self.assign(DEFAULT_ASSIGNMENTS, token=fresh["token"], previous=DEFAULT_ASSIGNMENTS)
        self.assertIn(status, range(400, 500))
        self.assertEqual(self.get_fleet()["assignments"], REPLACEMENT_ASSIGNMENTS)
        self.assert_restart_requests()

    def test_assignment_is_rejected_while_current_board_is_restarting(self):
        worker = self.server.workers["field-2"]
        worker.restart_release.clear()
        with ThreadPoolExecutor(max_workers=1) as executor:
            restart = executor.submit(self.restart, "field-2")
            try:
                self.assertTrue(worker.restart_entered.wait(2))
                self.assertEqual(self.assign(REPLACEMENT_ASSIGNMENTS)[0], 409)
                board = self.get_board("hotel")
                self.assertEqual(self.connect_board("hotel", board, hosts=["hotel.local"])[0], 409)
                self.assertEqual(self.get_fleet()["assignments"], DEFAULT_ASSIGNMENTS)
            finally:
                worker.restart_release.set()
            self.assertEqual(restart.result(timeout=3), 200)
        self.assertEqual(self.assign(REPLACEMENT_ASSIGNMENTS)[0], 200)
        self.assert_restart_requests(**{"field-2": [UNIT]})

    def test_assignments_survive_server_restart(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        filename = Path(temp.name) / "assignments.json"
        before = self.start_server(assignments_path=filename)
        initial = self.get_fleet(server=before)
        self.assertEqual(initial["assignments"], DEFAULT_ASSIGNMENTS)
        status, _ = self.assign(REPLACEMENT_ASSIGNMENTS, server=before, token=initial["token"])
        self.assertEqual(status, 200)
        self.assertTrue(filename.is_file())
        before.shutdown()
        before.server_close()
        after = self.start_server(assignments_path=filename)
        state = self.get_fleet(server=after)
        self.assertEqual(state["assignments"], REPLACEMENT_ASSIGNMENTS)
        self.assertEqual([robot["id"] for robot in state["robots"]], REPLACEMENT_ASSIGNMENTS)

    def test_configure_offline_board_keeps_pins_ports_and_assignments(self):
        before = self.get_board("hotel")
        self.assertFalse(before["configured"] or before["online"])
        self.assertEqual(set(before), {"id", "label", "configured", "online", "hostname",
                                       "user", "hosts", "host_key_alias"})
        status, result = self.connect_board(
            "hotel", before, hostname="rtk-new-hotel", user="operator",
            hosts=["hotel.example", "2001:db8::23", "fe80::15%12"],
        )
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        after = self.get_board("hotel")
        self.assertTrue(after["configured"])
        self.assertFalse(after["online"])
        self.assertEqual(after["host_key_alias"], before["host_key_alias"])
        self.assertEqual(after["hostname"], "rtk-new-hotel")
        self.assertEqual(after["user"], "operator")
        self.assertEqual(after["hosts"], ["hotel.example", "2001:db8::23", "fe80::15%12"])
        row = profile_rows()[2]
        actual = self.server.workers["hotel"].profile
        for key in ("http_port", "nav_port", "host_key_alias", "known_hosts"):
            self.assertEqual(actual[key], row[key])
        fleet = self.get_fleet()
        self.assertNotEqual(fleet["token"], self.token)
        self.assertEqual(fleet["assignments"], DEFAULT_ASSIGNMENTS)
        self.assertIn(self.restart("field-1"), range(400, 500))
        self.assert_restart_requests()

    def test_online_board_only_allows_address_updates(self):
        before = self.get_board("field-1")
        self.assertTrue(before["online"])
        for change in ({"hostname": "different-field-name"}, {"user": "different-user"}):
            with self.subTest(change=change):
                self.assertEqual(self.connect_board("field-1", before, **change)[0], 409)

        self.assertEqual(self.connect_board("field-1", before)[0], 200)
        self.assertEqual(self.get_fleet()["token"], self.token)
        self.assertEqual(self.connect_board("field-1", before, hosts=["new.field.local"])[0], 200)
        self.assertTrue(self.get_board("field-1")["online"])
        self.assertEqual(self.get_board("field-1")["hosts"], ["new.field.local"])

    def test_connection_rejects_invalid_duplicate_and_stale_settings(self):
        board = self.get_board("hotel")
        previous = {key: board[key] for key in ("hostname", "user", "hosts")}
        proposed = {**previous, "previous": previous}
        for changes, headers in (
            ({"hostname": "SNOW-PI"}, {}),
            ({"user": "-oProxyCommand"}, {}),
            ({"hosts": ["host.example;ls"]}, {}),
            ({"hosts": ["fe80::g%5"]}, {}),
            ({"host_key_alias": "untrusted"}, {}),
            ({"previous": {**previous, "hosts": ["old.example"]}}, {}),
            ({"hosts": ["hotel.example"]}, {"Origin": "http://example.invalid"}),
            ({"hosts": ["hotel.example"]}, {"X-RTK-Token": None}),
        ):
            with self.subTest(changes=changes, headers=headers):
                status, _ = self.post("/api/boards/hotel/connection", {**proposed, **changes}, **headers)
                self.assertIn(status, range(400, 500))
        self.assertEqual(self.post("/api/boards/missing/connection", proposed)[0], 404)
        self.assertEqual(self.get_board("hotel"), board)
        self.assertEqual(self.get_fleet()["token"], self.token)
        self.assert_restart_requests()

    def test_connection_overlay_survives_restart_without_overwriting_assignments(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        connections = Path(temp.name) / "fleet.connections.json"
        assignments = Path(temp.name) / "fleet.assignments.json"
        before = self.start_server(assignments_path=assignments, connections_path=connections)
        initial = self.get_fleet(server=before)
        self.assertEqual(self.assign(REPLACEMENT_ASSIGNMENTS, server=before, token=initial["token"])[0], 200)
        board = self.get_board("hotel", server=before)
        prior = {key: board[key] for key in ("hostname", "user", "hosts")}
        proposed = {**prior, "hosts": ["hotel.example"]}
        assigned = self.get_fleet(server=before)
        self.assertEqual(self.post("/api/boards/hotel/connection", {**proposed, "previous": prior},
                                   server=before, token=assigned["token"])[0], 200)
        self.assertEqual(json.loads(connections.read_text(encoding="utf8")), {"hotel": proposed})
        self.assertEqual(json.loads(assignments.read_text(encoding="utf8")), REPLACEMENT_ASSIGNMENTS)
        before.shutdown()
        before.server_close()
        after = self.start_server(assignments_path=assignments, connections_path=connections)
        self.assertEqual(self.get_fleet(server=after)["assignments"], REPLACEMENT_ASSIGNMENTS)
        self.assertEqual(self.get_board("hotel", server=after)["hosts"], ["hotel.example"])

    @patch("server.save_local_json", side_effect=OSError("disk full"))
    def test_failed_connection_write_keeps_profile_worker_and_token(self, _save):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "fleet.connections.json"
        server = self.start_server(connections_path=path)
        before = self.get_fleet(server=server)
        board = self.get_board("hotel", server=server)
        prior = {key: board[key] for key in ("hostname", "user", "hosts")}
        status, _ = self.post("/api/boards/hotel/connection",
                              {**prior, "hosts": ["hotel.example"], "previous": prior},
                              server=server, token=before["token"])
        self.assertEqual(status, 500)
        self.assertEqual(self.get_board("hotel", server=server), board)
        self.assertEqual(server.workers["hotel"].profile["hosts"], [])
        self.assertEqual(self.get_fleet(server=server)["token"], before["token"])
        self.assertFalse(path.exists())

    def test_restart_reaches_only_selected_robot(self):
        status = self.restart("field-2")
        self.assertIn(status, range(200, 300))
        self.assert_restart_requests(**{"field-2": [UNIT]})

    def test_restart_group_requires_current_scope_and_reaches_only_selected_board(self):
        driver = "rtk-s1-driver.service"
        self.server.workers["field-2"].extra_services[driver] = "active"
        fleet = self.get_fleet()
        self.assertIn("DJI", fleet["restart_groups"]["dji"]["label"])
        robot = self.get_robots()["field-2"]
        url = "/api/robots/field-2/restart"
        selection = {"group": "camera", "expected_units": [driver]}
        self.assertEqual(robot["restart_groups"]["camera"]["units"], [UNIT])
        self.assertEqual(robot["restart_groups"]["dji"], {"state": "active", "units": [driver, UNIT]})
        self.assertEqual(self.post(url, selection)[0], 409)
        self.assertEqual(self.post(url, {**selection, "group": "unknown"})[0], 400)
        self.assertEqual(self.post(url, {**selection, "group": "dji", "expected_units": [UNIT, UNIT]})[0], 400)
        self.assertEqual(self.post(url, {"group": "camera", "expected_units": [UNIT]}, token="bad")[0], 403)
        self.assertEqual(self.post(url, {"group": "camera", "expected_units": [UNIT]})[0], 200)
        self.assert_restart_requests(**{"field-2": ["camera"]})

    def test_restart_rejects_unknown_unit_unknown_robot_and_offline_robot(self):
        for robot_id, unit in (("field-1", "unknown.service"), ("missing", UNIT), ("hotel", UNIT)):
            with self.subTest(robot_id=robot_id, unit=unit):
                self.assertIn(self.restart(robot_id, unit), range(400, 600))
        self.assert_restart_requests()

    def test_restart_rejects_missing_or_transitional_components(self):
        worker = self.server.workers["field-1"]
        for service_state in ("not-found", "activating", "deactivating", "unknown"):
            with self.subTest(service_state=service_state):
                worker.service_state = service_state
                self.assertEqual(self.restart("field-1"), 409)
        self.assert_restart_requests()

    def test_restart_rejects_cross_origin_missing_token_and_untrusted_host(self):
        for headers in (
            {"Origin": "http://example.invalid"},
            {"Origin": None},
            {"X-RTK-Token": "invalid"},
            {"X-RTK-Token": None},
            {"Host": f"example.invalid:{self.port}"},
        ):
            with self.subTest(headers=headers):
                self.assertIn(self.restart("field-1", **headers), range(400, 500))

        status, _ = self.request("GET", "/api/fleet", headers={"Host": f"example.invalid:{self.port}"})
        self.assertIn(status, range(400, 500))
        self.assert_restart_requests()

    def test_failed_restart_is_reported_and_polling_does_not_replay_it(self):
        worker = self.server.workers["field-1"]
        worker.result = (False, "Restart refused")
        self.assertIn(self.restart("field-1"), range(400, 600))
        worker.online = False
        self.assertFalse(self.get_robots()["field-1"]["online"])
        worker.online = True
        self.assertTrue(self.get_robots()["field-1"]["online"])
        self.assert_restart_requests(**{"field-1": [UNIT]})


if __name__ == "__main__":
    unittest.main()
