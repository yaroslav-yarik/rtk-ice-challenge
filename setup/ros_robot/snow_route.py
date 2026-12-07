#!/usr/bin/env python3
"""Onboard execution of the snow field route. The web desk sends one start request."""

import json
import logging
import math
import signal
import subprocess
import threading
import time
import uuid
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Empty, Full, Queue

from route_inspection import RouteInspection, plate_alignment_frame
from route_speech import inspection_text, synthesize_wav


QUARTER = math.pi / 2
APPROACH_A, APPROACH_G = .30, .25
ROUTE = (
    ("drive", .8, "Б1"), ("turn", QUARTER, "к Б3"), ("drive", 1.6, "через Б2 в Б3"),
    ("turn", QUARTER, "к А3"), ("drive", .8, "в центр А3"), ("turn", QUARTER, "к А2"),
    ("drive", APPROACH_A, "к А2"), ("inspect", 2, "А2"), ("drive", -APPROACH_A, "в центр А3"),
    ("turn", math.pi, "к А4"), ("drive", APPROACH_A, "к А4"), ("inspect", 2, "А4"),
    ("drive", -APPROACH_A, "в центр А3"), ("turn", QUARTER, "к ряду А"),
    ("drive", -2.4, "по третьему столбцу в Г3"), ("turn", -QUARTER, "к Г4"),
    ("drive", APPROACH_G, "к Г4"), ("inspect", 2, "Г4"), ("drive", -APPROACH_G, "в центр Г3"),
    ("turn", math.pi, "к Г2"), ("drive", APPROACH_G, "к Г2"), ("inspect", 2, "Г2"),
    ("drive", -APPROACH_G, "в центр Г3"),
    ("turn", -QUARTER, "к Б3"), ("drive", 1.6, "в Б3"), ("turn", QUARTER, "к Б1"),
    ("drive", 1.6, "в Б1"), ("turn", -QUARTER, "к финишу А1"), ("drive", .8, "на финиш А1"),
)
DIAGONAL_YAW = math.atan2(1.6, 2.4)
ROUTE_2 = ROUTE[:5] + (
    ("aim", 0, "left"), ("inspect", 2, "А2"),
    ("aim", 0, "right"), ("inspect", 2, "А4"),
    ("aim", 0, "center"), ("aim", 0, "down"), ("aim", 0, "follow"),
    ("drive", -2.4, "по третьему столбцу в Г3"),
    ("aim", 0, "left"), ("inspect", 2, "Г2"),
    ("aim", 0, "right"), ("inspect", 2, "Г4"),
    ("aim", 0, "center"), ("aim", 0, "down"), ("aim", 0, "follow"),
    ("turn_esc", DIAGONAL_YAW, "по диагонали к А1"),
    ("drive", math.hypot(1.6, 2.4), "на финиш А1"),
)


CLEAN_APPROACH = .30
PLATE_CENTER, PLATE_CENTER_TOLERANCE = .36, .045
PLATE_WIDTH, PLATE_HEIGHT = .136, .245
ROUTE5_BACK_LIMIT = .10
CLEAN_CELLS = ("А2", "А4", "Г2", "Г4")
DEFAULT_APPROACHES = dict.fromkeys(CLEAN_CELLS, CLEAN_APPROACH)


def clean_cell(cell, corridor, angle, depth):
    leave = (("clean_drive", -depth, f"в центр {corridor}"),) if depth else ()
    return (
        ("turn", angle, f"к {cell}"),
        ("align", depth, cell),
        ("inspect", 2, cell),
        *(("strafe", offset, cell) for offset in (.25, -.50, .50, -.50, .25)),
        *leave,
    )


FINISH_FROM_B1 = (("turn", -QUARTER, "к финишу А1"), ("drive", .8, "на финиш А1"))


def route3(approaches):
    return ROUTE[:5] + (
        ("drive", -2.4, "по третьему столбцу в Г3"),
        *clean_cell("Г2", "Г3", QUARTER, approaches["Г2"]),
        *clean_cell("Г4", "Г3", -math.pi, approaches["Г4"]),
        ("turn", QUARTER, "к ряду А"),
        ("drive", 2.4, "по третьему столбцу в А3"),
        *clean_cell("А2", "А3", QUARTER, approaches["А2"]),
        *clean_cell("А4", "А3", math.pi, approaches["А4"]),
        ("turn", -QUARTER, "к Б3"),
        ("drive", .8, "в Б3"),
        ("turn", -QUARTER, "к Б1"),
        ("drive", 1.6, "в Б1"),
        *FINISH_FROM_B1,
    )


def route5_cell(cell, corridor, angle, depth):
    cleaning_depth = min(.40, depth + .07) if depth else 0
    return (
        ("turn", angle, f"к {cell}"),
        ("inspect_far", 1.6, cell),
        ("read_align", depth, cell),
        ("inspect", 2, cell),
        ("align", cleaning_depth, cell),
        *(("strafe", offset, cell) for offset in (.25, -.50, .50, -.50, .25)),
        *((("clean_drive", -cleaning_depth, f"в центр {corridor}"),) if cleaning_depth else ()),
    )


def route5(approaches):
    return ROUTE[:3] + (
        ("inspect_animals", 1.6, "А4"),
        *ROUTE[3:5],
        *route5_cell("А2", "А3", QUARTER, approaches["А2"]),
        *route5_cell("А4", "А3", math.pi, approaches["А4"]),
        ("turn", QUARTER, "к ряду А"),
        ("drive", -2.4, "по третьему столбцу в Г3"),
        *route5_cell("Г2", "Г3", QUARTER, approaches["Г2"]),
        *route5_cell("Г4", "Г3", -math.pi, approaches["Г4"]),
        ("turn", QUARTER, "к Б3"),
        ("drive", 1.6, "в Б3"),
        ("turn", QUARTER, "к Б1"),
        ("drive", 1.6, "в Б1"),
        *FINISH_FROM_B1,
    )


