"""Collect recognized valve readings from fresh video frames during one route stop."""

from collections import Counter, deque
import json
import math
import time


MAX_SOURCE_AGE_S = .8
SPECIES = {"deer": "олень", "wolf": "волк", "bear": "медведь"}
SECTORS = {"red": "красный", "green": "зелёный"}
FIELDS = ("plate", "marker", "gauge", "animal")


def _frame_stamp(report):
    regions = report.get("regions")
    stamp = report.get("source_stamp_ns")
    if stamp is None and isinstance(regions, dict):
        stamp = regions.get("source_stamp_ns")
    if isinstance(stamp, str) and 1 <= len(stamp) <= 20 and stamp.isascii() and stamp.isdecimal():
        stamp = int(stamp)
    return stamp if type(stamp) is int and 0 < stamp < 2**64 else None


def _objects(value):
    if not isinstance(value, list) or len(value) > 50:
        return []
    return [item for item in value if isinstance(item, dict)]


def plate_alignment_frame(message_data, wall_ns):
    """Return a unique fresh nameplate in fractions of the original video frame."""
    if type(wall_ns) is not int or not isinstance(message_data, str) or len(message_data) > 64_000:
        return None
    try:
        report = json.loads(message_data)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(report, dict) or report.get("profile") != "snow"
            or report.get("state") != "LIVE" or report.get("errors")):
        return None
    stamp = _frame_stamp(report)
    if stamp is None or not 0 <= wall_ns - stamp <= MAX_SOURCE_AGE_S * 1e9:
        return None
    size = report.get("image_size")
    if (not isinstance(size, list) or len(size) != 2
            or any(type(value) is not int or not 1 <= value <= 8192 for value in size)):
        return None
    width, height = size
    objects = _objects(report.get("snow_objects"))
    gauges = [item["box_xyxy"] for item in objects if item.get("name") == "gauge"
              and isinstance(item.get("box_xyxy"), list) and len(item["box_xyxy"]) == 4
              and all(type(value) in (int, float) for value in item["box_xyxy"])
              and 0 <= item["box_xyxy"][0] < item["box_xyxy"][2] <= width]
    gauge_width = (gauges[0][2] - gauges[0][0]) / width if len(gauges) == 1 else None
    candidates = []
    for item in objects:
        box = item.get("box_xyxy")
        if (item.get("name") != "nameplate" or not isinstance(box, list) or len(box) != 4
                or any(type(value) not in (int, float) for value in box)):
            continue
        left, top, right, bottom = box
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            continue
        center_x = (left + right) / (2 * width)
        center_y = (top + bottom) / (2 * height)
        if .12 <= center_x <= .75 and .38 <= center_y <= .96:
            candidates.append((stamp, center_x, (right - left) / width, (bottom - top) / height, gauge_width))
    return candidates[0] if len(candidates) == 1 else None


def _region_objects(report):
    snow_objects = report.get("snow_objects")
    if isinstance(snow_objects, list):
        objects = _objects(snow_objects)
        assemblies = [item for item in objects if item.get("name") == "assembly"]
        if len(assemblies) > 1:
            return []
        if assemblies:
            value = assemblies[0].get("value")
            indices = value.get("object_indices") if isinstance(value, dict) else None
            if not isinstance(indices, list) or len(indices) > 50 or len(objects) != len(snow_objects):
                return []
            indices = {index for index in indices if type(index) is int and 0 <= index < len(objects)}
            return [item for index, item in enumerate(objects) if index in indices]
        return objects
    regions = report.get("regions")
    return _objects(regions.get("readings")) if isinstance(regions, dict) else []


