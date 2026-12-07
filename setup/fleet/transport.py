"""Own pinned OpenSSH sessions and their loopback forwards per robot."""

from __future__ import annotations

import copy
import ipaddress
import json
import math
import queue
import shlex
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection, HTTPException


_NAV_BRIDGE = "rtk-navigation-browser.service"
_TELEOP_BRIDGE = "rtk-teleop-bridge.service"
_SIM_BRIDGE = "rtk-nav2-bridge.service"

_DRIVER = "rtk-s1-driver.service"
_CLOCK_GATE = "chrony-wait.service"
_VIDEO = "rtk-s1-video.service"
_VISION = "rtk-vision-preview.service"
_CAPTURE = "rtk-camera-controls.service"
_TELEMETRY = "rtk-s1-telemetry.service"
_LIDAR = "rtk-c1.service"
_LIDAR_RELAY = "rtk-c1-relay.service"
_DJI_LINK = "rtk-dji-link.service"
_LOADER = "rtk-navigation-autostart.service"

COMPONENTS = {
    "nginx.service": "Веб-сервер",
    _DRIVER: "Драйвер DJI",
    "rtk-s1-video.service": "Видео DJI",
    "rtk-s1-telemetry.service": "Телеметрия DJI",
    "rtk-c1.service": "Лидар C1",
    "rtk-c1-relay.service": "Ретранслятор лидара",
    "rtk-vision-preview.service": "Распознавание",
    "rtk-camera-controls.service": "Запись и снимки",
    "rtk-inspection-display.service": "Протокол инспекции",
    "rtk-bridge.service": "Мост телеметрии",
    _TELEOP_BRIDGE: "Мост ручного управления",
    _NAV_BRIDGE: "Мост навигации",
    "rtk-navigation-ui.service": "Управление навигацией",
    "rtk-field-navigation.service": "Локализация и планировщик",
    "rtk-navigation-autostart.service": "Загрузчик навигации",
}

RESTART_GROUPS = {
    "dji": {
        "label": "DJI и связь с шасси",
        "description": "Драйвер DJI, батарея и колёса, видеопоток и распознавание. Управление и запись могут прерваться.",
    },
    "camera": {
        "label": "Камера и запись",
        "description": "Восстанавливает картинку, распознавание, снимки и видео. Сначала заверши запись.",
    },
    "lidar": {
        "label": "Лидар C1",
        "description": "Перезапускает лидар и передачу скана в пульт.",
    },
    "web": {
        "label": "Связь с веб-пультом",
        "description": "Веб-сервер, загрузчик и текущий мост. Вкладка кратко потеряет связь.",
    },
}

_GROUP_UNITS = {
    "dji": (_DRIVER, _TELEMETRY, _VIDEO, _VISION, _CAPTURE),
    "camera": (_VIDEO, _VISION, _CAPTURE),
    "lidar": (_LIDAR, _LIDAR_RELAY),
    "web": ("nginx.service", _LOADER, _NAV_BRIDGE, _TELEOP_BRIDGE, "rtk-bridge.service"),
}
_UNITS = (*COMPONENTS, _SIM_BRIDGE, _CLOCK_GATE, _DJI_LINK, "rtk-camera.service", "rtk-stand.service")
_DJI_USB_STATES = {"rndis", "serial", "absent", "unknown"}
_CLOCK_STATES = {"active": "ready", "activating": "waiting", "failed": "failed"}
_BRIDGE_CONFLICTS = {
    _NAV_BRIDGE: (_TELEOP_BRIDGE, _SIM_BRIDGE),
    _TELEOP_BRIDGE: (_NAV_BRIDGE, _SIM_BRIDGE),
}
_RUNNING = {"active", "activating", "deactivating", "reloading", "refreshing"}
_GROUP_RESTARTABLE = {"active", "failed"}
_GROUP_RESULT = "RTK-FLEET-GROUP-RESULT"
_GROUP_TIMEOUT = 75
_STATES = {
    "active", "inactive", "failed", "activating", "deactivating",
    "reloading", "refreshing", "maintenance", "not-found",
}
_MARKER = "RTK-FLEET/1"
_WRONG_HOST = "RTK-FLEET-WRONG-HOST"
_CLOCK_REQUEST = "RTK-FLEET-CLOCK"
_BRIDGE_CONFLICT = "RTK-FLEET-BRIDGE-CONFLICT"
_CLOSE_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_STATUS_TIMEOUT = 12
_CLOCK_DRIFT_SECONDS = 5
_RECONNECT_DELAY = 3
_MDNS_TIMEOUT = 8
_RESTART_TIMEOUT = 35
_POWEROFF = "exec sudo -n /usr/bin/systemctl poweroff --no-block"