CLEAN_PRESETS = {"route3": route3, "route5": route5}
ROUTE_3 = route3(DEFAULT_APPROACHES)
ROUTE_5 = route5(DEFAULT_APPROACHES)
PRESETS = {"route1": ROUTE, "route2": ROUTE_2, "route3": ROUTE_3, "route4": ROUTE_2, "route5": ROUTE_5}
STRAIGHT_MODES = ("encoders", "gyro")
TURNING_MODES = ("relative", "field")
WHEEL_RADIUS, WHEEL_TURN_ARM = .05, .20
SPEED_MIN, SPEED_MAX = .10, 1.50
FAST_SPEED_MAX, FAST_ACCELERATION = 1.50, .90
SWEEP_SPEED_MAX = .35
MAX_COMMANDS, MAX_REQUEST_BYTES = 64, 4096
MAX_DRIVE, MAX_TURN = 2.4, 180
TURN_SPEED_MIN, TURN_SPEED_MAX = .22, .95
DISTANCE_TOLERANCE, TURN_TOLERANCE = .10, math.radians(4)
INSPECTION_VIEW_S = 1.8
INSPECTION_ACTIONS = {"inspect", "inspect_far", "inspect_animals"}
INSPECTION_INDEX = {target:index for index,target in enumerate(("А2","А4","Г4","Г2"), 1)}
TELEOP = "/teleop/cmd_vel"
ACTIVE = {"starting", "moving", "aiming", "inspecting", "waiting", "paused", "stopping"}
START_WAITING = "Старт из А1 носом к Б1 · Pi ждёт свежую телеметрию"
START_STOPPING = "Старт из А1 носом к Б1 · Pi ждёт остановку"
WATCHDOG_FAULT = "Сработала аппаратная защита привода"
GAUGE_COLORS = {"красный":"ff0000", "зелёный":"00ff00", "между красным и зелёным":"ffa000"}
LOG = logging.getLogger("rtk-snow-route")


def command_steps(commands):
    if not isinstance(commands, list) or not 1 <= len(commands) <= MAX_COMMANDS:
        raise ValueError(f"В маршруте должно быть от 1 до {MAX_COMMANDS} команд")
    steps = []
    for index, command in enumerate(commands, 1):
        if not isinstance(command, dict) or len(command) != 1:
            raise ValueError(f"Команда {index}: укажи ровно одно действие")
        action, value = next(iter(command.items()))
        if action == "inspect":
            if not isinstance(value, str) or value not in INSPECTION_INDEX:
                raise ValueError(f"Команда {index}: осмотр возможен в А2, А4, Г4 или Г2")
            steps.append((action, 2, value))
            continue
        limits = {"drive": (.05, MAX_DRIVE, "м"), "turn": (5, MAX_TURN, "°")}.get(action)
        if limits is None:
            raise ValueError(f"Команда {index}: неизвестное действие")
        minimum, maximum, unit = limits
        if type(value) not in (int, float) or not minimum <= abs(value) <= maximum:
            raise ValueError(f"Команда {index}: модуль {action} от {minimum:g} до {maximum:g} {unit}")
        steps.append((action, math.radians(value) if action == "turn" else float(value), f"команда {index}"))
    return tuple(steps)


def wrapped_angle(value):
    return math.remainder(value, math.tau)


def field_turn_delta(planned_heading, measured_heading, amount):
    correction = wrapped_angle(planned_heading - measured_heading)
    adjusted = amount + correction
    # Near a planned U-turn retain its side, otherwise avoid a full rotation after a large displacement.
    if abs(amount) == math.pi and abs(correction) <= math.pi / 4:
        return adjusted
    return wrapped_angle(adjusted)


def send_gauge_light(rgb):
    connection = HTTPConnection("127.0.0.1", 8882, timeout=.8)
    try:
        connection.request("POST", "/led", rgb.encode("ascii"), {"Content-Type": "text/plain"})
        if connection.getresponse().status != 200:
            LOG.warning("Подсветка манометра недоступна")
    except (OSError, HTTPException):
        LOG.warning("Подсветка манометра недоступна")
    finally:
        connection.close()


def wheel_feedback(rpm, now):
    a, b, c, d = rpm
    scale = math.tau * WHEEL_RADIUS / 240
    forward = (a - b - c + d) * scale
    yaw_rate = (a + b + c + d) * scale / WHEEL_TURN_ARM
    lateral = (a + b - c - d) * scale
    return now, forward, max(map(abs, rpm)), yaw_rate, lateral


class HeadingHold:
    """Hold the starting heading of a straight segment with bounded PI-D correction."""

    def __init__(self, mode, sample, target=None):
        self.mode = mode
        self.angle = sample[1] if mode == "gyro" else 0.0
        self.start = self.angle if target is None else target
        self.previous = sample
        self.integral = self.rate = 0.0

    def update(self, sample):
        dt = sample[0] - self.previous[0]
        if dt > 0:
            previous_angle = self.angle
            if self.mode == "gyro":
                self.angle = sample[1]
            elif dt < .36:
                self.angle += (sample[1] + self.previous[1]) * dt / 2
            error = wrapped_angle(self.start - self.angle)
            if dt < .36:
                self.integral = max(-.35, min(.35, self.integral + error * dt))
                self.rate = wrapped_angle(self.angle - previous_angle) / dt
            else:
                self.rate = 0.0
            self.previous = sample
        error = wrapped_angle(self.start - self.angle)
        return max(-.35, min(.35, 1.7 * error + .25 * self.integral - .07 * self.rate))


def camera_result(pending):
    if pending is None:
        return {}
    try:
        reply = pending.result()
        if reply.success:
            result = json.loads(reply.message)
            if isinstance(result, dict):
                return result
    except Exception:
        LOG.warning("Подвес не ответил")
    return {}


class GimbalAim:
    """Reach a side angle through the installed driver's bounded step services."""

    SIDE_ANGLES = {"left": -90, "right": 90}

    def __init__(self, name, now):
        self.numeric = isinstance(name, int)
        self.target = name if self.numeric else self.SIDE_ANGLES.get(name)
        self.command = "status" if self.target is not None else name
        self.deadline = now + (10.0 if self.numeric else 20.0 if self.target is not None else 8.5)
        self.available_until = now + 1.0
        self.retry_at = now
        self.pending = self.move_id = None
        self.relative_steps = self.numeric
        self.connected = False
        self.legacy = False

    def choose_side_step(self, view):
        if view.get("state") == "moving":
            return None
        if "angle" not in view:
            if self.numeric:
                self.legacy = view.get("state") in ("idle", "done")
                return False
            # The first camera service release moved directly to ±90°.
            self.command = "left" if self.target < 0 else "right"
        else:
            self.relative_steps = True
            if view.get("mode") != "hold":
                self.command = "hold"
            else:
                angle = view["angle"]
                if not isinstance(angle, list) or not angle or type(angle[0]) not in (int, float):
                    return None
                if not -180 <= angle[0] <= 180:
                    return None
                error = self.target - angle[0]
                # Intermediate targets can only be reached to half of the 15° driver step.
                if abs(error) <= (7.5 if self.numeric and abs(self.target) != 90 else 4):
                    return True
                self.command = "left" if error < 0 else "right"
        return None

    def update(self, now, request):
        if self.move_id is None and (now >= self.deadline or (not self.connected and now >= self.available_until)):
            return False
        if self.pending is not None:
            if not self.pending.done():
                if now < self.deadline:
                    return None
                self.pending.cancel()
                self.pending = None
                self.deadline = now + 2.0
                return None
            result = camera_result(self.pending)
            self.pending = None
            if self.command != "status" and result.get("id") is not None:
                self.move_id = result["id"]
                self.command = "status"
            if self.move_id is not None:
                if result.get("id") == self.move_id and result.get("state") == "error":
                    return False
                if result.get("id") == self.move_id and result.get("state") == "done":
                    self.move_id = None
                    self.deadline = max(self.deadline, now + 2.0)
                    if not self.relative_steps:
                        return True
                    self.retry_at = max(self.retry_at, now + .25)
            elif self.target is not None:
                # A rejected relative command may just mean that another action is completing.
                self.command = "status"
                choice = self.choose_side_step(result) if result else None
                if choice is not None:
                    return choice
        if now >= self.retry_at:
            self.pending = request(self.command)
            self.connected = self.connected or self.pending is not None
            self.retry_at = now + .15
        return None


