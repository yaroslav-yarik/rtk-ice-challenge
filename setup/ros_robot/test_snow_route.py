from concurrent.futures import Future
from http.client import HTTPConnection
import json
import math
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from snow_route import (
    CLEAN_APPROACH, FAST_ACCELERATION, GimbalAim, GimbalStartup, HeadingHold,
    MAX_COMMANDS, MAX_REQUEST_BYTES, ROUTE, ROUTE_2, ROUTE_3, ROUTE_5,
    SWEEP_SPEED_MAX, TURN_SPEED_MAX, TURN_SPEED_MIN, SnowRoute, command_steps, create_http, field_turn_delta, send_gauge_light, wheel_feedback, wrapped_angle,
)


class FakeControl:
    def __init__(self):
        self.active = False
        self.manual = False
        self.linear = self.lateral = self.yaw = 0.0
        self.armed = False
        self.stops = 0
        self.commands = []
        self.aims = []
        self.camera_online = True
        self.camera_legacy = False
        self.camera_fail_angles = set()
        self.camera_state = "done"
        self.camera_yaw = 0
        self.camera_mode = "follow"

    def publishers(self):
        return int(self.active) + int(self.manual)

    def has_driver(self):
        return True

    def create_publisher(self):
        self.active = True
        return object()

    def send(self, publisher, linear=0.0, yaw=0.0, lateral=0.0):
        self.linear, self.lateral, self.yaw = linear, lateral, yaw
        self.armed = self.armed or bool(linear or lateral or yaw)
        self.commands.append((linear, yaw))

    def request_stop(self):
        self.armed = False
        self.stops += 1
        return True

    def request_camera(self, name):
        if not self.camera_online:
            return None
        if name != "status":
            self.aims.append((name, self.linear, self.yaw))
            desired = self.camera_yaw
            if name == "left":
                desired = -90 if self.camera_legacy else max(-90, self.camera_yaw - 15)
            elif name == "right":
                desired = 90 if self.camera_legacy else min(90, self.camera_yaw + 15)
            elif name == "center":
                desired = 0
            elif name == "hold":
                self.camera_mode = "hold"
            elif name == "follow":
                self.camera_mode = "follow"
            self.camera_state = "error" if desired in self.camera_fail_angles else "done"
            if self.camera_state == "done":
                self.camera_yaw = desired
        result = {"id":len(self.aims), "state":self.camera_state}
        if name == "status" and not self.camera_legacy:
            result.update(angle=[self.camera_yaw, -4], mode=self.camera_mode)
        reply = Future()
        reply.set_result(SimpleNamespace(success=True, message=json.dumps(result)))
        return reply

    def release(self, publisher):
        self.active = False


