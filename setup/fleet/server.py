"""Operator laptop hub. Robot-side software and the archived layouts retain ownership of controls."""
import argparse
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import re
import secrets
import tempfile
import threading
from urllib.parse import urlencode, urlsplit

import hackathon
from competition import site as competition
from desk_listener import DESK_PORT, start_listener

from transport import COMPONENTS, RESTART_GROUPS, Worker, restart_groups

HERE = Path(__file__).resolve().parent
STATIC = {"/": ("index.html", "text/html"), "/fleet.css": ("fleet.css", "text/css"),
          "/fleet.js": ("fleet.js", "text/javascript"), **hackathon.STATIC}
DEFAULT_POLICY = "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,126}\Z")
ID = re.compile(r"[a-z][a-z0-9-]{0,39}\Z")
CONNECTION_FIELDS = ("hostname", "user", "hosts")
CONNECTION_PATH = re.compile(r"/api/boards/([a-z0-9-]+)/connection")


def ssh_host(value):
    if not isinstance(value, str) or not value or len(value) > 253:
        return False
    if ":" in value:
        address, separator, zone = value.partition("%")
        try:
            ipaddress.IPv6Address(address)
        except ValueError:
            return False
        return not separator or bool(NAME.fullmatch(zone))
    return all(NAME.fullmatch(part) for part in value.split("."))