class InspectionSweep:
    """Visit three bounded angles without accepting frames while the camera moves."""

    def __init__(self, base, now, legacy_dwell, original_ok, quick=False):
        self.quick = quick
        if base:
            # Side views fit from 60° to 90° without asking the driver to exceed its limit.
            sign = 1 if base > 0 else -1
            self.views = [base, sign * 75, sign * 60]
        else:
            self.views = [0, -15, 15, 0, 'follow']
        self.index = 0
        self.aim = GimbalAim(self.views[0], now)
        self.legacy_dwell = legacy_dwell
        self.original_ok = original_ok
        self.opened = self.read_until = None
        self.read_count = 0

    def update(self, now, request):
        if self.quick:
            if not self.original_ok:
                return True
            if self.opened is None:
                self.opened, self.read_until = now, now + self.legacy_dwell
                self.read_count = 1
            return now >= self.read_until
        if self.read_until is not None:
            if now < self.read_until:
                return False
            self.read_until = None
        else:
            aimed = self.aim.update(now, request)
            if aimed is None:
                return False
            restore = len(self.views) == 5 and self.index >= 3
            if restore and not aimed:
                LOG.warning("Подвес не подтвердил возврат в центр или режим следования после осмотра")
            legacy = not self.index and self.aim.legacy and self.original_ok
            if (aimed or legacy) and not restore:
                if legacy:
                    self.views = self.views[:1]
                self.opened = now
                self.read_until = now + (self.legacy_dwell if legacy else INSPECTION_VIEW_S)
                self.read_count += 1
                return False
        self.index += 1
        if self.index == len(self.views):
            return True
        self.aim = GimbalAim(self.views[self.index], now)
        return False


class GimbalStartup:
    """Prepare a repeatable camera position while the chassis is stationary."""

    def __init__(self, center_then_down=False):
        self.views = (("center", "down", "follow") if center_then_down
                      else ("hold", "center", "down", "follow"))
        self.index = 0
        self.aim = None
        self.retry_at = 0.0

    def update(self, now, request):
        if self.index == len(self.views):
            return True
        if now < self.retry_at:
            return False
        if self.aim is None:
            self.aim = GimbalAim(self.views[self.index], now)
        result = self.aim.update(now, request)
        if result is not None:
            self.aim = None
            if result:
                if self.views[self.index] == "down":
                    self.retry_at = now + .25  # The angle topic updates at 10 Hz.
                self.index += 1
            else:
                self.retry_at = now + .5
        return self.index == len(self.views)