class OnboardRouteTests(unittest.TestCase):
    def setUp(self):
        self.now, self.angle = 10.0, 3.10
        self.route, self.io = SnowRoute(), FakeControl()
        self.advance(1)

    def advance(self, ticks, feedback=True, stationary=False, freeze_gyro=False, verify_stop=True):
        for _ in range(ticks):
            self.now += .04
            if not stationary:
                self.angle += self.io.yaw * .04
            if feedback:
                moving = not stationary and bool(self.io.linear or self.io.lateral or self.io.yaw)
                self.route.esc = (self.now, self.io.linear if moving else 0.0, 30 if moving else 0,
                                  self.io.yaw if moving else 0.0, self.io.lateral if moving else 0.0)
                reported_angle = self.route.yaw[1] if freeze_gyro else math.remainder(self.angle, math.tau)
                self.route.yaw = self.now, reported_angle
                self.route.diagnostics = self.now, {
                    "armed": str(self.io.armed), "stop_verified": str(verify_stop and not moving), "independent_watchdog": "False",
                }, 1 if moving else 0
            self.route.tick(self.now, self.io)

    def test_runs_entire_route_without_more_http_requests(self):
        self.assertEqual(self.route.start(1.5, self.now)[0], 202)
        self.assertEqual(self.route.start(.2, self.now)[0], 409)
        inspection_ticks = {}
        for _ in range(4000):
            self.advance(1)
            if self.route.state == "inspecting":
                label = ROUTE[self.route.index][2]
                inspection_ticks[label] = inspection_ticks.get(label, 0) + 1
                self.assertEqual((self.io.linear,self.io.yaw), (0,0))
            if self.route.state == "completed":
                break
        self.assertEqual(self.route.status()["state"], "completed")
        self.assertFalse(self.io.active)
        self.assertEqual(list(inspection_ticks), ["А2","А4","Г4","Г2"])
        self.assertTrue(all(ticks * .04 >= 2 for ticks in inspection_ticks.values()))
        self.assertAlmostEqual(self.angle - 3.10, 3 * math.pi, delta=.25)
        self.assertTrue(any(linear < 0 for linear, _ in self.io.commands))
        self.assertTrue(any(yaw < 0 for _, yaw in self.io.commands))
        turns = [abs(yaw) for _, yaw in self.io.commands if yaw]
        self.assertAlmostEqual(max(turns), TURN_SPEED_MAX)
        self.assertAlmostEqual(min(turns), TURN_SPEED_MIN)
        self.assertLessEqual(max(abs(linear) for linear, _ in self.io.commands), 1.5)

    def test_route_geometry_inspects_four_marks_and_returns_to_a1(self):
        x, y, angle = 2.8, .4, math.pi / 2
        inspections = []
        for action,value,label in ROUTE:
            if action == "turn":
                angle += value
            elif action == "drive":
                x += value * math.cos(angle)
                y += value * math.sin(angle)
            else:
                inspections.append((label,round(x,2),round(y,2),round(math.cos(angle)),value))
        self.assertEqual(inspections,[
            ("А2",1.5,.4,1,2),("А4",.9,.4,-1,2),("Г4",.95,2.8,-1,2),("Г2",1.45,2.8,1,2),
        ])
        self.assertAlmostEqual(x,2.8)
        self.assertAlmostEqual(y,.4)

    def test_route2_geometry_inspects_from_centers_and_finishes_with_encoder_diagonal(self):
        x, y, angle = 2.8, .4, math.pi / 2
        gimbal = 0.0
        inspections = []
        for action,value,label in ROUTE_2:
            if action in ("turn", "turn_esc"):
                angle += value
            elif action == "drive":
                x += value * math.cos(angle)
                y += value * math.sin(angle)
            elif action == "aim" and label in ("left", "right", "center"):
                gimbal = {"left":math.pi / 2, "right":-math.pi / 2, "center":0.0}[label]
            elif action == "inspect":
                inspections.append((label,round(x,2),round(y,2),round(math.cos(angle + gimbal))))
        self.assertEqual(inspections, [("А2",1.2,.4,1), ("А4",1.2,.4,-1),
                                       ("Г2",1.2,2.8,1), ("Г4",1.2,2.8,-1)])
        self.assertEqual(ROUTE_2[-2][0], "turn_esc")
        self.assertAlmostEqual(math.degrees(ROUTE_2[-2][1]), 33.6901, places=4)
        self.assertAlmostEqual(x, 2.8)
        self.assertAlmostEqual(y, .4)

    def test_route2_aims_stationary_and_completes_in_both_straight_modes(self):
        for mode in ("encoders", "gyro"):
            with self.subTest(mode=mode):
                self.setUp()
                self.assertEqual(self.route.start(.5, self.now, preset="route2", straight=mode)[0], 202)
                inspections = {}
                for _ in range(5000):
                    step = self.route.steps[self.route.index][0] if self.route.index < len(ROUTE_2) else ""
                    self.advance(1, freeze_gyro=(step == "turn_esc"))
                    status = self.route.status()
                    target = status["inspection"]
                    if target and self.route.inspection_sweep.read_until:
                        inspections.setdefault(target["target"], set()).add(self.io.camera_yaw)
                    if self.route.state not in ("starting", "moving", "aiming", "inspecting", "paused", "stopping"):
                        break
                self.assertEqual(self.route.state, "completed", self.route.message)
                self.assertEqual(list(inspections), ["А2","А4","Г2","Г4"])
                for cell, sign in (("А2",-1),("А4",1),("Г2",-1),("Г4",1)):
                    self.assertEqual(inspections[cell], {sign * angle for angle in (60, 75, 90)})
                self.assertTrue(all(aim[1:] == (0.0,0.0) for aim in self.io.aims))
                self.assertEqual(self.route.message, "Маршрут завершён · финиш А1")

    def test_route3_cleans_from_the_corridors_and_returns_via_the_b_row(self):
        x, y, angle = 2.8, .4, math.pi / 2
        stops = []
        sweeps = {}
        return_cells = []
        for action, value, label in ROUTE_3:
            if action == "turn":
                angle += value
            elif action in ("drive", "clean_drive", "align"):
                x += value * math.cos(angle)
                y += value * math.sin(angle)
                if label in ("в Б3", "в Б1", "на финиш А1"):
                    return_cells.append((round(x, 2), round(y, 2)))
            elif action == "strafe":
                x -= value * math.sin(angle)
                y += value * math.cos(angle)
                sweeps.setdefault(label, []).append((round(x, 2), round(y, 2)))
            elif action == "inspect":
                stops.append((label, round(x, 2), round(y, 2), value))
            else:
                self.fail(f"Unexpected route action {action}")
        self.assertEqual(stops, [
            ("Г2", 1.50, 2.8, 2), ("Г4", .90, 2.8, 2), ("А2", 1.50, .4, 2), ("А4", .90, .4, 2),
        ])
        self.assertIn(("turn", -math.pi, "к Г4"), ROUTE_3)
        self.assertEqual(return_cells, [(1.2, 1.2), (2.8, 1.2), (2.8, .4)])
        self.assertAlmostEqual(CLEAN_APPROACH - .24, .06)
        for label, center_x, center_y, _ in stops:
            direction = 1 if label.endswith("2") else -1
            offsets = (.25, -.25, .25, -.25, 0)
            self.assertEqual(sweeps[label], [
                (center_x, round(center_y + direction * offset, 2)) for offset in offsets
            ])
        self.assertAlmostEqual(x, 2.8)
        self.assertAlmostEqual(y, .4)

    def test_route3_approach_cannot_extend_to_compensate_for_earlier_errors(self):
        self.route.start(.5, self.now, preset="route3", straight="gyro")
        self.route.distance_error = [.1, 0]
        self.assertEqual(self.route.corrected_motion("clean_drive", CLEAN_APPROACH), CLEAN_APPROACH)
        self.route.distance_error = [-.1, 0]
        self.assertGreater(self.route.corrected_motion("clean_drive", CLEAN_APPROACH), 0)

    def test_route4_accelerates_and_brakes_before_completing_the_diagonal(self):
        self.assertEqual(self.route.start(1.5, self.now, preset="route4", straight="gyro")[0], 202)
        self.assertIs(self.route.steps, ROUTE_2)
        speeds = []
        for _ in range(5000):
            self.advance(1)
            if self.route.index == len(ROUTE_2) - 1 and self.io.linear > 0:
                speeds.append(self.io.linear)
            if self.route.state in ("completed", "error", "stopped"):
                break
        self.assertEqual(self.route.state, "completed", self.route.message)
        self.assertEqual(max(speeds), 1.5)
        peak = speeds.index(1.5)
        self.assertLess(speeds[0], .25)
        self.assertLess(speeds[-1], .45)
        for previous, current in zip(speeds[:peak], speeds[1:peak + 1]):
            self.assertLessEqual(previous, current)
            self.assertLessEqual(current - previous, FAST_ACCELERATION * .04 + 1e-8)
        self.assertTrue(all(previous >= current for previous, current in zip(speeds[peak:], speeds[peak + 1:])))
        self.assertEqual(self.io.linear, 0)

    def test_route3_inspects_and_skips_cleaning_without_a_confirmed_plate(self):
        for mode in ("encoders", "gyro"):
            with self.subTest(mode=mode):
                self.setUp()
                self.assertEqual(self.route.start(.5, self.now, preset="route3", straight=mode)[0], 202)
                stops = {}
                for _ in range(6000):
                    self.advance(1)
                    if self.route.state == "inspecting":
                        cell = self.route.status()["inspection"]["target"]
                        stops.setdefault(cell, set()).add(self.io.camera_yaw)
                        self.assertEqual((self.io.linear, self.io.lateral, self.io.yaw), (0, 0, 0))
                    self.assertEqual(self.io.lateral, 0)
                    if self.route.state in ("completed", "error", "stopped"):
                        break
                self.assertEqual(self.route.state, "completed", self.route.message)
                self.assertEqual(list(stops), ["Г2", "Г4", "А2", "А4"])
                self.assertTrue(all(angles == {0, -15, 15} for angles in stops.values()))
                self.assertEqual(self.route.skipped_cleaning, ["Г2", "Г4", "А2", "А4"])
                self.assertFalse(self.io.active)

    def test_route3_stops_early_at_target_box_and_retreats_only_the_distance_travelled(self):
        self.assertEqual(self.route.start(.5, self.now, preset="route3", straight="gyro")[0], 202)
        for _ in range(3000):
            self.advance(1)
            if (self.route.state == "moving" and self.route.steps[self.route.index][0] == "align"
                    and self.route.progress >= .09):
                break
        else:
            self.fail(self.route.message)
        index = self.route.index
        stamp = 1_800_000_000_000_000_000
        report = {"profile": "snow", "state": "LIVE", "source_stamp_ns": stamp, "image_size": [1000, 500],
                  "snow_objects": [{"name": "nameplate", "box_xyxy": [285, 340, 435, 470]}]}
        self.route.observe_inspection(json.dumps(report), self.now, wall_ns=stamp + 50_000_000)
        self.advance(1)
        self.assertEqual(self.route.index, index)
        self.assertEqual(self.io.linear, 0)
        report["source_stamp_ns"] += 500_000_000
        self.advance(12)
        self.route.observe_inspection(json.dumps(report), self.now, wall_ns=stamp + 550_000_000)
        self.advance(1)
        self.assertEqual(self.route.index, index + 1)
        self.assertEqual((self.io.linear, self.io.lateral), (0, 0))
        travel = self.route.aligned_travel
        self.assertGreaterEqual(travel, .09)
        self.assertLess(travel, .14)
        retreat = 0.0
        for _ in range(3000):
            if self.route.index == index + 7 and self.io.linear < 0:
                retreat -= self.io.linear * .04
            if self.route.index > index + 7:
                break
            self.advance(1)
        self.assertGreater(retreat, .05)
        self.assertAlmostEqual(retreat, travel, delta=.025)

    def test_cleaning_presets_use_individual_depths_and_omit_zero_drive(self):
        depths = {"А2": 1, "А4": 0, "Г2": 40, "Г4": 23}
        for preset, sequence in (("route3", ["Г2", "Г4", "А2", "А4"]),
                                 ("route5", ["А2", "А4", "Г2", "Г4"])):
            with self.subTest(preset=preset):
                self.setUp()
                self.assertEqual(self.route.start(.5, self.now, preset=preset, approaches=depths)[0], 202)
                stops = []
                x, y, angle = 2.8, .4, math.pi / 2
                for action, amount, label in self.route.steps:
                    if action == "turn":
                        angle += amount
                    elif action in ("drive", "clean_drive", "align"):
                        x += math.cos(angle) * amount
                        y += math.sin(angle) * amount
                    elif action == "strafe":
                        x -= math.sin(angle) * amount
                        y += math.cos(angle) * amount
                    elif action in ("wait", "inspect"):
                        stops.append((label, round(x, 2), round(y, 2)))
                self.assertEqual(stops, [
                    (cell, round(1.2 + (1 if cell.endswith("2") else -1) * depths[cell] / 100, 2),
                     2.8 if cell.startswith("Г") else .4) for cell in sequence
                ])
                self.assertAlmostEqual(x, 2.8)
                self.assertAlmostEqual(y, .4)
                self.assertNotIn(0, [amount for action, amount, _ in self.route.steps if action == "clean_drive"])

    def test_route5_corrects_both_axes_and_returns_after_a_backward_approach(self):
        for distant, right_of_reference in ((False, False), (True, True)):
            with self.subTest(distant=distant, right_of_reference=right_of_reference):
                self.setUp()
                self.route.start(.5, self.now, preset="route5", straight="gyro")
                for _ in range(2500):
                    self.advance(1)
                    if self.route.state == "moving" and self.route.steps[self.route.index][0] == "align":
                        break
                else:
                    self.fail(self.route.message)
                index = self.route.index

                def observe(box):
                    stamp = round(self.now * 1e9)
                    report = {"profile": "snow", "state": "LIVE", "source_stamp_ns": stamp,
                              "image_size": [1000, 500],
                              "snow_objects": [{"name": "nameplate", "box_xyxy": box}]}
                    self.route.observe_inspection(json.dumps(report), self.now, wall_ns=stamp)

                box = [395, 350, 495, 435] if distant else [165, 310, 365, 475]
                for _ in range(14):
                    observe(box)
                    self.advance(1)
                    self.assertGreater(self.io.linear if distant else -self.io.linear, 0)
                    self.assertGreater(-self.io.lateral if right_of_reference else self.io.lateral, 0)
                for _ in range(2):
                    observe([285, 340, 435, 470])
                    self.advance(1)
                self.assertEqual(self.route.index, index + 1)
                self.assertNotIn("А2", self.route.skipped_cleaning)
                if distant:
                    continue
                self.assertLess(self.route.aligned_travel, -.02)
                for _ in range(2500):
                    self.advance(1)
                    if self.route.index == index + 7 and self.io.linear > 0:
                        break
                else:
                    self.fail("The return should advance after a backward approach")

    def test_route5_confirms_plates_before_cleaning(self):
        for camera_available in (True, False):
            with self.subTest(camera_available=camera_available):
                self.setUp()
                self.assertEqual(self.route.start(.5, self.now, preset="route5", straight="gyro")[0], 202)
                self.assertIs(self.route.steps, ROUTE_5)
                self.advance(40)
                self.io.camera_online = camera_available
                progress = {}
                for _ in range(6000):
                    self.advance(1)
                    if camera_available and self.route.state == "moving" and self.route.steps[self.route.index][0] == "align":
                        stamp = round(self.now * 1e9)
                        report = {"profile": "snow", "state": "LIVE", "source_stamp_ns": stamp, "image_size": [1000, 500],
                                  "snow_objects": [{"name": "nameplate", "box_xyxy": [285, 340, 435, 470]}]}
                        self.route.observe_inspection(json.dumps(report), self.now, wall_ns=stamp)
                    if self.route.state == "inspecting":
                        cell = self.route.status()["inspection"]["target"]
                        progress.setdefault(cell, set()).add("inspect")
                        self.assertEqual((self.io.linear, self.io.lateral, self.io.yaw), (0, 0, 0))
                    if self.io.lateral:
                        cell = self.route.steps[self.route.index][2]
                        self.assertFalse(camera_available and cell not in progress)
                        progress.setdefault(cell, set()).add("sweep")
                    if self.route.state in ("completed", "error", "stopped"):
                        break
                self.assertEqual(self.route.state, "completed", self.route.message)
                self.assertEqual(list(progress), ["А2", "А4", "Г2", "Г4"] if camera_available else [])
                self.assertTrue(all(actions == ({"inspect", "sweep"} if camera_available else {"sweep"})
                                    for actions in progress.values()))
                self.assertEqual(self.route.skipped_cleaning, [] if camera_available else ["А2", "А4", "Г2", "Г4"])
                self.assertEqual(self.route.skipped_inspections, [] if camera_available else ["А2", "А4", "Г2", "Г4"])

    def test_forward_sweep_uses_stationary_views_and_restores_heading(self):
        for failed, expected in ((set(), {0, 15, -15}), ({15}, {0, -15})):
            with self.subTest(failed=failed):
                self.setUp()
                self.io.camera_fail_angles = failed
                self.route.start(.5, self.now, steps=(("inspect", 2, "А2"), ("drive", .10, "дальше")))
                angles = set()
                for _ in range(800):
                    self.advance(1)
                    if self.route.state == "inspecting":
                        self.assertEqual((self.io.linear, self.io.lateral, self.io.yaw), (0, 0, 0))
                        if self.route.inspection_sweep.read_until:
                            angles.add(self.io.camera_yaw)
                    if self.route.state == "completed":
                        break
                self.assertEqual(self.route.state, "completed", self.route.message)
                self.assertEqual(angles, expected)
                self.assertEqual(self.io.camera_yaw, 0)
                self.assertEqual(self.route.skipped_inspections, [])

    def test_stopping_during_sweep_blocks_later_camera_commands_and_moving_frames(self):
        self.route.start(.5, self.now, steps=(("inspect", 2, "А2"),))
        for _ in range(150):
            self.advance(1)
            sweep = self.route.inspection_sweep
            if sweep is not None and sweep.read_until is not None:
                break
        self.assertIsNotNone(self.route.inspection_sweep.read_until)

        def frame(plate, age_ns):
            wall = round(self.now * 1e9)
            report = {"state":"LIVE", "source_stamp_ns":wall - age_ns,
                      "regions":{"readings":[{"name":"nameplate", "value":{"code":plate}}]}}
            self.route.observe_inspection(json.dumps(report), self.now, wall)

        self.advance(2)
        frame("А", 20_000_000)
        frame("А", 10_000_000)
        while self.route.inspection_sweep.read_until is not None:
            self.advance(1)
        frame("Г", 20_000_000)
        frame("Г", 10_000_000)
        issued = len(self.io.aims)
        self.route.stop(self.now)
        self.advance(20)
        self.assertEqual(self.route.state, "stopped")
        self.assertEqual(len(self.io.aims), issued)
        self.assertEqual(self.route.inspections.snapshot(), [{"target":"А2","index":1,"plate":"А"}])

    def test_legacy_side_uses_only_original_angle(self):
        self.io.camera_legacy = True
        self.route.start(.5, self.now, steps=(("aim",0,"right"),("inspect",2,"А2")))
        for _ in range(300):
            self.advance(1)
            if self.route.state == "completed":
                break
        self.assertEqual(self.route.state, "completed", self.route.message)
        self.assertEqual([command for command, *_ in self.io.aims], ["hold", "center", "down", "follow", "right"])
        self.assertEqual(self.io.camera_yaw, 90)
        self.assertEqual(self.route.inspections.snapshot(), [{"target":"А2","index":1}])

    def test_unavailable_camera_skips_reading_and_continues_route(self):
        self.route.start(.5, self.now, steps=(("aim",0,"left"),("inspect",2,"А2"),("drive",.10,"дальше")),
                         straight="encoders")
        for _ in range(80):
            self.advance(1)
            if self.route.publisher is not None:
                break
        self.assertIsNotNone(self.route.publisher)
        self.io.camera_online = False
        with self.assertLogs("rtk-snow-route", level="WARNING"):
            for _ in range(600):
                self.advance(1)
                self.assertNotEqual(self.route.state, "inspecting")
                if self.route.state == "completed":
                    break
        self.assertEqual(self.route.state, "completed", self.route.message)
        self.assertIn("камера не навелась на А2", self.route.message)
        self.assertTrue(any(linear > 0 for linear,_ in self.io.commands))

    def test_gimbal_waits_for_matching_action_confirmation(self):
        pending = []
        def request(name):
            future = Future()
            pending.append((name, future))
            return future
        def reply(id, state):
            pending[-1][1].set_result(SimpleNamespace(success=True, message=json.dumps({"id":id, "state":state})))

        aim = GimbalAim("left", 0.0)
        self.assertIsNone(aim.update(0.0, request))
        self.assertEqual(pending[-1][0], "status")
        reply(6, "done")
        self.assertIsNone(aim.update(.20, request))
        self.assertEqual(pending[-1][0], "left")
        reply(7, "moving")
        self.assertIsNone(aim.update(.40, request))
        self.assertEqual(pending[-1][0], "status")
        reply(6, "done")
        self.assertIsNone(aim.update(.60, request))
        reply(7, "done")
        self.assertIs(aim.update(.80, request), True)

    def test_wheel_and_gyro_correct_a_left_drift_without_reversing_linear_speed(self):
        linear = wheel_feedback([60,-60,-60,60], 10.0)
        self.assertAlmostEqual(linear[1], math.tau * .05)
        self.assertAlmostEqual(linear[3], 0)
        yaw = wheel_feedback([60,60,60,60], 10.0)
        self.assertAlmostEqual(yaw[1], 0)
        self.assertAlmostEqual(yaw[3], math.tau * .05 / .20)
        left = wheel_feedback([60,60,-60,-60], 10.0)
        right = wheel_feedback([-60,-60,60,60], 10.0)
        self.assertAlmostEqual(left[1], 0)
        self.assertAlmostEqual(left[3], 0)
        self.assertAlmostEqual(left[4], math.tau * .05)
        self.assertAlmostEqual(right[4], -left[4])
        encoders = HeadingHold("encoders", (10.0, 0.0))
        self.assertLess(encoders.update((10.1,.10)), 0)
        gyro = HeadingHold("gyro", (10.0, math.pi - .03))
        self.assertLess(gyro.update((10.1,-math.pi + .03)), 0)

    def test_camera_prepares_in_order_before_chassis_has_a_publisher(self):
        requests = []
        gimbal = GimbalStartup()

        def request(action):
            future = Future()
            requests.append((action, future))
            return future

        for index, direction in enumerate(("hold", "center", "down", "follow"), 1):
            now = index * 2.0
            self.assertFalse(gimbal.update(now, request))
            self.assertEqual(requests[-1][0], direction)
            requests[-1][1].set_result(SimpleNamespace(
                success=True, message=json.dumps({"id":index, "state":"moving"})))
            self.assertFalse(gimbal.update(now + .2, request))
            self.assertEqual(requests[-1][0], "status")
            requests[-1][1].set_result(SimpleNamespace(
                success=True, message=json.dumps({"id":index, "state":"done"})))
            self.assertEqual(gimbal.update(now + .4, request), direction == "follow")

        self.assertEqual(self.route.start(.5,self.now)[0],202)
        self.advance(45)
        self.assertEqual([action for action, linear, yaw in self.io.aims
                          if linear == yaw == 0], ["hold", "center", "down", "follow"])
        self.assertGreater(self.io.linear, 0)

    def test_camera_unavailable_at_start_keeps_route_stationary_until_camera_recovers(self):
        self.io.camera_online = False
        self.assertEqual(self.route.start(.5,self.now)[0],202)
        self.advance(260)
        self.assertEqual(self.route.state, "starting")
        self.assertIsNone(self.route.publisher)
        self.assertEqual(self.io.commands, [])
        self.io.camera_online = True
        self.advance(55)
        self.assertEqual(self.route.state, "moving")
        self.assertGreater(self.io.linear, 0)

    def test_inspection_waits_for_stop_confirmation_then_reopens_the_same_view(self):
        self.route.start(.5, self.now, steps=(("inspect", 2, "А2"), ("drive", .10, "дальше")))
        for _ in range(150):
            self.advance(1)
            if self.route.state == "inspecting":
                break
        self.assertEqual(self.route.state, "inspecting")
        sweep = self.route.inspection_sweep
        index = sweep.index
        commands_issued = len(self.io.aims)
        self.advance(90, feedback=False)
        self.assertTrue(self.route.camera_stop_waiting)
        self.assertEqual(self.route.state, "inspecting")
        self.assertEqual(sweep.index, index)
        self.assertEqual(len(self.io.aims), commands_issued)
        self.assertEqual((self.io.linear, self.io.lateral, self.io.yaw), (0, 0, 0))
        self.advance(20)
        self.assertFalse(self.route.camera_stop_waiting)
        self.assertEqual(sweep.index, index)
        self.assertGreater(sweep.read_until, self.now)
        for _ in range(750):
            self.advance(1)
            if self.route.state == "completed":
                break
        self.assertEqual(self.route.state, "completed", self.route.message)

    def test_inspection_accepts_fresh_stationary_encoders_without_driver_stop_flag(self):
        self.route.start(.5, self.now, steps=(("inspect", 2, "А2"),))
        for _ in range(150):
            self.advance(1)
            if self.route.state == "inspecting":
                break
        self.assertEqual(self.route.state, "inspecting")
        self.advance(18, verify_stop=False)
        self.assertFalse(self.route.camera_stop_waiting)
        self.assertEqual(self.route.state, "inspecting")

    def test_small_translation_and_turn_errors_are_carried_to_matching_steps(self):
        self.route.start(.5,self.now)
        self.route.progress = .73
        self.route.finish_motion("drive",.8,1,self.now)
        self.assertAlmostEqual(self.route.corrected_motion("drive",-.2),-.13)
        self.route.progress = math.radians(87)
        self.route.finish_motion("turn",math.pi / 2,1,self.now)
        self.assertAlmostEqual(self.route.corrected_motion("drive",.8),.8)
        self.assertAlmostEqual(self.route.corrected_motion("turn",-math.pi / 2),math.radians(-87))

    def test_field_turns_measure_the_yaw_needed_after_underturn_and_conserve_it_through_pause(self):
        origin = math.radians(179)
        self.angle = origin
        self.advance(1)
        steps = (("turn", math.pi / 2, "первый"), ("turn_esc", math.pi / 2, "второй"))
        self.assertEqual(self.route.start(.5, self.now, steps=steps, straight="encoders", turning="field")[0], 202)
        for _ in range(250):
            self.advance(1)
            if self.route.index == 1:
                break
        self.assertEqual(self.route.index, 1)
        self.assertAlmostEqual(self.route.field_zero, origin)
        self.angle = origin + math.radians(85)
        self.advance(24, stationary=True)
        self.assertEqual(self.route.state, "moving")
        self.assertAlmostEqual(math.degrees(self.route.field_turn), 95)
        self.advance(30)
        self.advance(50, feedback=False)
        self.assertEqual(self.route.state, "paused")
        self.assertEqual(self.io.yaw, 0)
        self.assertAlmostEqual(math.degrees(self.route.field_turn), 95)
        for _ in range(250):
            self.advance(1)
            if self.route.state == "completed":
                break
        self.assertEqual(self.route.state, "completed", self.route.message)
        self.assertAlmostEqual(wrapped_angle(self.angle - origin - math.pi), 0, delta=.04)

    def test_field_u_turn_retains_intended_side_and_avoids_full_rotation(self):
        for planned, measured, amount, expected in (
            (179, -175, 180, 174), (179, -175, -180, -186),
            (0, 175, -180, 5), (0, -175, 180, -5),
        ):
            with self.subTest(planned=planned, measured=measured, amount=amount):
                self.assertAlmostEqual(
                    math.degrees(field_turn_delta(*map(math.radians, (planned, measured, amount)))),
                    expected,
                )

    def test_field_gyro_straight_corrects_drift_against_the_planned_course(self):
        self.route.start(.4, self.now, steps=(("drive", .5, "участок"),), straight="gyro", turning="field")
        for _ in range(20):
            self.advance(1, stationary=True)
            if self.route.publisher is not None:
                break
        self.assertIsNotNone(self.route.publisher)
        self.angle += math.radians(5)
        for _ in range(25):
            self.advance(1, stationary=True)
            if self.io.linear > 0:
                break
        self.assertGreater(self.io.linear, 0)
        self.assertLess(self.io.yaw, 0)

    def test_gauge_led_uses_confirmed_current_visit_and_clears_previous_color(self):
        colors, speech = [], []
        self.route = SnowRoute(colors.append, lambda run_id, reading: speech.append((run_id, reading)))
        steps = tuple(("inspect", 2, target) for target in ("А2", "А4", "Г2", "А2"))
        self.route.start(.5, self.now, steps=steps, speech=True)
        for _ in range(1250):
            self.advance(1)
            sweep = self.route.inspection_sweep
            if (self.route.state == "inspecting" and sweep.read_until is not None
                    and self.route.index < 3 and self.now - sweep.opened >= .10):
                value = {"sector": ("red", "green")[self.route.index]} if self.route.index < 2 else None
                reading = {"name":"gauge","value":value}
                if value is None:
                    reading.update(reason="boundary", diagnostics={"candidates":[{"boundary_arrow_verified":True}]})
                wall = round(self.now * 1e9)
                self.route.observe_inspection(json.dumps(
                    {"state":"LIVE","source_stamp_ns":wall,"snow_objects":[reading]}), self.now, wall)
                self.assertEqual((self.io.linear, self.io.yaw, self.io.lateral), (0, 0, 0))
            if self.route.state == "completed":
                break
        self.assertEqual(self.route.state, "completed", self.route.message)
        self.assertEqual(colors, ["000000","ff0000","000000","00ff00",
                                  "000000","ffa000","000000","000000"])

        self.assertEqual([reading.get("gauge") for _, reading in speech],
                         ["красный", "зелёный", "между красным и зелёным", None])
        self.assertTrue(all(run_id == self.route.run_id for run_id, _ in speech))
        self.assertEqual(speech[-1][1], {"target": "А2", "index": 1})
        previous_id = self.route.run_id
        self.assertTrue(self.route.speech_is_current(previous_id))
        self.route.stop(self.now)
        self.assertFalse(self.route.speech_is_current(previous_id))
        self.route.start(.5, self.now, steps=steps)
        self.assertFalse(self.route.speech)
        self.assertFalse(self.route.speech_is_current(previous_id))
        self.assertEqual(self.route.start(.5, self.now, speech="true")[0], 400)

    def test_gauge_led_transport_is_loopback_and_failure_is_best_effort(self):
        with patch("snow_route.HTTPConnection") as factory:
            connection = factory.return_value
            connection.getresponse.return_value.status = 200
            send_gauge_light("ff0000")
            factory.assert_called_once_with("127.0.0.1", 8882, timeout=.8)
            connection.request.assert_called_once_with("POST", "/led", b"ff0000", {"Content-Type":"text/plain"})
            connection.request.side_effect = TimeoutError
            with self.assertLogs("rtk-snow-route", level="WARNING"):
                send_gauge_light("00ff00")
            self.assertEqual(connection.close.call_count, 2)

    def test_stalled_near_target_advances_but_stalled_far_away_stops(self):
        for progress,state in ((.73,"starting"),(.50,"stopping")):
            with self.subTest(progress=progress):
                self.setUp()
                self.route.start(.5,self.now)
                self.advance(42,stationary=True)
                self.assertEqual(self.route.state,"moving")
                self.route.progress = self.route.best = progress
                self.route.advanced = self.now - 3.6
                self.advance(1,stationary=True)
                self.assertEqual(self.route.state,state)
                self.assertEqual(self.io.linear,0)

    def test_missing_feedback_pauses_and_keeps_step_progress(self):
        self.route.start(.35, self.now)
        self.advance(48)
        before = self.route.progress
        self.assertGreater(before, .1)
        self.advance(70, feedback=False)
        self.assertEqual(self.route.state, "paused")
        paused_progress = self.route.progress
        self.assertEqual(self.io.linear, 0)
        zero_start = len(self.io.commands)
        self.advance(50, feedback=False)
        self.assertTrue(all(command == (0, 0) for command in self.io.commands[zero_start:]))
        self.advance(12)
        self.assertEqual(self.route.state, "moving")
        self.assertGreaterEqual(self.route.progress, max(before, paused_progress))
        self.route.stop(self.now)
        self.advance(30)
        self.assertEqual(self.route.state, "stopped")
        self.assertFalse(self.io.active)

    def test_start_keeps_same_run_when_telemetry_arrives_late(self):
        for mode in ("gyro", "encoders"):
            with self.subTest(mode=mode):
                self.route, self.io = SnowRoute(), FakeControl()
                status, pending = self.route.start(.35, self.now, preset="route3", straight=mode)
                self.assertEqual(status, 202)
                self.assertEqual(pending["state"], "starting")
                self.assertEqual(self.route.start(.35, self.now, preset="route3")[0], 409)
                self.advance(125, feedback=False)
                self.assertEqual(self.route.run_id, pending["run_id"])
                self.assertEqual(self.route.state, "starting")
                self.assertIn("телеметрию", self.route.message)
                self.assertIsNone(self.route.publisher)
                self.assertEqual(self.io.commands, [])
                self.advance(6)
                self.assertIsNone(self.route.publisher)
                self.advance(25)
                self.assertEqual(self.route.state, "moving")
                self.assertGreater(self.io.linear, 0)
                self.assertEqual(self.route.run_id, pending["run_id"])

    def test_stop_cancels_start_waiting_for_telemetry_without_any_motion(self):
        self.route.esc, self.route.yaw, self.route.diagnostics = None, None, None
        self.assertEqual(self.route.start(.3, self.now)[0], 202)
        self.advance(75, feedback=False)
        self.route.stop(self.now)
        self.assertEqual(self.route.state, "stopped")
        self.advance(35)
        self.assertIsNone(self.route.publisher)
        self.assertEqual(self.io.commands, [])

    def test_stale_feedback_is_waitable_but_fresh_watchdog_is_a_fault(self):
        self.route.diagnostics = self.now, {"independent_watchdog": "False"}, 2
        self.route.esc, self.route.yaw = None, None
        self.assertEqual(self.route.start(.3, self.now)[0], 202)
        self.advance(60, feedback=False)
        self.assertEqual(self.route.state, "starting")
        self.assertIsNone(self.route.publisher)
        self.route.diagnostics = self.now, {"independent_watchdog": "True"}, 2
        self.route.tick(self.now, self.io)
        self.assertEqual(self.route.state, "error")
        self.assertEqual(self.route.start(.3, self.now)[0], 409)
        self.assertEqual(self.io.commands, [])

    def test_manual_publisher_prevents_route_from_moving(self):
        self.io.manual = True
        self.route.start(.8, self.now)
        self.advance(85)
        self.assertEqual(self.route.state, "error")
        self.assertEqual(self.io.commands, [])

    def test_start_waits_for_confirmed_stop_and_clears_a_stationary_manual_latch(self):
        self.io.armed = True
        self.route.diagnostics[1]["armed"] = "True"
        self.route.diagnostics[1]["stop_verified"] = "False"
        self.assertEqual(self.route.start(.3,self.now)[0],202)
        self.route.tick(self.now,self.io)
        self.assertEqual(self.io.commands,[])
        self.assertEqual(self.io.stops,0)
        self.advance(42)
        self.assertEqual(self.io.stops,1)
        self.assertGreater(self.io.linear,0)

    def test_custom_run_executes_signed_legs_and_reports_custom_finish(self):
        steps = command_steps([{"turn": 35}, {"drive": .16}, {"inspect": "А2"},
                               {"drive": -.12}, {"turn": -35}])
        self.assertEqual(self.route.start(.3, self.now, steps)[0], 202)
        for _ in range(1200):
            self.advance(1)
            if self.route.state == "completed":
                break
        status = self.route.status()
        self.assertEqual(status["state"], "completed")
        self.assertNotIn("А1", status["message"])
        self.assertEqual(status["inspections"], [{"target": "А2", "index": 1}])
        self.assertTrue(any(linear < 0 for linear, _ in self.io.commands))
        self.assertTrue(any(yaw < 0 for _, yaw in self.io.commands))
        self.assertFalse(self.io.active)
        self.assertEqual(self.route.start(.3, self.now)[0], 202)
        self.assertIs(self.route.steps, ROUTE)

    def test_custom_compensation_projects_oblique_headings_and_keeps_sign(self):
        self.route.start(.3, self.now, command_steps([{"drive": .1}]))
        self.route.planned_yaw = math.radians(35)
        self.route.distance_error = [.02, .04]
        expected = .1 + .02 * math.cos(self.route.planned_yaw) + .04 * math.sin(self.route.planned_yaw)
        self.assertAlmostEqual(self.route.corrected_motion("drive", .1), expected)
        self.route.distance_error = [.1, 0]
        self.assertLess(self.route.corrected_motion("drive", -.05), 0)

    def test_command_list_rejects_bad_shapes_wrong_cells_and_limits(self):
        invalid = [[], [{}], [{"drive": .1, "turn": 90}], [{"drive": True}], [{"drive": 0}],
                   [{"drive": 2.401}], [{"drive": float("nan")}], [{"turn": float("inf")}],
                   [{"turn": "90"}], [{"turn": 4.99}], [{"turn": -181}], [{"inspect": "А3"}],
                   [{"inspect": []}], [{"sleep": 2}], [{"drive": .1}] * (MAX_COMMANDS + 1)]
        for commands in invalid:
            with self.subTest(commands=commands):
                with self.assertRaises(ValueError):
                    command_steps(commands)
        self.assertEqual(len(command_steps([{"drive": -.05}] * MAX_COMMANDS)), MAX_COMMANDS)
        self.assertEqual(command_steps([{"drive": 2.4}, {"turn": -180}])[1][1], -math.pi)

    def test_http_custom_json_with_many_steps_and_body_limit(self):
        now = time.monotonic()
        self.route.esc, self.route.yaw = (now, 0.0, 0), (now, 0.0)
        self.route.report_diagnostics(now, {"independent_watchdog": "False"}, bytes([1]))
        server = create_http(self.route, ("127.0.0.1", 0))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(body):
            now = time.monotonic()
            self.route.esc, self.route.yaw = (now, 0.0, 0, 0.0), (now, 0.0)
            self.route.report_diagnostics(now, {"independent_watchdog": "False"}, bytes([1]))
            conn = HTTPConnection(*server.server_address, timeout=1)
            try:
                conn.request("POST", "/start-commands", body, {"Content-Type": "application/json"})
                result = conn.getresponse()
                result.read()
                return result.status
            finally:
                conn.close()

        valid = json.dumps({"speed": .61, "commands": [{"drive": -.05}] * MAX_COMMANDS}).encode()
        self.assertGreater(len(valid), 128)
        self.assertEqual(post(b" " * (MAX_REQUEST_BYTES + 1)), 400)
        self.assertEqual(post(b'{"speed":0.61,"commands":null}'), 400)
        self.assertEqual(post(b'{"speed":0.61,"preset":"route1","straight":"other"}'), 400)
        self.assertEqual(post(b'{"speed":0.61,"preset":"route2","commands":[]}'), 400)
        preset = b'{"speed":0.61,"preset":"route2","straight":"gyro"}'
        self.assertEqual(post(preset), 202)
        self.assertIs(self.route.steps, ROUTE_2)
        self.assertEqual(self.route.straight, "gyro")
        self.assertEqual(self.route.turning, "relative")
        self.route.state = "idle"
        self.assertEqual(post(b'{"speed":0.61,"preset":"route2","turning":"other"}'), 400)
        self.assertEqual(post(b'{"speed":0.61,"preset":"route2","turning":null}'), 400)
        self.assertEqual(post(b'{"speed":0.61,"preset":"route2","turning":"field"}'), 202)
        self.assertEqual(self.route.turning, "field")
        self.route.state = "idle"
        self.assertEqual(post(b'{"speed":0.61,"preset":"route3","straight":"encoders"}'), 202)
        self.assertIs(self.route.steps, ROUTE_3)
        self.route.state = "idle"
        self.assertEqual(post(b'{"speed":1.5,"preset":"route4","straight":"gyro"}'), 202)
        self.assertTrue(self.route.fast)
        self.assertIs(self.route.steps, ROUTE_2)
        self.route.state = "idle"
        self.assertEqual(post(b'{"speed":1.51,"preset":"route4"}'), 400)
        self.assertEqual(post(b'{"speed":2,"preset":"route3"}'), 400)
        self.assertEqual(post(b'{"speed":2,"commands":[{"drive":0.1}]}'), 400)
        approaches = {"А2": 10, "А4": 0, "Г2": 40, "Г4": 19}
        for preset, depths in (("route1", approaches), ("route4", approaches), ("route5", None),
                               ("route5", {"А2": 1}), ("route5", {**approaches, "А2": True}),
                               ("route5", {**approaches, "Г4": 41}), ("route5", {**approaches, "Г2": -1})):
            body = json.dumps({"speed": .61, "preset": preset, "approaches": depths}).encode()
            self.assertEqual(post(body), 400)
        for preset in ("route3", "route5"):
            body = json.dumps({"speed": .61, "preset": preset, "approaches": approaches}).encode()
            self.assertEqual(post(body), 202)
            expected = [.40, .19, .10] if preset == "route3" else [.10, .40, .19]
            self.assertEqual([amount for action, amount, _ in self.route.steps
                              if action in ("clean_drive", "align") and amount > 0], expected)
            self.route.state = "idle"

        self.assertEqual(post(valid), 202)
        self.assertEqual(len(self.route.steps), MAX_COMMANDS)
        self.assertIsNone(self.route.publisher)

    def test_http_start_accepts_slider_speed_without_emitting_any_command(self):
        route = SnowRoute()
        now = time.monotonic()
        route.esc, route.yaw = (now, 0.0, 0), (now, 0.0)
        route.report_diagnostics(now, {"independent_watchdog": "False"}, b"\x01")
        route.progress = 12.0
        route.index = 4
        server = create_http(route, ("127.0.0.1", 0))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            conn = HTTPConnection(*server.server_address, timeout=1)
            try:
                conn.request("POST","/start",b'{"speed":0.61}',{"Content-Type":"application/json"})
                response = conn.getresponse()
                self.assertEqual(response.status,202)
                self.assertEqual(json.loads(response.read())["state"],"starting")
                self.assertEqual(route.speed_limit,.61)
                self.assertEqual((route.index, route.progress), (0, 0.0))
                self.assertIsNone(route.publisher)
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