# Read all requested units from one systemctl invocation. An installed inactive
# unit is distinct from one the robot's systemd cannot find.
_SYSTEMD_STATUS = (
    "systemctl show -p Id -p LoadState -p ActiveState "
    + " ".join(_UNITS)
    + " 2>/dev/null | awk -F= '\n"
    "/^Id=/{id=$2} /^LoadState=/{load=$2} /^ActiveState=/{active=$2}\n"
    'function emit(){if (id != "" && active != "") '
    'printf " %s=%s", id, (load == "not-found" ? load : active); '
    'id=load=active=""}\n'
    "/^$/{emit()} END{emit()}'"
)
_WEB_ROOT = "/var/www/rtk-lichtblick"
_STATIC_STATUS = (
    f"web=0; [ -s {_WEB_ROOT}/index.html ] && web=1; "
    f"nav=0; [ -s {_WEB_ROOT}/navigation.html ] && "
    f"[ -s {_WEB_ROOT}/rtk-field-navigation-layout-v6.json ] && nav=1; "
    f"manual=0; [ -s {_WEB_ROOT}/rtk-inspection-layout-v2.json ] && manual=1; "
)

# Read known DJI USB identities and kernel driver binding independently of SDK READY.
_USB_STATUS = (
    'dji_usb=unknown; usb_devices=/sys/bus/usb/devices; '
    'if [ -r "$usb_devices" ] && [ -x "$usb_devices" ]; then '
    'dji_usb=absent; '
    'for device in "$usb_devices"/*; do '
    'if read -r vendor 2>/dev/null < "$device/idVendor" && '
    'read -r product 2>/dev/null < "$device/idProduct"; then '
    'case "$vendor:$product" in '
    '2ca3:001f) '
    '[ "$dji_usb" = absent ] && dji_usb=unknown; '
    'for interface in "$device"/"${device##*/}":*; do '
    'if [ -L "/sys/bus/usb/drivers/rndis_host/${interface##*/}" ] && [ -d "$interface/net" ]; then '
    'dji_usb=rndis; break 2; fi; '
    'done;; '
    'fff0:0008) dji_usb=serial;; '
    'esac; fi; done; fi; '
)


def _hardware_status(dji_usb, services):
    return {
        "dji_usb": dji_usb,
        "clock": _CLOCK_STATES.get(services.get(_CLOCK_GATE), "unknown"),
        "driver": services.get(_DRIVER, "unknown"),
    }


def _parse_status(line, expected_hostname):
    fields = line.split()
    if len(fields) < 5 or fields[:2] != [_MARKER, expected_hostname]:
        return None
    if any(field not in ("0", "1") for field in fields[2:5]):
        return None
    statuses = {name: "unknown" for name in _UNITS}
    dji_usb = "unknown"
    robot_time = None
    for field in fields[5:]:
        name, _, state = field.partition("=")
        if name == "dji_usb" and state in _DJI_USB_STATES:
            dji_usb = state
        elif name == "unix" and state.isascii() and state.isdecimal() and len(state) <= 10:
            robot_time = int(state)
        elif name in statuses and state in _STATES:
            statuses[name] = state
    hardware = _hardware_status(dji_usb, statuses)
    if robot_time is not None:
        hardware["robot_time"] = robot_time
        hardware["clock"] = "ready" if abs(time.time() - robot_time) < _CLOCK_DRIFT_SECONDS else "failed"
    return (*[value == "1" for value in fields[2:5]], statuses, hardware)