class SnowRoute:
    def __init__(self, show_gauge=None, queue_speech=None):
        self.show_gauge = show_gauge
        self.queue_speech = queue_speech
        self.speech = False
        self.lock = threading.Lock()
        self.state, self.message = "idle", "Маршрут на Pi готов к запуску"
        self.esc = self.yaw = self.diagnostics = None
        self.publisher = None
        self.index = 0
        self.run_id = None
        self.steps = ROUTE
        self.custom = False
        self.straight = None
        self.inspections = RouteInspection()
        self.inspection_sweep = None

    def status(self):
        inspection = None
        if self.state == "inspecting":
            target = self.steps[self.index][2]
            inspection = {"target":target, "index":INSPECTION_INDEX[target]}
        return {"state": self.state, "message": self.message, "step": self.index + 1
                if self.state in ACTIVE and self.index < len(self.steps) else None,
                "run_id":self.run_id, "inspection":inspection, "inspections":self.inspections.snapshot()}

    def set_state(self, state, message):
        if self.state == "inspecting" and state != "inspecting":
            self.inspections.finish()
        if (state, message) != (self.state, self.message):
            LOG.info("%s: %s", state, message)
        self.state, self.message = state, message

    def report_diagnostics(self, received, values, level):
        if isinstance(level, (bytes, bytearray)) and len(level) == 1:
            level = level[0]
        if isinstance(level, int) and 0 <= level <= 255:
            self.diagnostics = received, values, level

    def watchdog_tripped(self, now):
        return (self.diagnostics is not None and now - self.diagnostics[0] < .65
                and self.diagnostics[1].get("independent_watchdog") == "True")

    def healthy(self, now):
        return (self.diagnostics is not None and now - self.diagnostics[0] < .65
                and self.diagnostics[1].get("independent_watchdog") == "False"
                and self.diagnostics[2] < 2)

    def stop_verified(self):
        values = self.diagnostics[1] if self.diagnostics else {}
        return values.get("stop_verified") == "True"

    def stopped(self):
        return self.stop_verified() and self.diagnostics[1].get("armed") == "False"

    def feedback(self, now, needs_yaw=True):
        return (self.healthy(now) and self.esc is not None and now - self.esc[0] < .30
                and (not needs_yaw or (self.yaw is not None and now - self.yaw[0] < .30)))

    def start(self, speed, now, steps=None, preset=None, straight=None, approaches=None, turning="relative", speech=False):
        fast = preset == "route4" and steps is None
        maximum = FAST_SPEED_MAX if fast else SPEED_MAX
        if type(speed) not in (int, float) or not SPEED_MIN <= speed <= maximum:
            maximum_text = f"{maximum:.2f}".replace(".", ",")
            return 400, {"state": "error", "message": f"Укажи скорость маршрута от 0,10 до {maximum_text} м/с"}
        if type(speech) is not bool:
            return 400, {"state": "error", "message": "Укажи, нужна ли озвучка осмотра"}
        if turning not in TURNING_MODES:
            return 400, {"state": "error", "message": "Укажи поворот на угол или до курса поля"}
        if self.state in ACTIVE:
            return 409, self.status()
        plan = steps if steps is not None else PRESETS.get(preset, ROUTE)
        if approaches is not None:
            if preset not in CLEAN_PRESETS or steps is not None:
                return 400, {"state": "error", "message": "Глубина задаётся для маршрутов 3 и 5"}
            if (not isinstance(approaches, dict) or approaches.keys() != DEFAULT_APPROACHES.keys()
                    or any(type(cm) is not int or not 0 <= cm <= 40 for cm in approaches.values())):
                return 400, {"state": "error", "message": "Укажи глубину А2, А4, Г2 и Г4 целыми числами от 0 до 40 см"}
            plan = CLEAN_PRESETS[preset]({cell:cm / 100 for cell, cm in approaches.items()})
        if self.watchdog_tripped(now):
            self.set_state("error", WATCHDOG_FAULT)
            return 409, self.status()
        self.speed_limit, self.fast = speed, fast
        self.custom = steps is not None
        self.route5_alignment = preset == "route5" and not self.custom
        self.camera_startup = GimbalStartup(center_then_down=self.route5_alignment)
        self.straight = straight
        self.turning = turning
        self.speech = speech and not self.route5_alignment
        self.field_zero = self.field_turn = None
        self.steps = plan
        self.aim = self.heading_hold = self.inspection_sweep = None
        self.plate_frame = None
        self.plate_votes = 0
        self.aligned_travel = None
        self.read_travel = 0.0
        self.read_gauge_width = None
        self.last_aim_ok = False
        self.gauge_cleared_step = None
        self.skipped_inspections = []
        self.skipped_cleaning = []
        self.index, self.progress = 0, 0.0
        self.planned_yaw = self.yaw_error = 0.0
        self.distance_error = [0.0, 0.0]
        self.run_id = uuid.uuid4().hex
        self.inspections.start_run()
        self.since = self.last_tick = now
        self.ready_since = None
        self.stop_requested = False
        LOG.info("Start requested with speed limit %.2f m/s", speed)
        self.set_state("starting", START_STOPPING if self.feedback(now) else START_WAITING)
        return 202, self.status()

    def stop(self, now, ending="stopped", message="Маршрут остановлен"):
        if ending == "stopped":
            self.speech = False
        if self.state not in ACTIVE:
            return
        if self.state == "stopping" and ending == "stopped":
            return
        if self.state == "starting" and self.publisher is None and ending == "stopped":
            self.set_state("stopped", "Запуск маршрута отменён · команды движения не отправлялись")
            return
        self.ending = ending, message
        self.since = now
        self.stop_requested = False
        self.set_state("stopping", "Pi останавливает шасси")

    def speech_is_current(self, run_id):
        return (self.run_id == run_id and self.speech and self.state not in {"stopped", "error"}
                and (self.state != "stopping" or self.ending[0] == "completed"))

    def track(self, sample, angular_position, direction):
        previous = self.previous
        dt = sample[0] - previous[0]
        if dt <= 0:
            return
        if angular_position:
            self.progress += direction * wrapped_angle(sample[1] - previous[1])
        elif dt < .36:
            self.progress += direction * (sample[1] + previous[1]) * dt / 2
        self.previous = sample

    def next_step(self, now):
        self.field_turn = None
        self.index += 1
        if self.index == len(self.steps):
            message = "Маршрут по командам завершён" if self.custom else "Маршрут завершён · финиш А1"
            if self.skipped_inspections:
                message += " · камера не навелась на " + ", ".join(self.skipped_inspections)
            if self.skipped_cleaning:
                message += " · уборка пропущена: " + ", ".join(self.skipped_cleaning)
            self.stop(now, "completed", message)
        else:
            self.progress = 0.0
            self.stop_requested = False
            self.since = now
            self.set_state("starting", "Остановка перед следующим шагом")

    def translation_axis(self, action):
        heading = self.planned_yaw + (QUARTER if action == "strafe" else 0)
        return math.cos(heading), math.sin(heading)

    def corrected_motion(self, action, amount):
        if action in ("turn", "turn_esc"):
            correction, limit = self.yaw_error, math.radians(MAX_TURN)
        elif action in ("drive", "clean_drive", "strafe"):
            axis = self.translation_axis(action)
            correction = sum(delta * component for delta, component in zip(self.distance_error, axis))
            limit = MAX_DRIVE
        else:
            return amount
        if action == "clean_drive":
            if amount > 0:
                return max(amount / 2, min(amount, amount + correction))
            return min(amount / 2, amount + correction)
        if not self.custom:
            return amount + correction
        # A previous miss may adjust a short move, but must never reverse its direction.
        magnitude = abs(amount)
        return math.copysign(min(limit, max(magnitude / 2, magnitude + math.copysign(1, amount) * correction)), amount)

    def finish_motion(self, action, amount, direction, now):
        error = amount - direction * self.progress
        if action in ("turn", "turn_esc"):
            self.planned_yaw += amount
            self.yaw_error = min(TURN_TOLERANCE, max(-TURN_TOLERANCE, self.yaw_error + error))
        else:
            axis = self.translation_axis(action)
            self.distance_error = [
                min(DISTANCE_TOLERANCE, max(-DISTANCE_TOLERANCE, delta + error * component))
                for delta,component in zip(self.distance_error, axis)
            ]
        self.next_step(now)

    def camera_stationary(self, now):
        return self.feedback(now, needs_yaw=False) and self.esc[2] <= 8

    def wait_for_camera_stop(self, now, io):
        if self.watchdog_tripped(now):
            self.stop(now, "error", WATCHDOG_FAULT)
            return False
        if not self.camera_stationary(now):
            if not self.camera_stop_waiting:
                self.camera_stop_waiting = True
                self.camera_pause_since = now
                self.camera_resume_message = self.message
                self.set_state(self.state, "Пауза · жду остановки шасси для камеры")
            self.ready_since = None
            return False
        if not self.camera_stop_waiting:
            return True
        if self.ready_since is None:
            self.ready_since = now
        if now - self.ready_since < .35:
            return False
        self.camera_stop_waiting = False
        self.ready_since = None
        self.set_state(self.state, self.camera_resume_message)
        aim = self.inspection_sweep.aim if self.steps[self.index][0] in INSPECTION_ACTIONS else self.aim
        pause = now - self.camera_pause_since
        aim.deadline += pause
        aim.available_until += pause
        if self.state == "inspecting" and self.inspection_sweep.read_until is not None:
            self.inspection_sweep.opened = now
            self.inspection_sweep.read_until = now + INSPECTION_VIEW_S
            self.inspections.begin(self.steps[self.index][2], INSPECTION_INDEX[self.steps[self.index][2]], now)
        return True

    @staticmethod
    def plate_range_error(width, height, scale=1.0, gauge=None, reference_gauge=None):
        if gauge and reference_gauge and scale > 1:
            width_scale = height_scale = gauge / (reference_gauge * scale)
        else:
            width_scale, height_scale = width / (PLATE_WIDTH * scale), height / (PLATE_HEIGHT * scale)
        if max(width_scale, height_scale) > 1.14:
            return 1.14 - max(width_scale, height_scale)
        return max(0.0, .98 - min(width_scale, height_scale))

    def observe_inspection(self, message_data, now, wall_ns=None):
        if self.state not in ("moving", "inspecting"):
            return
        action = self.steps[self.index][0]
        if self.state == "moving" and action in ("align", "read_align"):
            plate = plate_alignment_frame(message_data, wall_ns)
            if plate is not None and (self.plate_frame is None or plate[0] > self.plate_frame[1][0]):
                _, center, width, height, gauge = plate
                scale = 1.23 if self.route5_alignment and action == "align" else 1.0
                distance_ok = (self.plate_range_error(width, height, scale, gauge, self.read_gauge_width) == 0
                               if self.route5_alignment
                               else width >= PLATE_WIDTH and height >= PLATE_HEIGHT)
                match = abs(PLATE_CENTER - center) <= PLATE_CENTER_TOLERANCE and distance_ok
                previous_is_fresh = self.plate_frame is not None and now - self.plate_frame[0] <= .65
                self.plate_votes = (self.plate_votes + 1 if previous_is_fresh else 1) if match else 0
                self.plate_frame = now, plate
        sweep = self.inspection_sweep
        if (self.state == "inspecting" and sweep is not None and sweep.read_until is not None
                and now < sweep.read_until and not self.camera_stop_waiting and self.camera_stationary(now)):
            self.inspections.observe(message_data, now, wall_ns, left_wolf_only=action == "inspect_animals")

    def tick(self, now, io):
        if self.state not in ACTIVE:
            return
        if self.state == "starting" and self.publisher is None:
            if self.watchdog_tripped(now):
                self.set_state("error", WATCHDOG_FAULT)
                return
            if io.publishers() != 0:
                self.ready_since = None
                if now - self.since > 3:
                    self.set_state("error", "Другой пульт удерживает ручное управление")
                return
            if not self.feedback(now):
                self.ready_since = None
                self.set_state("starting", START_WAITING)
                return
            if not self.stop_verified() or self.esc[2] > 8:
                self.set_state("starting", START_STOPPING)
                self.ready_since = None
                return
            if not self.stopped():
                self.ready_since = None
                if not self.stop_requested:
                    self.stop_requested = io.request_stop()
                return
            if self.ready_since is None:
                self.ready_since = now
            if now - self.ready_since >= .35:
                self.set_state("starting", "Подготовка камеры · центр, вниз, следование")
                if not self.camera_startup.update(now, io.request_camera):
                    return
                if self.turning == "field":
                    self.field_zero = self.yaw[1]
                self.publisher = io.create_publisher()
                self.ready_since = None
                self.since = now
                self.set_state("starting", "Pi открывает канал управления")
            return
        connected = self.publisher is not None and io.publishers() == 1
        if self.state == "stopping":
            if connected:
                io.send(self.publisher)
                if not self.stop_requested and not self.stopped():
                    self.stop_requested = io.request_stop()
            verified = self.healthy(now) and self.stopped()
            if (verified and now - self.since >= .30) or now - self.since > 1.5 or self.publisher is None:
                if self.publisher is not None:
                    io.release(self.publisher)
                    self.publisher = None
                self.set_state(*(self.ending if verified else ("error", "Команды прекращены, остановка не подтверждена")))
            return
        if not connected or not io.has_driver():
            if self.state == "starting" and now - self.since < 2:
                return
            self.stop(now, "error", "Потерян канал управления шасси или появился второй издатель")
            return

        interval = now - self.last_tick
        self.last_tick = now
        if self.state == "moving" and interval > .15:
            io.send(self.publisher)
            self.resume_step = True
            self.stop_requested = False
            self.ready_since = None
            self.set_state("paused", "Пауза · жду устойчивого цикла Pi")
            return
        action, amount, destination = self.steps[self.index]
        reading_distance = action == "read_align"
        aligning = action in ("align", "read_align")
        if self.route5_alignment and action == "align":
            amount = max(0.0, amount - self.read_travel)
        four_way = aligning and self.route5_alignment
        aligned_retreat = action == "clean_drive" and amount < 0 and self.aligned_travel is not None
        if aligned_retreat:
            amount = -self.aligned_travel
        translating = action in ("drive", "clean_drive", "strafe", "align", "read_align")
        turn = action in ("turn", "turn_esc")
        field_turn = turn and self.turning == "field"
        needs_yaw = (action == "turn" or field_turn or (translating and self.straight != "encoders")
                     or self.straight is None)
        if self.state not in {"aiming", "inspecting"} and not self.feedback(now, needs_yaw):
            io.send(self.publisher)
            if self.watchdog_tripped(now):
                self.stop(now, "error", WATCHDOG_FAULT)
                return
            if self.state != "paused":
                self.resume_step = self.state == "moving"
                self.stop_requested = False
                self.set_state("paused", "Пауза · жду энкодеры и курс DJI")
            self.ready_since = None
            return

        gyro_turn = action == "turn" or field_turn
        if field_turn:
            corrected = self.field_turn
            if corrected is None:
                corrected = field_turn_delta(self.field_zero + self.planned_yaw, self.yaw[1], amount)
        else:
            corrected = amount if aligned_retreat else self.corrected_motion(action, amount)
        target, direction = abs(corrected), math.copysign(1, corrected)
        wheel_angle = self.esc[0], self.esc[3]
        if turn:
            sample = self.yaw if gyro_turn else wheel_angle
        else:
            sample = self.esc[0], self.esc[4 if action == "strafe" else 1]
        heading_sample = self.yaw if self.straight == "gyro" else wheel_angle
        if self.state in {"starting", "paused"}:
            io.send(self.publisher)
            if self.state == "paused" and self.resume_step:
                self.track(sample, gyro_turn, direction)
            if not self.stopped() or self.esc[2] > 8:
                self.ready_since = None
                if self.stop_verified() and not self.stopped() and not self.stop_requested:
                    self.stop_requested = io.request_stop()
                return
            if self.ready_since is None:
                self.ready_since = now
                return
            if now - self.ready_since < .35:
                return
            self.ready_since = None
            self.since = self.advanced = now
            self.previous = sample
            self.best = self.progress
            self.seen_armed = False
            self.speed = min(self.speed_limit, .12)
            if field_turn:
                self.field_turn = corrected
            if translating and self.straight and not (self.state == "paused" and self.resume_step):
                field_heading = (self.field_zero + self.planned_yaw
                                 if self.turning == "field" and self.straight == "gyro" else None)
                self.heading_hold = HeadingHold(self.straight, heading_sample, field_heading)
            if aligning and not (self.state == "paused" and self.resume_step):
                if reading_distance:
                    self.read_travel, self.read_gauge_width = 0.0, None
                self.plate_frame = None
                self.plate_votes = 0
                self.align_side = 0.0
                self.align_reverse_used = False
                self.align_motion = (self.progress, 0.0)
                self.align_at_limit = None
                self.align_previous = self.esc[0], self.esc[4]
            self.camera_stop_waiting = False
            if action == "aim":
                self.aim = GimbalAim(destination, now)
                self.set_state("aiming", "Камера наводится")
            elif action in INSPECTION_ACTIONS:
                if self.show_gauge is not None and self.gauge_cleared_step != self.index:
                    self.show_gauge("000000")
                    self.gauge_cleared_step = self.index
                previous = self.steps[self.index - 1] if self.index else None
                previous_aim = previous[2] if previous and previous[0] == "aim" else None
                base = GimbalAim.SIDE_ANGLES.get(previous_aim, 0)
                self.inspection_sweep = InspectionSweep(base, now, target,
                    previous_aim is None or self.last_aim_ok, quick=action != "inspect")
                self.set_state("aiming", f"Осмотр {destination} · наведение камеры")
            elif action == "wait":
                self.set_state("waiting", f"Пауза {target:g} с · {destination}")
            elif turn:
                side = "налево" if direction > 0 else "направо"
                self.set_state("moving", f"Поворот {side} на {math.degrees(target):g}° {destination}")
            elif aligning:
                self.set_state("moving", f"{destination} · подъезд для " + ("считывания" if reading_distance else "уборки"))
            elif action == "strafe":
                side = "влево" if direction > 0 else "вправо"
                self.set_state("moving", f"Чистка {destination} · {side} {target:g} м")
            else:
                way = "Вперёд" if direction > 0 else "Назад"
                self.set_state("moving", f"{way} {target:g} м · {destination}")
            return

        if action in INSPECTION_ACTIONS:
            io.send(self.publisher)
            sweep = self.inspection_sweep
            if not self.wait_for_camera_stop(now, io):
                return
            previous_view = sweep.opened
            done = sweep.update(now, io.request_camera)
            if sweep.opened != previous_view:
                self.inspections.begin(destination, INSPECTION_INDEX[destination], sweep.opened)
                label = {"inspect_far":"издалека", "inspect_animals":"волк в левой части кадра из Б3"}.get(action)
                self.set_state("inspecting", f"Осмотр {destination} · {label or format(sweep.views[sweep.index], '+g') + '°'}")
            if done:
                if not sweep.read_count and action == "inspect":
                    LOG.warning("Камера не навелась на %s", destination)
                    self.skipped_inspections.append(destination)
                reading = self.inspections.finish() or {}
                if self.show_gauge is not None and action == "inspect":
                    self.show_gauge(GAUGE_COLORS.get(reading.get("gauge"), "000000"))
                if self.speech and self.queue_speech is not None:
                    self.queue_speech(self.run_id, {"target": destination, **reading})
                if destination in self.skipped_cleaning:
                    while self.index + 1 < len(self.steps) and self.steps[self.index + 1][0] == "strafe":
                        self.index += 1
                self.next_step(now)
            return

        if self.state == "aiming":
            io.send(self.publisher)
            if not self.wait_for_camera_stop(now, io):
                return
            aimed = self.aim.update(now, io.request_camera)
            if aimed is None:
                return
            self.last_aim_ok = aimed
            if not aimed:
                LOG.warning("Камера не подтвердила положение %s", destination)
            self.next_step(now)
            return

        if self.state == "waiting":
            io.send(self.publisher)
            if not self.stopped() or self.esc[2] > 8:
                self.since = now
            elif now - self.since >= target:
                self.next_step(now)
            return

        armed = self.diagnostics[1].get("armed") == "True"
        if self.seen_armed and not armed:
            self.stop(now, "stopped", "Драйвер остановил шасси")
            io.send(self.publisher)
            return
        self.seen_armed = self.seen_armed or armed
        self.track(sample, gyro_turn, direction)
        opposite_limit = -.08 if turn else -.045
        if four_way and self.align_reverse_used:
            opposite_limit = -min(target, ROUTE5_BACK_LIMIT) - .025
        if self.progress < opposite_limit:
            self.stop(now, "error", "Датчики показывают встречное движение")
            io.send(self.publisher)
            return
        if self.progress > self.best + (.025 if turn else .012):
            self.best, self.advanced = self.progress, now
        stalled = now - self.advanced
        no_progress = stalled > (2.85 if turn else 3.6)
        timed_out = now - self.since > target / (.19 if turn else .075) + 4
        remaining = target - self.progress
        lateral = 0.0
        visual_range = False
        centered = False
        if aligning:
            approach_speed = .10
            range_error = 1.0
            side = self.esc[0], self.esc[4]
            dt = side[0] - self.align_previous[0]
            if 0 < dt < .36:
                self.align_side += (side[1] + self.align_previous[1]) * dt / 2
            self.align_previous = side
            if four_way and math.hypot(self.progress - self.align_motion[0], self.align_side - self.align_motion[1]) >= .012:
                self.align_motion, self.advanced = (self.progress, self.align_side), now
                no_progress = False
            plate_age = now - self.plate_frame[0] if self.plate_frame else math.inf
            if plate_age <= .65:
                self.set_state("moving", f"{destination} · выравнивание по табличке")
                _, center, width, height, gauge = self.plate_frame[1]
                # The reference tab is left of the pipe center when the broom faces it.
                offset = PLATE_CENTER - center
                centered = abs(offset) <= PLATE_CENTER_TOLERANCE
                if four_way:
                    scale = 1.0 if reading_distance else 1.23
                    range_error = self.plate_range_error(width, height, scale, gauge, self.read_gauge_width)
                    visual_range = range_error == 0
                else:
                    visual_range = width >= PLATE_WIDTH and height >= PLATE_HEIGHT
                scale = min(width / PLATE_WIDTH, height / PLATE_HEIGHT)
                approach_speed = min(.10, max(.035, .25 * (1.0 - scale)))
                if self.route5_alignment and range_error > 0:
                    approach_speed = min(.10, max(.055, .25 * range_error))
                if not centered and abs(self.align_side + math.copysign(.012, offset)) <= .065:
                    lateral = max(-.07, min(.07, 1.15 * offset))
            elif self.plate_frame is not None:
                self.set_state("moving", f"{destination} · табличка пропала, держу остановку")
            elif now - self.since >= .65:
                self.set_state("moving", f"{destination} · ищу табличку на ограниченном подъезде")
            at_limit = (remaining <= .014 and range_error >= 0) if four_way else (
                self.align_at_limit is not None or remaining <= .014 or visual_range)
            if four_way and (not at_limit or range_error < 0):
                self.align_at_limit = None
            if at_limit and self.align_at_limit is None:
                self.align_at_limit = now
            aligned = visual_range and centered and self.plate_votes >= 2
            lost = self.plate_frame is not None and plate_age > 1.25
            if aligned or lost or no_progress or timed_out or (at_limit and now - self.align_at_limit >= 1.4):
                io.send(self.publisher)
                if reading_distance:
                    self.read_travel = self.progress
                    if plate_age <= .65:
                        self.read_gauge_width = self.plate_frame[1][4]
                else:
                    self.aligned_travel = (self.read_travel + self.progress if four_way else max(0.0, self.progress))
                if not aligned and not four_way:
                    self.skipped_cleaning.append(destination)
                axis = self.translation_axis("strafe")
                self.distance_error = [
                    max(-DISTANCE_TOLERANCE, min(DISTANCE_TOLERANCE, delta - self.align_side * component))
                    for delta, component in zip(self.distance_error, axis)
                ]
                LOG.info("Подъезд %s: %.2f м, боковая поправка %.2f м, по рамке=%s",
                         destination, self.progress, self.align_side, visual_range and centered)
                self.next_step(now)
                return
        tolerance = TURN_TOLERANCE if turn else DISTANCE_TOLERANCE
        precision = .035 if turn else .014
        needed_progress = .035 if turn else .025
        if action == "strafe":
            tolerance = .035
        if action in ("clean_drive", "align"):
            tolerance = .025
        if self.custom or action in ("clean_drive", "align"):
            tolerance = min(tolerance, target / 4)
            precision = min(precision, target / 5)
            needed_progress = min(needed_progress, target / 2)
        near_target = self.progress > needed_progress and remaining <= tolerance
        precise = remaining <= precision
        if not aligning and (precise or (near_target and stalled > .85)):
            io.send(self.publisher)
            if not precise:
                LOG.info("Carry small remaining error at %s: %.3f %s", destination, remaining, "rad" if turn else "m")
            self.finish_motion(action, amount, direction, now)
            return
        if no_progress or timed_out:
            if self.route5_alignment:
                io.send(self.publisher)
                LOG.info("Шаг %s завершён с остатком %.3f; продолжаем маршрут 5", destination, remaining)
                self.finish_motion(action, amount, direction, now)
                return
            if turn:
                progress = f"поворот {math.degrees(self.progress):.0f}° из {math.degrees(target):.0f}°"
            else:
                progress = f"проезд {self.progress:.2f} м из {target:g} м"
            reason = "Нет продвижения" if no_progress else "Истекло время на шаг"
            self.stop(now, "error", f"{reason} · {destination}, {progress}")
            io.send(self.publisher)
            return
        if turn:
            yaw = min(TURN_SPEED_MAX, max(TURN_SPEED_MIN, remaining * 2.4))
            io.send(self.publisher, yaw=direction * yaw)
        else:
            dt = min(.08, interval)
            if self.fast and action == "drive":
                braking_distance = max(0.0, remaining - precision)
                braking_speed = math.sqrt(.12**2 + 2 * FAST_ACCELERATION * braking_distance)
                self.speed = min(self.speed_limit, self.speed + FAST_ACCELERATION * dt, braking_speed)
            else:
                stalled = max(0.0, stalled - .7)
                speed_limit = min(self.speed_limit, SWEEP_SPEED_MAX) if action == "strafe" else self.speed_limit
                limit = min(speed_limit, remaining / .40,
                            max(.075, remaining * 1.8 + min(.18, stalled * .10)))
                self.speed = min(limit, self.speed + dt * (.4 if stalled else .3))
            yaw = self.heading_hold.update(heading_sample) if self.straight else 0.0
            if action == "strafe":
                io.send(self.publisher, lateral=direction * self.speed, yaw=yaw)
            elif aligning:
                # Give the first fresh recognition frame a chance before advancing.
                await_frame = (self.plate_frame is None and now - self.since < .65) or (
                    self.plate_frame is not None and plate_age > .65)
                advancing = not (at_limit or await_frame)
                linear = min(approach_speed, self.speed) if advancing else 0.0
                if four_way and plate_age <= .65:
                    if range_error < 0:
                        room = max(0.0, self.progress + min(target, ROUTE5_BACK_LIMIT))
                        linear = -min(self.speed_limit, .07, max(0.0, (room - .01) / .4))
                        self.align_reverse_used |= linear < 0
                    elif range_error == 0:
                        linear = 0.0
                io.send(self.publisher, linear=linear, lateral=lateral, yaw=yaw if linear or lateral else 0.0)
            else:
                io.send(self.publisher, linear=direction * self.speed, yaw=yaw)