def _read_frame(report):
    values = {field: set() for field in FIELDS}
    for item in _region_objects(report):
        name, value = item.get("name"), item.get("value")
        if not isinstance(value, dict):
            diagnostics = item.get("diagnostics")
            if (name == "gauge" and item.get("reason") == "boundary" and isinstance(diagnostics, dict)
                    and any(d.get("boundary_arrow_verified") is True
                            for d in _objects(diagnostics.get("candidates")))):
                values["gauge"].add("между красным и зелёным")
            continue
        if name == "nameplate":
            code = value.get("code")
            if isinstance(code, str) and 0 < len(code.strip()) <= 24:
                values["plate"].add(code.strip())
        elif name == "aruco":
            number = value.get("id")
            if type(number) is int and 0 <= number < 2**31:
                values["marker"].add(str(number))
        elif name == "gauge":
            sector = value.get("sector")
            if isinstance(sector, str) and sector in SECTORS:
                values["gauge"].add(SECTORS[sector])

    # The snow detector calls the raw class "animal"; only the reader identifies species.
    snow_objects = report.get("snow_objects")
    if isinstance(snow_objects, list):
        animals = [item.get("value") for item in _objects(snow_objects) if item.get("name") == "animal"]
        species = [value.get("species") for value in animals if isinstance(value, dict)]
    else:
        species = [item.get("name") for item in _objects(report.get("detections"))]
    for name in species:
        if isinstance(name, str) and name in SPECIES:
            values["animal"].add(SPECIES[name])
    return {field: next(iter(candidates)) for field, candidates in values.items() if len(candidates) == 1}


def _left_wolf(report):
    size = report.get("image_size")
    if not isinstance(size, list) or len(size) != 2 or any(type(n) is not int or n <= 0 for n in size):
        return {}
    width, height = size
    for item in _objects(report.get("snow_objects")):
        box, value = item.get("box_xyxy"), item.get("value")
        if (item.get("name") != "animal" or not isinstance(value, dict) or value.get("species") != "wolf"
                or not isinstance(box, list) or len(box) != 4
                or any(type(n) not in (int, float) for n in box)):
            continue
        left, top, right, bottom = box
        if 0 <= left < right <= width and 0 <= top < bottom <= height and left + right < width:
            return {"animal": SPECIES["wolf"]}
    return {}


class RouteInspection:
    """Caller serializes route events and vision callbacks with the route lock."""

    def __init__(self):
        self.start_run()

    def start_run(self):
        self._active = None
        self._completed = {}
        self._frames = deque(maxlen=64)
        self._last_source = 0

    def begin(self, target, index, now):
        if not isinstance(target, str) or not target or type(index) is not int or index < 0:
            raise ValueError("A route target and a nonnegative index are required")
        if not math.isfinite(now):
            raise ValueError("A finite monotonic time is required")
        if self._active is None or self._active[:2] != (target, index):
            self.finish()
        self._active = (target, index, now)

    def observe(self, message_data, now, wall_ns=None, *, left_wolf_only=False):
        if self._active is None or not math.isfinite(now):
            return
        opened = self._active[2]
        if now < opened or not isinstance(message_data, str) or len(message_data) > 64_000:
            return
        try:
            report = json.loads(message_data)
        except (ValueError, RecursionError):
            return
        if not isinstance(report, dict) or report.get("state") != "LIVE" or report.get("errors"):
            return
        stamp = _frame_stamp(report)
        wall = time.time_ns() if wall_ns is None else wall_ns
        if stamp is None or stamp <= self._last_source or type(wall) is not int:
            return
        age = (wall - stamp) / 1e9
        if not 0 <= age <= min(now - opened, MAX_SOURCE_AGE_S):
            return
        self._last_source = stamp
        self._frames.append(_left_wolf(report) if left_wolf_only else _read_frame(report))

    def finish(self):
        if self._active is None:
            return
        target, index, _ = self._active
        result = {"target": target, "index": index}
        for field in FIELDS:
            counts = Counter(frame[field] for frame in self._frames if field in frame)
            if counts:
                value, votes = counts.most_common(1)[0]
                if votes >= 2 and 3 * votes >= 2 * counts.total():
                    result[field] = value
        key = (target,index)
        self._completed[key] = {**self._completed.get(key, {}), **result}
        self._active = None
        self._frames.clear()
        return result

    def snapshot(self):
        return [dict(result) for result in self._completed.values()]