def _group_units(group, services):
    units = _GROUP_UNITS[group]
    bridge_states = [_NAV_BRIDGE, _TELEOP_BRIDGE, _SIM_BRIDGE]
    if group == "web":
        current_bridge = next((name for name in bridge_states if services.get(name) in _RUNNING), None)
        if current_bridge is None and services.get(_LOADER) == "active":
            current_bridge = _NAV_BRIDGE
        units = tuple(unit for unit in units if unit not in bridge_states or unit == current_bridge)
    driver = services.get(_DRIVER)
    if (group == "camera" and driver != "active") or (group == "dji" and driver not in _GROUP_RESTARTABLE):
        units = tuple(unit for unit in units if unit != _VIDEO)
    return units


def restart_groups(state):
    services = state["services"] if state["online"] else {}
    groups = {}
    for group in RESTART_GROUPS:
        candidates = _group_units(group, services)
        states = {services.get(unit, "unknown") for unit in candidates}
        tone = next((item for item in ("failed", "activating", "reloading", "refreshing",
                                      "deactivating", "active", "inactive") if item in states), "unknown")
        if states == {"not-found"}:
            tone = "not-found"
        groups[group] = {
            "state": tone,
            "units": [unit for unit in candidates if services.get(unit) in _GROUP_RESTARTABLE],
        }
    return groups


def _check_bridge_conflicts(unit):
    if unit not in _BRIDGE_CONFLICTS:
        return ""
    conflicts = " ".join(_BRIDGE_CONFLICTS[unit])
    return (
        f"for conflict in {conflicts}; do "
        'case "$(systemctl is-active "$conflict" 2>/dev/null)" in '
        "active|activating|deactivating|reloading|refreshing) "
        f'printf "{_BRIDGE_CONFLICT} %s\\n" "$conflict"; exit 24;; esac; done; '
    )


def _group_command(units, services):
    command = [
        "running() { case \"$(systemctl is-active \"$1\" 2>/dev/null)\" in "
        "active|activating|deactivating|reloading|refreshing) return 0;; *) return 1;; esac; }",
        "dependencies_running() { "
        "wants=$(systemctl show -p Wants --value \"$unit\" 2>/dev/null) || return 1; "
        "for dependency; do case \" $wants \" in *\" $dependency \"*) "
        "[ \"$(systemctl show -p LoadState --value \"$dependency\" 2>/dev/null)\" = not-found ] && continue; "
        "[ \"$(systemctl is-active \"$dependency\" 2>/dev/null)\" = active ] || return 1;; esac; done; }",
        "result() { printf '" + _GROUP_RESULT + " %s %s\\n' \"$1\" \"$2\"; }",
    ]
    for index, unit in enumerate(units):
        command.append(f"unit={unit}")
        allowed = 'case "$(systemctl is-active "$unit" 2>/dev/null)" in active|failed) true;; *) false;; esac'
        guards = []
        if unit == _DRIVER:
            guards.append(("dependencies_running " + " ".join((_LIDAR, _LIDAR_RELAY, _DJI_LINK)), "dependency"))
            guards.append(("! running rtk-camera.service && ! running rtk-stand.service", "conflict"))
        elif unit == _VIDEO:
            guards.append((f'[ "$(systemctl is-active {_DRIVER} 2>/dev/null)" = active ]', "dependency"))
        for conflict in _BRIDGE_CONFLICTS.get(unit, ()):
            guards.append((f"! running {conflict}", "conflict"))
        propagated_restart = False
        if services.get(unit) == "active":
            # A successful parent restart already propagates to active PartOf units.
            parent = {_VISION: _VIDEO, _VIDEO: _DRIVER}.get(unit)
            if parent in units:
                variable = "restarted_" + str(units.index(parent))
                part_of = f'case " $(systemctl show -p PartOf --value "$unit" 2>/dev/null) " in *" {parent} "*) true;; *) false;; esac'
                command.append(f'if [ "${{{variable}:-0}}" = 1 ] && {{ {part_of}; }} '
                               '&& [ "$(systemctl is-active "$unit" 2>/dev/null)" = active ]; '
                               f'then restarted_{index}=1; result "$unit" ok;')
                propagated_restart = True
        command.append(('elif' if propagated_restart else 'if')
                       + f' ! {{ {allowed}; }}; then result "$unit" changed;')
        for guard, reason in guards:
            command.append(f"elif ! {{ {guard}; }}; then "'result "$unit" ' + reason + ';')
        command.append('elif sudo -n /usr/bin/systemctl restart "$unit"; then '
                       f'restarted_{index}=1; result "$unit" ok; '
                       'else result "$unit" failed; fi')
    return "\n".join(command)