def create_http(route, address=("127.0.0.1", 8885)):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, data):
            body = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            with route.lock:
                snapshot = route.status()
            self.reply(200 if self.path == "/status" else 404, snapshot)

        def do_POST(self):
            action = self.path
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 1 <= size <= MAX_REQUEST_BYTES:
                    raise ValueError()
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise ValueError()
                data = json.loads(raw)
            except (ValueError, RecursionError):
                LOG.warning("Invalid route body for %s (Content-Length=%r)", action, self.headers.get("Content-Length"))
                self.reply(400, {"state": "error", "message": "Pi не получила JSON запроса маршрута"})
                return
            if action in ("/start", "/start-commands"):
                speed = data.get("speed") if isinstance(data, dict) else None
                if not isinstance(data, dict):
                    self.reply(400, {"state": "error", "message": "Некорректные поля запроса маршрута"})
                    return
                try:
                    preset, straight = None, None
                    turning, speech = "relative", False
                    steps = approaches = None
                    if action == "/start":
                        if set(data) != {"speed"}:
                            raise ValueError("Некорректные поля запроса маршрута")
                    else:
                        fields = set(data) - {"speed", "straight", "approaches", "turning", "speech"}
                        if fields not in ({"commands"}, {"preset"}):
                            raise ValueError("Укажи маршрут или список команд")
                        straight = data.get("straight")
                        if "straight" in data and straight not in STRAIGHT_MODES:
                            raise ValueError("Укажи энкодеры или гироскоп для прямого хода")
                        turning = data.get("turning", "relative")
                        speech = data.get("speech", False)
                        if "approaches" in data:
                            approaches = data["approaches"]
                            if not isinstance(approaches, dict):
                                raise ValueError("Глубина задаётся отдельно для каждой точки")
                        if "preset" in data:
                            preset = data["preset"]
                            if not isinstance(preset, str) or preset not in PRESETS:
                                raise ValueError("Неизвестный маршрут")
                            straight = straight or "encoders"
                        else:
                            steps = command_steps(data["commands"])
                except ValueError as error:
                    self.reply(400, {"state": "error", "message": str(error)})
                    return
                with route.lock:
                    status, result = route.start(speed, time.monotonic(), steps, preset, straight, approaches, turning, speech)
            elif action == "/stop" and data == {}:
                with route.lock:
                    route.stop(time.monotonic())
                    status, result = 200, route.status()
            else:
                LOG.warning("Invalid route action: %s", action)
                self.reply(400, {"state": "error", "message": "Pi не распознала действие маршрута"})
                return
            self.reply(status, result)

        def log_message(self, *_):
            pass

    return ThreadingHTTPServer(address, Handler)


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    import rclpy
    from diagnostic_msgs.msg import DiagnosticArray
    from geometry_msgs.msg import TwistStamped, Vector3Stamped
    from rclpy.context import Context
    from rclpy.duration import Duration
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.qos import QoSProfile, ReliabilityPolicy
    from rclpy.signals import SignalHandlerOptions
    from std_msgs.msg import Float64MultiArray, String
    from std_srvs.srv import Trigger

    hardware, control = Context(), Context()
    rclpy.init(context=hardware, domain_id=42, signal_handler_options=SignalHandlerOptions.NO)
    rclpy.init(context=control, domain_id=43, signal_handler_options=SignalHandlerOptions.NO)
    node = rclpy.create_node("rtk_snow_route", context=hardware)
    teleop = rclpy.create_node("rtk_snow_route_teleop", context=control)
    stop_client = node.create_client(Trigger, "/drive/stop")
    light_updates = Queue(maxsize=1)

    def show_gauge(rgb):
        try:
            light_updates.put_nowait(rgb)
        except Full:
            try:
                light_updates.get_nowait()
            except Empty:
                pass
            light_updates.put_nowait(rgb)

    def update_lights():
        while True:
            send_gauge_light(light_updates.get())

    threading.Thread(target=update_lights, daemon=True).start()
    speeches = Queue(maxsize=4)

    def queue_speech(run_id, reading):
        try:
            speeches.put_nowait((run_id, reading))
        except Full:
            LOG.warning("Очередь озвучки осмотров заполнена")

    route = SnowRoute(show_gauge, queue_speech)

    def update_speech():
        while True:
            run_id, reading = speeches.get()
            with route.lock:
                if not route.speech_is_current(run_id):
                    continue
            try:
                audio = synthesize_wav(inspection_text(reading))
                with route.lock:
                    if not route.speech_is_current(run_id):
                        continue
                connection = HTTPConnection("127.0.0.1", 8882, timeout=6)
                try:
                    connection.request("POST", "/play", audio, {"Content-Type": "audio/wav"})
                    if connection.getresponse().status != 200:
                        LOG.warning("Динамик DJI не принял озвучку осмотра")
                        continue
                finally:
                    connection.close()
                time.sleep((len(audio) - 44) / 96000)
            except (OSError, EOFError, ValueError, HTTPException, subprocess.SubprocessError) as error:
                LOG.warning("Озвучка осмотра недоступна: %s", error)

    threading.Thread(target=update_speech, daemon=True).start()
    camera_clients = {name:teleop.create_client(Trigger, "/camera/view/" + name)
                      for name in ("center", "status", "down", "left", "right", "hold", "follow")}

    def request_camera(name):
        try:
            client = camera_clients[name]
            if client.service_is_ready():
                return client.call_async(Trigger.Request())
        except Exception:
            LOG.warning("Не удалось отправить команду подвеса %s", name)
        return None

    class RosControl:
        def publishers(self):
            return teleop.count_publishers(TELEOP)

        def has_driver(self):
            return any(endpoint.node_name == "s1_teleop_ingress"
                       for endpoint in teleop.get_subscriptions_info_by_topic(TELEOP))

        def request_stop(self):
            if not stop_client.service_is_ready():
                return False
            stop_client.call_async(Trigger.Request())
            LOG.info("Clearing the stationary manual latch before acquiring Teleop")
            return True

        def request_camera(self, name):
            return request_camera(name)

        def create_publisher(self):
            return teleop.create_publisher(TwistStamped, TELEOP, QoSProfile(depth=1, lifespan=Duration(seconds=.15)))

        def send(self, publisher, linear=0.0, yaw=0.0, lateral=0.0):
            message = TwistStamped()
            message.header.stamp = teleop.get_clock().now().to_msg()
            message.header.frame_id = "base_link"
            message.twist.linear.x = linear
            message.twist.linear.y = lateral
            message.twist.angular.z = yaw
            publisher.publish(message)

        def release(self, publisher):
            teleop.destroy_publisher(publisher)

    def on_esc(message):
        rpm = message.data
        if len(rpm) == 4 and all(math.isfinite(value) for value in rpm):
            with route.lock:
                route.esc = wheel_feedback(rpm, time.monotonic())

    last_yaw_stamp = None

    def on_yaw(message):
        nonlocal last_yaw_stamp
        stamp = message.header.stamp.sec, message.header.stamp.nanosec
        if stamp != last_yaw_stamp and math.isfinite(message.vector.x):
            last_yaw_stamp = stamp
            with route.lock:
                route.yaw = (time.monotonic(), -math.radians(message.vector.x))

    def on_diagnostics(message):
        for item in message.status:
            if item.name == "S1 / real wheel driver":
                with route.lock:
                    route.report_diagnostics(time.monotonic(), {entry.key: entry.value for entry in item.values}, item.level)
                return

    def on_vision(message):
        with route.lock:
            route.observe_inspection(message.data, time.monotonic(), wall_ns=time.time_ns())

    qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
    node.create_subscription(Float64MultiArray, "/s1/esc/rpm", on_esc, qos)
    node.create_subscription(Vector3Stamped, "/s1/sdk/attitude_deg", on_yaw, qos)
    node.create_subscription(DiagnosticArray, "/s1/driver_diagnostics", on_diagnostics, qos)
    teleop.create_subscription(String, "/vision/status", on_vision, qos)
    io = RosControl()

    def pulse():
        with route.lock:
            route.tick(time.monotonic(), io)

    node.create_timer(.04, pulse)
    server = create_http(route)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    executor = SingleThreadedExecutor(context=hardware)
    executor.add_node(node)
    vision_executor = SingleThreadedExecutor(context=control)
    vision_executor.add_node(teleop)
    vision_thread = threading.Thread(target=vision_executor.spin, daemon=True)
    vision_thread.start()

    def shutdown(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, shutdown)
    try:
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        if route.publisher is not None and io.publishers() == 1:
            io.send(route.publisher)
        server.shutdown()
        server.server_close()
        executor.shutdown()
        vision_executor.shutdown()
        vision_thread.join()
        node.destroy_node()
        teleop.destroy_node()
        hardware.shutdown()
        control.shutdown()


if __name__ == "__main__":
    main()