def validate_profiles(rows):
    if not isinstance(rows, list) or len(rows) not in (3, 4):
        raise ValueError("В конфигурации нужны три основные платы и, при наличии, четвёртая запасная.")
    seen = {key: set() for key in ("id", "hostname", "host_key_alias", "port")}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Профиль робота должен быть объектом JSON.")
        for key in ("id", "label", "location", "user", "hostname", "host_key_alias"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ValueError(f"В профиле отсутствует {key}.")
        if not ID.fullmatch(row["id"]) or any(not NAME.fullmatch(row[key]) for key in
                                               ("user", "hostname", "host_key_alias")):
            raise ValueError("Проверь идентификатор, имя SSH и имя платы.")
        if "board" in row and (not isinstance(row["board"], str) or not row["board"].strip()):
            raise ValueError("Проверь название платы.")
        hosts = row.get("hosts")
        if not isinstance(hosts, list) or len(hosts) > 12 or not all(ssh_host(host) for host in hosts):
            raise ValueError(f"Некорректные адреса SSH у {row['id']}.")
        if not isinstance(row.get("known_hosts", ""), str):
            raise ValueError("known_hosts должен содержать путь к файлу или пустую строку.")
        for key in ("id", "hostname", "host_key_alias"):
            value = row[key].lower()
            if value in seen[key]:
                raise ValueError(f"У роботов совпадает {key}: {value}.")
            seen[key].add(value)
        keys = ["http_port", "nav_port", *(key for key in ("manual_port", "control_port") if key in row)]
        for key in keys:
            port = row.get(key)
            if type(port) is not int or not 1024 <= port <= 65535 or port in seen["port"]:
                raise ValueError(f"Некорректный или повторяющийся порт {key} у {row['id']}.")
            seen["port"].add(port)
    return rows


def load_profiles(filename):
    rows = validate_profiles(json.loads(filename.read_text(encoding="utf-8-sig")))
    for row in rows:
        if row.get("known_hosts"):
            row["known_hosts"] = str((filename.parent / Path(row["known_hosts"]).expanduser()).resolve())
    return rows


def connection_settings(profile):
    return {key: profile[key] for key in CONNECTION_FIELDS}


def save_local_json(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    draft = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as stream:
            draft = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False)
            stream.write("\n")
        draft.replace(path)
    finally:
        if draft is not None:
            draft.unlink(missing_ok=True)


def load_connections(path, profiles):
    if path is None or not path.is_file():
        return {}
    overrides = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(overrides, dict) or any(
        board_id not in profiles or not isinstance(settings, dict) or set(settings) != set(CONNECTION_FIELDS)
        for board_id, settings in overrides.items()
    ):
        raise ValueError("Сохранённые настройки связи не соответствуют профилям плат.")
    return overrides


def panel_url(profile, navigation):
    base = f"http://127.0.0.1:{profile['http_port']}"
    if navigation:
        path = "/navigation.html"
        ws = f"ws://127.0.0.1:{profile['nav_port']}"
        layout = "rtk-field-navigation-layout-v6.json"
    else:
        path = "/"
        port = profile.get("manual_port")
        ws = f"ws://127.0.0.1:{port}" if port else f"ws://127.0.0.1:{profile['http_port']}/bridge"
        layout = "rtk-inspection-layout-v2.json"
    return base + path + "?" + urlencode({"ds": "foxglove-websocket", "ds.url": ws,
                                          "layoutUrl": f"{base}/{layout}"}, safe=":/")


class FleetServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows allows a second bind to an in-use listener with SO_REUSEADDR.
    allow_reuse_address = False

    def server_close(self):
        super().server_close()
        for worker in getattr(self, "workers", {}).values():
            worker.close()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def log_message(self, *_):
        pass

    def send_body(self, status, body, mime, *, policy=None):
        self.send_response(status)
        self.send_header("Content-Type", mime if mime == "image/jpeg" else mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", policy or DEFAULT_POLICY)
        self.end_headers()
        self.wfile.write(body)

    def json(self, status, data):
        self.send_body(status, json.dumps(data, ensure_ascii=False).encode(), "application/json")

    def error(self, status, message):
        self.json(status, {"ok": False, "message": message})

    def local_request(self):
        port = self.server.server_port
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self):
        if not self.local_request():
            return self.error(403, "Открой панель через localhost.")
        path = urlsplit(self.path).path
        if path in hackathon.GET:
            return hackathon.serve_get(self, path)
        if path.startswith("/competition/"):
            return competition.serve(self)
        if path in STATIC:
            filename, mime = STATIC[path]
            policy = f"{DEFAULT_POLICY}; frame-src {hackathon.ORIGIN}" if path == "/" else None
            return self.send_body(200, (HERE / filename).read_bytes(), mime, policy=policy)
        if path != "/api/fleet":
            return self.error(404, "Страница не найдена.")
        with self.server.assignment_lock:
            robots = []
            profiles = self.server.by_id
            snapshots = {board_id: worker.snapshot() for board_id, worker in self.server.workers.items()}
            for index, (slot, board_id) in enumerate(zip(self.server.slots, self.server.assignments)):
                row = profiles[board_id]
                state = snapshots[board_id]
                ready = state["online"] and state["web"]
                robots.append({**slot, **state, "id": board_id, "board": board_name(row),
                               "configured": bool(row["hosts"]),
                               "restart_groups": restart_groups(state),
                               "desks": competition.links(getattr(self.server, "desk_port", self.server.server_port), board_id, index),
                               "operator_url": panel_url(row, True) if ready and state["navigation"] else None,
                               "manual_url": panel_url(row, False) if ready and state["manual"] else None})
            payload = {"robots": robots, "desk_port": getattr(self.server, "desk_port", self.server.server_port),
                       "components": COMPONENTS, "restart_groups": RESTART_GROUPS,
                       "token": self.server.token,
                       "archive_url": self.server.archive_url, "slots": self.server.slots,
                       "assignments": self.server.assignments,
                       "boards": [{**connection_settings(row), "id": board_id, "label": board_name(row),
                                   "configured": bool(row["hosts"]), "online": snapshots[board_id]["online"],
                                   "host_key_alias": row["host_key_alias"]} for board_id, row in profiles.items()]}
        self.json(200, payload)

    def do_POST(self):
        if not self.local_request() or self.headers.get("Origin") != "http://" + self.headers.get("Host", ""):
            return self.error(403, "Запрос разрешён из локального пульта.")
        if self.headers.get_content_type() != "application/json":
            return self.error(415, "Ожидается запрос JSON.")
        if urlsplit(self.path).path.startswith("/competition/"):
            return competition.serve(self, post=True)
        connection_target = CONNECTION_PATH.fullmatch(self.path)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            limit = 8192 if connection_target else 1024
            if not 0 < size <= limit:
                raise ValueError()
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError()
        except (ValueError, UnicodeError):
            return self.error(400, "Некорректная команда.")
        if self.path in (hackathon.START, hackathon.RESET):
            return hackathon.serve_post(self, self.path, body)
        with self.server.assignment_lock:
            if not hmac.compare_digest(self.headers.get("X-RTK-Token", "").encode(), self.server.token.encode()):
                return self.error(403, "Настройки или сеанс изменились. Обнови страницу.")
            if self.path == "/api/assignments":
                return self.assign(body)
            if connection_target:
                return self.configure_connection(connection_target[1], body)
            target = re.fullmatch(r"/api/robots/([a-z0-9-]+)/(restart|poweroff)", self.path)
            if not target or target[1] not in self.server.assignments:
                return self.error(404, "Плата не назначена роботу.")
            if target[1] in self.server.restarting:
                return self.error(409, "Для этой платы уже выполняется команда.")
            poweroff = target[2] == "poweroff"
            fields = set(body)
            unit_request = fields == {"unit"} and isinstance(body["unit"], str)
            group_request = fields in ({"group"}, {"group", "expected_units"}) and isinstance(body["group"], str)
            expected = body.get("expected_units")
            if "expected_units" in body:
                group_request = (group_request and isinstance(expected, list)
                                 and all(isinstance(unit, str) and unit in COMPONENTS for unit in expected)
                                 and len(expected) == len(set(expected)))
            if (poweroff and body) or (not poweroff and not (group_request or unit_request)):
                return self.error(400, "Некорректная команда.")
            if group_request and body["group"] not in RESTART_GROUPS:
                return self.error(400, "Неизвестная группа компонентов.")
            self.server.restarting.add(target[1])
        try:
            if poweroff:
                ok, message = self.server.workers[target[1]].poweroff()
                self.json(200 if ok else 409, {"ok": ok, "message": message})
            elif group_request:
                ok, message = self.server.workers[target[1]].restart_group(body["group"], expected)
                self.json(200 if ok else 409, {"ok": ok, "message": message})
            else:
                self.restart(target[1], body["unit"])
        finally:
            with self.server.assignment_lock:
                self.server.restarting.discard(target[1])

    def assign(self, body):
        server = self.server
        if server.restarting:
            return self.error(409, "Дождись завершения команды для платы.")
        if set(body) != {"boards", "previous"} or not valid_assignment(body["boards"], server.by_id):
            return self.error(400, "Выбери три разные платы.")
        if body["previous"] != server.assignments:
            return self.error(409, "Назначения уже изменились. Обнови страницу.")
        if server.assignments != body["boards"]:
            if server.assignments_path:
                try:
                    save_local_json(server.assignments_path, body["boards"])
                except OSError:
                    return self.error(500, "Не удалось сохранить назначения на ноутбуке.")
            server.assignments = body["boards"]
            server.token = secrets.token_urlsafe(32)
        self.json(200, {"ok": True, "message": "Назначения плат сохранены."})

    def configure_connection(self, board_id, body):
        server = self.server
        if board_id not in server.by_id:
            return self.error(404, "Плата не найдена.")
        if server.restarting:
            return self.error(409, "Дождись завершения команды для платы.")
        if set(body) != {*CONNECTION_FIELDS, "previous"}:
            return self.error(400, "Укажи имя платы, пользователя и адреса SSH.")
        row = server.by_id[board_id]
        current = connection_settings(row)
        if body["previous"] != current:
            return self.error(409, "Настройки этой платы изменились. Открой форму заново.")
        proposed = connection_settings(body)
        if proposed != current:
            candidate = {**row, **proposed}
            try:
                validate_profiles([candidate if key == board_id else profile for key, profile in server.by_id.items()])
            except ValueError as error:
                return self.error(400, str(error))

            overrides = {**server.connection_overrides, board_id: proposed}

            def save():
                if server.connections_path is not None:
                    save_local_json(server.connections_path, overrides)

            try:
                if not server.workers[board_id].update_connection(proposed, save):
                    return self.error(409, "Отключи плату перед сменой её имени или пользователя SSH.")
            except OSError:
                return self.error(500, "Не удалось сохранить настройки связи на ноутбуке.")
            server.by_id[board_id] = candidate
            server.connection_overrides = overrides
            server.token = secrets.token_urlsafe(32)
        self.json(200, {"ok": True, "message": "Настройки связи сохранены."})

    def restart(self, board_id, unit):
        if unit not in COMPONENTS:
            return self.error(400, "Неизвестный компонент.")
        worker = self.server.workers[board_id]
        state = worker.snapshot()
        if not state["online"]:
            return self.error(409, "Связь с выбранным роботом потеряна.")
        if state["services"].get(unit) not in {"active", "inactive", "failed"}:
            return self.error(409, "Компонент отсутствует или меняет состояние.")
        ok, message = worker.restart(unit)
        self.json(200 if ok else 409, {"ok": ok, "message": message})


def board_name(profile):
    return profile.get("board") or profile["hostname"]


def valid_assignment(ids, profiles):
    return (isinstance(ids, list) and len(ids) == 3 and all(isinstance(i, str) and i in profiles for i in ids)
            and len(set(ids)) == 3)


def create_server(profiles, worker_factory=Worker, port=17900, assignments_path=None, connections_path=None):
    profiles = validate_profiles(profiles)
    path = Path(connections_path) if connections_path is not None else None
    overrides = load_connections(path, {row["id"]: row for row in profiles})
    profiles = validate_profiles([{**row, **overrides.get(row["id"], {})} for row in profiles])
    by_id = {row["id"]: row for row in profiles}
    path = Path(assignments_path) if assignments_path else None
    assigned = json.loads(path.read_text(encoding="utf-8-sig")) if path and path.exists() else list(by_id)[:3]
    if not valid_assignment(assigned, by_id):
        raise ValueError("Сохранённые назначения не соответствуют профилям плат.")
    server = FleetServer(("127.0.0.1", port), Handler)
    server.by_id = by_id
    server.slots = [{key: row[key] for key in ("label", "location")} for row in profiles[:3]]
    server.assignments = assigned
    server.assignments_path = path
    server.connections_path = Path(connections_path) if connections_path is not None else None
    server.connection_overrides = overrides
    server.assignment_lock = threading.Lock()
    server.restarting = set()
    server.token = secrets.token_urlsafe(32)
    server.archive_url = None
    server.hackathon = hackathon.Launcher(HERE.parents[1])
    server.workers = {}
    try:
        for row in profiles:
            worker = worker_factory(row)
            server.workers[row["id"]] = worker
            worker.start()
    except BaseException:
        server.server_close()
        raise
    return server


def main():
    from archive import start_archive
    parser = argparse.ArgumentParser(description="Пульт финала Кубка РТК")
    local_config = HERE.parents[1] / "tmp" / "fleet.local.json"
    parser.add_argument("--config", type=Path, default=local_config if local_config.is_file() else HERE / "robots.json")
    parser.add_argument("--port", type=int, default=17900)
    parser.add_argument("--archive-port", type=int, default=17901)
    args = parser.parse_args()
    profiles = load_profiles(args.config)
    local_ports = {row[key] for row in profiles
                   for key in ("http_port", "nav_port", "manual_port", "control_port") if key in row}
    service_ports = [args.port, args.archive_port]
    if args.port == 17900:
        service_ports.append(DESK_PORT)
    if local_ports.intersection(service_ports) or len(set(service_ports)) != len(service_ports):
        parser.error("Порты панели, архива и туннелей должны различаться.")
    state_base = (HERE.parents[1] / "tmp/fleet" if args.config.resolve() == HERE / "robots.json"
                  else args.config.with_suffix(""))
    assignments = state_base.with_name(state_base.name + ".assignments.json")
    connections = state_base.with_name(state_base.name + ".connections.json")
    with create_server(profiles, port=args.port, assignments_path=assignments, connections_path=connections) as server:
        desk = None
        if args.port == 17900:
            try:
                desk = start_listener(server, Handler)
                server.desk_port = DESK_PORT
            except OSError as error:
                print(f"Отдельный порт пульта {DESK_PORT} занят: {error}", flush=True)
        try:
            archive = start_archive(args.archive_port)
        except OSError as error:
            print(f"Архив недоступен: {error}", flush=True)
            archive = None
        try:
            if archive:
                server.archive_url = archive.url
            print(f"Кубок РТК — http://127.0.0.1:{server.server_port}/", flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if desk:
                desk.shutdown()
                desk.server_close()
            if archive:
                archive.shutdown()
                archive.server_close()


if __name__ == "__main__":
    main()