def _group_summary(units, output, interruption=""):
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    statuses = {}
    for line in (output or "").splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[0] == _GROUP_RESULT and fields[1] in units:
            statuses[fields[1]] = fields[2]
    names = {
        "ok": "Перезапущены", "changed": "Состояние изменилось", "dependency": "Зависимость не работает",
        "conflict": "Работает конфликтующая служба", "failed": "Ошибка перезапуска",
        "unknown": "Не получено подтверждение",
    }
    parts = [interruption] if interruption else []
    for status, label in names.items():
        labels = [COMPONENTS[unit] for unit in units if statuses.get(unit, "unknown") == status]
        if labels:
            parts.append(f"{label} — {', '.join(labels)}.")
    return all(statuses.get(unit) == "ok" for unit in units), " ".join(parts)


def _web_ready(port):
    connection = HTTPConnection("127.0.0.1", port, timeout=1.0)
    try:
        # Opening navigation.html through nginx can start robot units.
        connection.request("HEAD", "/index.html")
        response = connection.getresponse()
        if response.status != 200 or "text/html" not in response.getheader("Content-Type", ""):
            return False
        response.read()
        connection.request("GET", "/robot-time")
        response = connection.getresponse()
        if response.status != 200:
            return False
        sample = json.loads(response.read(128))
        return (
            isinstance(sample, dict) and type(sample.get("unix")) in (int, float)
            and math.isfinite(sample["unix"])
        )
    except (OSError, HTTPException, UnicodeError, ValueError, OverflowError):
        return False
    finally:
        connection.close()


def _read_lines(process, messages, done):
    try:
        for line in process.stdout:
            while not done.is_set():
                try:
                    messages.put(line.strip(), timeout=0.25)
                    break
                except queue.Full:
                    pass
            if done.is_set():
                break
    finally:
        done.set()


def _mdns_ipv4(endpoint):
    if sys.platform != "win32" or not endpoint.lower().endswith(".local"):
        return ()
    # Windows resolves mDNS through Winsock. OpenSSH can stall on the name even
    # when Winsock returns an address. Isolate the lookup so it has a deadline.
    code = ("import socket, sys; "
            "print(*(row[4][0] for row in socket.getaddrinfo("
            "sys.argv[1], 0, socket.AF_INET, socket.SOCK_STREAM)))")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code, endpoint], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="ascii", errors="replace",
            timeout=_MDNS_TIMEOUT, creationflags=_CLOSE_WINDOW,
        )
        if result.returncode == 0:
            return tuple(dict.fromkeys(str(ipaddress.IPv4Address(address)) for address in result.stdout.split()))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return ()


