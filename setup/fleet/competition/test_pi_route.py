"""Exercise the route proxy with a stand-in for the board tunnel."""
from email.message import Message
from http.client import RemoteDisconnected
from io import BytesIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from competition.pi_route import PI_ROUTE_PORT, serve_pi_route


ORIGIN = "http://127.0.0.1:18091"


def request(action, post, body=b"", origin=ORIGIN, response=(200, b'{"state":"idle","message":"ready"}')):
    handler = Mock()
    handler.headers = Message()
    handler.headers["Origin"] = origin
    handler.headers["Content-Type"] = "application/json"
    handler.headers["Content-Length"] = str(len(body))
    handler.rfile = BytesIO(body)
    upstream = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)
    serve_pi_route(handler, "pi-route/" + action, post, upstream, ORIGIN)
    return handler, upstream


class RouteProxyTests(unittest.TestCase):
    def test_refused_connection_reports_start_was_not_delivered(self):
        handler, upstream = request("start", True, b'{"speed":0.5}', response=ConnectionRefusedError())
        status, result = handler.json.call_args.args
        self.assertEqual(status, 503)
        self.assertIs(result["delivered"], False)
        self.assertEqual(upstream.call_count, 1)

    def test_status_is_passive_and_preserves_a_board_json_response(self):
        handler, upstream = request("status", False, response=(200, b'{"state":"moving","message":"go","step":2}'))
        upstream.assert_called_once_with(PI_ROUTE_PORT, "GET", "/status", None, None, limit=8193, timeout=6)
        handler.send_body.assert_called_once_with(200, b'{"state": "moving", "message": "go", "step": 2}', "application/json")

    def test_post_accepts_only_same_origin_and_expected_json(self):
        for action, body, origin, status in (
            ("start", b'{"speed":0.2}', "https://example.test", 403),
            ("start", b'{"speed":true}', ORIGIN, 400),
            ("start", b'{"speed":NaN}', ORIGIN, 400),
            ("stop", b'{"speed":0.2}', ORIGIN, 400),
            ("stop", b"", ORIGIN, 400),
        ):
            with self.subTest(action=action, body=body, status=status):
                handler, upstream = request(action, True, body, origin)
                upstream.assert_not_called()
                self.assertEqual(handler.json.call_args.args[0], status)

    def test_only_mutating_methods_forward_post_and_a_lost_reply_is_not_retried(self):
        handler, upstream = request("start", False)
        upstream.assert_not_called()
        self.assertEqual(handler.json.call_args.args[0], 405)
        for action, body in (("start", b'{"speed":0.2}'), ("stop", b'{}')):
            with self.subTest(action=action):
                handler, upstream = request(action, True, body, response=RemoteDisconnected())
                upstream.assert_called_once_with(PI_ROUTE_PORT, "POST", "/" + action, body,
                                                 {"Content-Type": "application/json"}, limit=8193, timeout=3)
                self.assertEqual(handler.json.call_args.args[0], 503)

    def test_unparseable_backend_response_returns_json_error(self):
        for reply in (b"<html>not JSON</html>", b'{"state":"x","message":"y","step":NaN}', b" " * 8193):
            handler, _ = request("status", False, response=(200, reply))
            self.assertEqual(handler.json.call_args.args[0], 502)

    def test_command_list_is_sent_to_its_own_endpoint(self):
        body = b'{"speed":0.5,"commands":[{"drive":0.8},{"turn":90}]}'
        _, upstream = request("start",True,body)
        upstream.assert_called_once_with(PI_ROUTE_PORT,"POST","/start-commands",body,
                                         {"Content-Type":"application/json"},limit=8193,timeout=3)

    def test_old_pi_reports_an_update_instead_of_starting_its_fixed_route(self):
        reply = '{"state":"error","message":"Pi не распознала действие маршрута"}'.encode()
        handler, upstream = request("start", True, b'{"speed":0.5,"commands":[{"drive":0.8}]}',
                                    response=(400, reply))
        self.assertEqual(upstream.call_args.args[2], "/start-commands")
        self.assertEqual(upstream.call_count, 1)
        self.assertEqual(handler.json.call_args.args[0], 503)

    def test_preset_and_straight_mode_use_the_command_endpoint(self):
        body = b'{"speed":2,"preset":"route4","straight":"encoders"}'
        _, upstream = request("start", True, body)
        upstream.assert_called_once_with(PI_ROUTE_PORT, "POST", "/start-commands", body,
                                         {"Content-Type": "application/json"}, limit=8193, timeout=3)
        for invalid in (
            b'{"speed":0.5,"preset":"route6"}',
            b'{"speed":0.5,"preset":"route2","commands":[]}',
            b'{"speed":0.5,"preset":"route2","straight":"other"}',
            b'{"speed":0.5,"straight":"gyro"}',
        ):
            handler, upstream = request("start", True, invalid)
            self.assertEqual(handler.json.call_args.args[0], 400)
            upstream.assert_not_called()

    def test_only_cleaning_presets_forward_all_four_approach_depths(self):
        depths = {"А2": 0, "А4": 24, "Г2": 33, "Г4": 40}
        for preset in ("route3", "route5"):
            body = json.dumps({"speed": .5, "preset": preset, "approaches": depths}).encode()
            _, upstream = request("start", True, body)
            self.assertEqual(upstream.call_args.args[2], "/start-commands")
            self.assertEqual(json.loads(upstream.call_args.args[3])["approaches"], depths)
        for preset, approaches in (("route2", depths), ("route5", {"А2": 20}),
                                   ("route5", dict(depths, Г4=41)), ("route3", dict(depths, А2=True))):
            body = json.dumps({"speed": .5, "preset": preset, "approaches": approaches}).encode()
            handler, upstream = request("start", True, body)
            self.assertEqual(handler.json.call_args.args[0], 400)
            upstream.assert_not_called()

    def test_turning_mode_is_forwarded_only_with_a_route(self):
        for body in (
            b'{"speed":0.5,"preset":"route4","straight":"encoders","turning":"field"}',
            b'{"speed":0.5,"commands":[{"turn":90}],"turning":"relative"}',
        ):
            _, upstream = request("start", True, body)
            self.assertEqual(upstream.call_args.args[2], "/start-commands")
            self.assertEqual(json.loads(upstream.call_args.args[3]), json.loads(body))
        for body in (
            b'{"speed":0.5,"turning":"field"}',
            b'{"speed":0.5,"preset":"route2","turning":"compass"}',
            b'{"speed":0.5,"preset":"route2","turning":true}',
        ):
            handler, upstream = request("start", True, body)
            self.assertEqual(handler.json.call_args.args[0], 400)
            upstream.assert_not_called()

    def test_speech_flag_is_forwarded_only_with_a_route(self):
        for enabled in (True, False):
            body = json.dumps({"speed": .5, "preset": "route5", "speech": enabled}).encode()
            _, upstream = request("start", True, body)
            self.assertEqual(upstream.call_args.args[2], "/start-commands")
            self.assertIs(json.loads(upstream.call_args.args[3])["speech"], enabled)
        for body in (b'{"speed":0.5,"speech":true}', b'{"speed":0.5,"preset":"route5","speech":"true"}'):
            handler, upstream = request("start", True, body)
            self.assertEqual(handler.json.call_args.args[0], 400)
            upstream.assert_not_called()