class Worker:
    def __init__(self, profile):
        self.profile = copy.deepcopy(profile)
        self._lock = threading.Lock()
        self._restart_lock = threading.Lock()
        self._stop = threading.Event()
        self._profile_changed = threading.Event()
        self._revision = 0
        self._thread = threading.Thread(
            target=self._run, name=f"ssh-{profile['id']}", daemon=True,
        )
        self._process = None
        self._state = self._connecting()

    def _connecting(self):
        return self._offline("Подключение…" if self.profile["hosts"] else "В профиле нет адресов SSH")

    def _offline(self, detail):
        return {
            "online": False, "web": False, "navigation": False, "manual": False,
            "services": {unit: "unknown" for unit in COMPONENTS},
            "hardware": _hardware_status("unknown", {}),
            "detail": detail, "endpoint": "",
        }

    def start(self):
        self._thread.start()

    def close(self):
        self._stop.set()
        self._profile_changed.set()
        if self._thread.is_alive():
            self._thread.join(timeout=4)

    def _snapshot(self):
        if self._process is not None and self._process.poll() is not None:
            return self._offline("SSH отключился, переподключаемся…")
        return copy.deepcopy(self._state)

    def snapshot(self):
        with self._lock:
            return self._snapshot()

    def update_connection(self, settings, save):
        # Keep an authenticated session for an address-only edit. The identity
        # check, local write and profile update share the lock with publication.
        with self._lock:
            online = self._snapshot()["online"]
            if online and any(settings[key] != self.profile[key] for key in ("hostname", "user")):
                return False
            save()
            self.profile = {**self.profile, **copy.deepcopy(settings)}
            self._revision += 1
            if not online:
                self._process = None
                self._state = self._connecting()
            self._profile_changed.set()
            return True

    def _publish(self, state, process=None, revision=None):
        with self._lock:
            if revision is not None and revision != self._revision:
                if process is None or process is not self._process or process.poll() is not None:
                    return False
            self._state = state
            self._process = process
            return True

    def _ssh(self, endpoint, *, operator=False, http=False, control=False, profile=None):
        profile = self.profile if profile is None else profile
        command = [
            "ssh", "-F", "none", "-T", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "CheckHostIP=no",
            "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=4",
            "-o", "ServerAliveInterval=4", "-o", "ServerAliveCountMax=2",
            "-o", f"HostKeyAlias={profile['host_key_alias']}",
            "-l", profile["user"],
        ]
        if profile.get("known_hosts"):
            path = str(profile["known_hosts"]).replace("\\", "/")
            command.extend(["-o", f'UserKnownHostsFile="{path}"'])
        if operator or http or control:
            command.extend(["-o", "ExitOnForwardFailure=yes"])
            if http:
                forwards = [(profile["http_port"], 8080)]
            elif control:
                forwards = [(profile["control_port"], 8784)]
            else:
                forwards = [(profile["nav_port"], 8784)]
            if operator and profile.get("manual_port"):
                forwards.append((profile["manual_port"], 8766))
            if operator:
                for key, remote in (("route_port", 8885), ("media_port", 8882), ("odometry_port", 8879)):
                    if profile.get(key):
                        forwards.append((profile[key], remote))
            for local_port, remote_port in forwards:
                command.extend(["-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}"])
        if http or control:
            command.append("-N")
        command.extend(["--", endpoint])
        return command

    def _start_http_tunnel(self, endpoint, profile):
        # A burst of video can hold up new SSH channels on the operator connection.
        return self._start_local_tunnel(self._ssh(endpoint, http=True, profile=profile))

    def _start_control_tunnel(self, endpoint, profile):
        return self._start_local_tunnel(self._ssh(endpoint, control=True, profile=profile))

    @staticmethod
    def _start_local_tunnel(command):
        return subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_CLOSE_WINDOW,
        )

    def _check_identity(self, profile):
        expected = shlex.quote(profile["hostname"])
        return f'[ "$(hostname)" = {expected} ] || {{ echo {_WRONG_HOST}; exit 23; }}; '

    @staticmethod
    def _clock_sync_command():
        # Sample the laptop clock after SSH authentication, not before network setup.
        # Avoid a wall-clock jump while an onboard snow route survives a reconnect.
        route_idle = (
            'curl -fsS --max-time 1 http://127.0.0.1:8885/status | '
            'python3 -c \'import json,sys; sys.exit(json.load(sys.stdin)["state"] not in '
            '("idle","done","stopped","error"))\' 2>/dev/null'
        )
        return (
            f'echo {_CLOCK_REQUEST}; '
            'target=$(timeout 3 head -n 1 | tr -d "\\r"); '
            'case "$target" in ""|*[!0-9]*) target=0;; esac; '
            'now=$(date -u +%s); '
            f'if [ "$target" -gt 0 ] && {{ [ "$now" -gt $((target+{_CLOCK_DRIFT_SECONDS})) ] || '
            f'[ "$now" -lt $((target-{_CLOCK_DRIFT_SECONDS})) ]; }}; then '
            f'if ! systemctl is-active --quiet rtk-snow-route.service || {{ {route_idle}; }}; then '
            'sudo -n /usr/bin/date -u -s "@$target" >/dev/null 2>&1 || :; fi; fi; '
        )

    def _status_command(self, profile):
        return (
            self._check_identity(profile)
            + self._clock_sync_command()
            + "while :; do "
            + _STATIC_STATUS
            + _USB_STATUS
            + f'printf "{_MARKER} %s %s %s %s dji_usb=%s unix=%s" '
              '"$(hostname)" "$web" "$nav" "$manual" "$dji_usb" "$(date -u +%s)"; '
            + _SYSTEMD_STATUS
            + "; printf '\\n'; sleep 2; done"
        )

    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                profile, revision = self.profile, self._revision
                self._profile_changed.clear()
            for endpoint in profile["hosts"]:
                if self._stop.is_set() or self._profile_changed.is_set():
                    break
                for address in _mdns_ipv4(endpoint) or (endpoint,):
                    if self._stop.is_set() or self._profile_changed.is_set():
                        break
                    self._session(address, profile, revision)
            self._profile_changed.wait(_RECONNECT_DELAY)

    def _session(self, endpoint, profile, revision):
        error = f"SSH недоступен ({endpoint})"
        try:
            process = subprocess.Popen(
                [*self._ssh(endpoint, operator=True, profile=profile), self._status_command(profile)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", creationflags=_CLOSE_WINDOW,
            )
        except OSError as exc:
            self._publish(self._offline(f"OpenSSH: {exc}"), revision=revision)
            return

        messages = queue.Queue(maxsize=16)
        done = threading.Event()
        reader = threading.Thread(target=_read_lines, args=(process, messages, done), daemon=True)
        reader.start()
        deadline = time.monotonic() + _STATUS_TIMEOUT
        connected = False
        http = None
        control = None
        try:
            while not self._stop.is_set() and (connected or not self._profile_changed.is_set()):
                try:
                    line = messages.get(timeout=0.25)
                except queue.Empty:
                    if done.is_set() or time.monotonic() >= deadline:
                        break
                    continue
                if line == _CLOCK_REQUEST:
                    try:
                        process.stdin.write(f"{int(time.time())}\n")
                        process.stdin.close()
                    except OSError:
                        break
                    continue
                if line == _WRONG_HOST:
                    error = f"Имя машины не совпало ({endpoint})"
                    break
                parsed = _parse_status(line, profile["hostname"])
                if parsed is None:
                    if line and not line.startswith(_MARKER):
                        error = line[:240]
                    if time.monotonic() >= deadline:
                        break
                    continue

                has_web, has_nav, has_manual, services, hardware = parsed
                if has_web and (http is None or http.poll() is not None):
                    try:
                        http = self._start_http_tunnel(endpoint, profile)
                    except OSError:
                        http = None
                if profile.get("control_port") and (control is None or control.poll() is not None):
                    try:
                        control = self._start_control_tunnel(endpoint, profile)
                    except OSError:
                        control = None
                web = has_web and http is not None and http.poll() is None and _web_ready(profile["http_port"])
                if process.poll() is not None:
                    break
                nav_bridge = services[_NAV_BRIDGE] == "active"
                nav_loader = services["rtk-navigation-autostart.service"] == "active"
                manual_bridge = services[_TELEOP_BRIDGE] == "active"
                connected = self._publish({
                    "online": True,
                    "web": web,
                    "navigation": web and has_nav and nav_loader,
                    "manual": web and has_manual and manual_bridge
                    and (bool(profile.get("manual_port")) or not nav_bridge),
                    "services": {unit: services[unit] for unit in (*COMPONENTS, _SIM_BRIDGE)},
                    "hardware": hardware,
                    "detail": "Подключено" if web else "SSH доступен, веб-сервер пока не отвечает",
                    "endpoint": endpoint,
                }, process, revision)
                if not connected:
                    break
                deadline = time.monotonic() + _STATUS_TIMEOUT
                error = f"Связь с {endpoint} потеряна, переподключаемся…"
        finally:
            with self._lock:
                if self._process is process or self._revision == revision:
                    self._process = None
                    self._state = self._offline(error) if self._revision == revision else self._connecting()
            done.set()
            if process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            process.wait()
            for tunnel in filter(None, (http, control)):
                try:
                    if tunnel.poll() is None:
                        tunnel.kill()
                except ProcessLookupError:
                    pass
                tunnel.wait()
            reader.join(timeout=1)
            process.stdout.close()

    def poweroff(self):
        with self._lock:
            state, profile = self._snapshot(), self.profile
        if self._stop.is_set() or not state["online"]:
            return False, "Связь с платой потеряна."
        command = self._check_identity(profile) + _POWEROFF
        try:
            result = subprocess.run(
                [*self._ssh(state["endpoint"], profile=profile), command],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=12, creationflags=_CLOSE_WINDOW,
            )
        except subprocess.TimeoutExpired:
            return False, "Ответ не получен. Проверь, выключилась ли плата."
        except OSError as exc:
            return False, f"OpenSSH: {exc}"
        if result.returncode == 0:
            return True, "Systemd принял команду выключения. Дождись, пока плата отключится."
        if result.returncode == 23 and _WRONG_HOST in result.stdout:
            return False, "Имя платы не совпало. Команда отклонена."
        if result.returncode == 255:
            return False, "SSH отключился до ответа. Проверь, выключилась ли плата."
        return False, "Команда выключения отклонена. Проверь права sudo на плате."

    def restart(self, unit):
        if unit not in COMPONENTS:
            return False, "Неизвестный компонент"
        if not self._restart_lock.acquire(blocking=False):
            return False, "Уже выполняется перезапуск компонента этого робота"
        try:
            with self._lock:
                state, profile = self._snapshot(), self.profile
            if self._stop.is_set() or not state["online"]:
                return False, "Робот недоступен"
            service = state["services"][unit]
            if service == "not-found":
                return False, "Компонент не установлен на этом роботе"
            if service not in {"active", "inactive", "failed"}:
                return False, "Компонент меняет состояние или его статус ещё неизвестен"
            endpoint = state["endpoint"]
            command = (
                self._check_identity(profile) + _check_bridge_conflicts(unit)
                + f"exec sudo -n /usr/bin/systemctl restart {unit}"
            )
            try:
                result = subprocess.run(
                    [*self._ssh(endpoint, profile=profile), command], stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=_RESTART_TIMEOUT, creationflags=_CLOSE_WINDOW,
                )
            except subprocess.TimeoutExpired:
                return False, "Истёк тайм-аут SSH. Результат перезапуска неизвестен"
            except OSError as exc:
                return False, f"OpenSSH: {exc}"
            if result.returncode == 0:
                return True, f"{COMPONENTS[unit]}: systemd завершил перезапуск"
            if result.returncode == 23 and _WRONG_HOST in result.stdout:
                return False, "Имя машины изменилось, команда отклонена"
            if result.returncode == 24:
                for line in result.stdout.splitlines():
                    prefix, _, conflict = line.partition(" ")
                    if prefix == _BRIDGE_CONFLICT and conflict in _BRIDGE_CONFLICTS.get(unit, ()):
                        label = COMPONENTS.get(conflict, "Мост симулятора")
                        return False, f"Перезапуск отклонён. Работает другой мост: {label}"
            if result.returncode == 255:
                return False, "Сеанс SSH завершился. Проверь состояние компонента перед повтором"
            detail = (result.stderr or result.stdout).strip().splitlines()
            return False, detail[-1][:240] if detail else "Ошибка systemd"
        finally:
            self._restart_lock.release()

    def restart_group(self, group, expected_units=None):
        if group not in RESTART_GROUPS:
            return False, "Неизвестная группа компонентов."
        if not self._restart_lock.acquire(blocking=False):
            return False, "Для этой платы уже выполняется перезапуск."
        try:
            with self._lock:
                state, profile = self._snapshot(), self.profile
            if self._stop.is_set() or not state["online"]:
                return False, "Связь с выбранным роботом потеряна."
            units = restart_groups(state)[group]["units"]
            if expected_units is not None and units != expected_units:
                return False, "Состояние компонентов изменилось. Проверь группу перед повтором."
            if not units:
                return False, "В этой группе нет работающих служб или служб с ошибкой."
            command = self._check_identity(profile) + _group_command(units, state["services"])
            try:
                result = subprocess.run(
                    [*self._ssh(state["endpoint"], profile=profile), command], stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=_GROUP_TIMEOUT, creationflags=_CLOSE_WINDOW,
                )
            except subprocess.TimeoutExpired as exc:
                return _group_summary(units, exc.stdout, "Истёк тайм-аут SSH.")
            except OSError as exc:
                return False, f"OpenSSH: {exc}"
            if result.returncode == 23 and _WRONG_HOST in result.stdout:
                return False, "Имя платы не совпало. Команда отклонена."
            interrupted = "Сеанс SSH прервался." if result.returncode != 0 else ""
            return _group_summary(units, result.stdout, interrupted)
        finally:
            self._restart_lock.release()
