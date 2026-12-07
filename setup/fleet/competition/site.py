"""Competition desks use local Lichtblick assets and each board's existing SSH tunnels."""
from functools import lru_cache
import hashlib
import html
from http.client import HTTPConnection, HTTPException
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
from urllib.parse import parse_qs, urlencode, urlsplit

from .layouts import LAYOUTS, make_layout
from .camera_lidar import patch_camera_lidar
from .odometry_desk import PORT_BY_BOARD, add_odometry, serve_odometry
from .pi_route import PI_ROUTE_PORT, serve_pi_route


HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("RTK_LICHTBLICK_DIR", HERE.parents[2] / "vendor/rtk-lichtblick")).resolve()
TITLES = {"city": "Мегаполис", "snow": "Ледяной вызов"}
SLOT_ROLES = (("city",), ("snow",), ("city", "snow"))
PATH = re.compile(r"/competition/([a-z][a-z0-9-]{0,39})/(city|snow)/((?:[A-Za-z0-9_.-]*|odometry/(?:state|mark|reset)?|robot-media/(?:status|led|play)|pi-route/(?:status|start|stop)))\Z")
TELEOP_HASH = "b8acc2afc4912baf13c3477c3fa3d2b37adae118d1842304a0f9e3cc4e4336e8"


def links(port, board, slot):
    base = f"http://127.0.0.1:{port}/competition/{board}/"
    return {role: base + role + "/" for role in SLOT_ROLES[slot]}


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def pause_background_streams(bundle):
    """Keep live sensor traffic out of the Foxglove connection while the desk is hidden."""
    for before, after in (
        (b'class jx{',
         b'const rtkLiveStreams=new Set(["/s1/camera/video","/s1/camera/preview","/scan","/navigation/scan"]);'
         b'class jx{#rtkRequested=[];#rtkVisibility=()=>this.setSubscriptions(this.#rtkRequested);'),
        (b'this.#I={sourceId:this.#e,parameters:{url:this.#t}},this.#se()}',
         b'this.#I={sourceId:this.#e,parameters:{url:this.#t}},this.#se();'
         b'document.addEventListener("visibilitychange",this.#rtkVisibility)}'),
        (b'close(){this.#c=!0,this.#n?.close()',
         b'close(){document.removeEventListener("visibilitychange",this.#rtkVisibility);this.#c=!0,this.#n?.close()'),
        (b'setSubscriptions(t){const n=new Set(t.map(({topic:i})=>i))',
         b'setSubscriptions(t){this.#rtkRequested=t;const n=new Set(t.map(({topic:i})=>i));'
         b'if(document.hidden)for(const topic of rtkLiveStreams)n.delete(topic)'),
        (b'#_(){if(this.#n)for(const t of this.#E){const n=this.#T.get(t);',
         b'#_(){if(this.#n)for(const t of this.#E){'
         b'if(document.hidden&&rtkLiveStreams.has(t))continue;const n=this.#T.get(t);'),
    ):
        if bundle.count(before) != 1:
            raise ValueError("Unexpected archived Foxglove player")
        bundle = bundle.replace(before, after)
    return bundle


@lru_cache(maxsize=1)
def assets():
    page = (ROOT / "navigation.html").read_bytes()
    main = re.search(rb'src="(main\.[0-9a-f]{20}\.js)"', page)[1].decode()
    loader = (ROOT / main).read_bytes()
    original = (ROOT / ("6879." + TELEOP_HASH[:20] + ".js")).read_bytes()
    if hashlib.sha256(original).hexdigest() != TELEOP_HASH:
        raise ValueError("Unexpected archived Teleop version")
    current = (HERE.parents[1] / "ros_robot/teleop_patch.js").read_text(encoding="utf-8")
    clock = current[current.index("function rtkSetup(context)"):current.index("function rtkKeyboard(")]
    clock = clock.replace("fetch('/robot-time'", "fetch('robot-time'")
    if "context.rtkSyncClock" not in clock or "fetch('robot-time'" not in clock:
        raise ValueError("Missing supported robot clock synchronization")
    clock = clock.replace("  return sync();", """  context.rtkRobotNowMs = () => context.rtkClockReady()
    ? clock.unix + performance.now() - clock.midpoint : undefined;
  return sync();""")
    helpers = "\n".join((clock, (HERE / "task-controls.js").read_text(encoding="utf-8"),
                         (HERE / "field-map.js").read_text(encoding="utf-8"),
                         (HERE / "inspection.js").read_text(encoding="utf-8"),
                         (HERE / "telemetry.js").read_text(encoding="utf-8"),
                         (HERE / "control-link.js").read_text(encoding="utf-8"),
                         (HERE / "drive.js").read_text(encoding="utf-8")))
    content = original.decode()
    start = content.index("function rtkNavigationKeyboard(")
    end = content.index("function Y(e,n)", start)
    init = "function Y(e,n){rtkSetup(n);"
    if content.count(init) != 1:
        raise ValueError("Unexpected Teleop initializer")
    initializers = ("function Y(e,n){const taskRole=n.initialState?.rtkTaskRole;"
                    "if(taskRole==='city'||taskRole==='snow'||taskRole==='snow-field'||n.initialState?.rtkInspection===true)"
                    "return (0,H.k)(t.jsx(f.n,{onError:e,children:taskRole==='city'"
                    "?t.jsx(rtkCitySensorsPanel,{context:n}):t.jsx(rtkInspectionPanel,{context:n,withReset:taskRole!=='snow-field',showField:taskRole==='snow-field'})}),n.panelElement);"
                    "rtkDeskSetup(n);")
    patched = (content[:start] + helpers + "\n" + content[end:].replace(init, initializers)).encode()
    before = b'n.watch("topics"),n.watch("colorScheme"),n.onRender=(s,p)=>{'
    after = (b'n.watch("topics"),n.watch("services"),n.watch("colorScheme"),n.watch("currentFrame"),'
             b'n.subscribe([{topic:"/s1/battery"},{topic:"/diagnostics"},{topic:"/mapping/map"},{topic:"/navigation/status"}]),n.onRender=(s,p)=>{'
             b'rtkDeskTelemetry(n,s.currentFrame);n.rtkOnMappingFrame?.(s.currentFrame);'
             b'if(s.services && s.services!==n.rtkServices){n.rtkServices=s.services;n.rtkOnServices?.(s.services);}')
    if patched.count(before) != 1:
        raise ValueError("Unexpected Teleop render hook")
    patched = patched.replace(before, after)
    digest = hashlib.sha256(patched).hexdigest()[:20]
    slot = f'6879:"{TELEOP_HASH[:20]}"'.encode()
    if loader.count(slot) != 1:
        raise ValueError("Unexpected archived Lichtblick chunk index")
    loader = loader.replace(slot, f'6879:"{digest}"'.encode())
    image_slot, = re.findall(rb'3085:"([a-f0-9]{20})"', loader)
    image_name = f"3085.{image_slot.decode()}.js"
    image = (ROOT / image_name).read_bytes()
    clock_path = b"fetch('/robot-time'"
    if b"RtkCameraFreshness" not in image or image.count(clock_path) != 2:
        raise ValueError("Unexpected archived Image clock probes")
    image = image.replace(clock_path, b"fetch('robot-time'")
    image = patch_camera_lidar(image)
    image_hash = hashlib.sha256(image).hexdigest()[:20]
    loader = loader.replace(b'3085:"' + image_slot + b'"', f'3085:"{image_hash}"'.encode())
    language_name = "2132.16366d0f748dd7445cb0.js"
    language = (ROOT / language_name).read_bytes()
    for before, after in (
        (b'imageTopicDNE:"Image topic does not exist."', 'imageTopicDNE:"Камера ещё не подключена."'),
        (br'waitingForImages:"Waiting for image messages\u2026"', 'waitingForImages:"Ждём видеопоток с камеры…"'),
    ):
        if language.count(before) != 1:
            raise ValueError("Unexpected Lichtblick camera messages")
        language = language.replace(before, after.encode())
    language = pause_background_streams(language)
    language_hash = hashlib.sha256(language).hexdigest()[:20]
    original_slot = b'2132:"16366d0f748dd7445cb0"'
    if loader.count(original_slot) != 1:
        raise ValueError("Unexpected Lichtblick application chunk")
    loader = loader.replace(original_slot, f'2132:"{language_hash}"'.encode())
    main_name = "main." + hashlib.sha256(loader).hexdigest()[:20] + ".js"
    data = {main_name: loader, "6879." + digest + ".js": patched, "2132." + language_hash + ".js": language}
    data[f"3085.{image_hash}.js"] = image
    old_layout = json.loads((ROOT / "rtk-field-navigation-layout-v6.json").read_bytes())
    for role, filename in LAYOUTS.items():
        data[filename] = json_bytes(make_layout(old_layout, role))
    for name in ("desk.css", "session.js"):
        data[name] = (HERE / name).read_bytes()
    return main_name, data


@lru_cache(maxsize=8)
def board_layout(role, use_relay, use_preview=False):
    raw = assets()[1][LAYOUTS[role]]
    if not use_relay and not use_preview:
        return raw
    layout = json.loads(raw)
    if use_relay and role == "city":
        # On a stock field Pi the relay publishes C1 scans in the navigation frame.
        lidar = layout["configById"]["3D!c1"]
        lidar["followTf"] = "nav_laser"
        lidar["topics"] = {"/navigation/scan": lidar["topics"]["/scan"]}
    if use_preview:
        layout["configById"]["Image!camera"]["imageMode"]["imageTopic"] = "/s1/camera/preview"
    return json_bytes(layout)


def upstream(port, method, path, body=None, headers=None, limit=24000, timeout=3):
    conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read(limit)
    finally:
        conn.close()


def start_operator(profile):
    # Use the same signed launcher form as a direct operator visit.
    host = f"127.0.0.1:{profile['http_port']}"
    path = "/navigation.html?" + urlencode({
        "ds": "foxglove-websocket", "ds.url": f"ws://127.0.0.1:{profile['nav_port']}",
        "layoutUrl": f"http://{host}/rtk-field-navigation-layout-v6.json",
    })
    status, form = upstream(profile["http_port"], "GET", path)
    token = re.search(rb'<input\b[^>]*\bname="token"\s+value="([A-Za-z0-9_-]+)"', form)
    if status != 200 or token is None:
        return False
    status, _ = upstream(profile["http_port"], "POST", path,
                         urlencode({"token": token[1].decode()}),
                         {"Origin": "http://" + host, "Sec-Fetch-Site": "same-origin",
                          "Content-Type": "application/x-www-form-urlencoded"}, limit=1)
    return status == 200


def mime(name):
    if name.endswith(".js"):
        return "text/javascript"
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def serve(handler, *, post=False):
    match = PATH.fullmatch(urlsplit(handler.path).path)
    if not match:
        return handler.error(404, "Пульт не найден.")
    board_id, role, name = match.groups()
    fleet = getattr(handler.server, "fleet", handler.server)
    with fleet.assignment_lock:
        if board_id not in fleet.assignments:
            return handler.error(409, "Назначение платы изменилось. Открой пульт из списка роботов.")
        slot = fleet.assignments.index(board_id)
        if role not in SLOT_ROLES[slot]:
            return handler.error(409, "Этому роботу назначена другая задача.")
        profile = fleet.by_id[board_id].copy()
        label = fleet.slots[slot]["label"]
        state = fleet.workers[board_id].snapshot()
    host = handler.headers["Host"]
    origin = "http://" + host
    bridge = f"ws://127.0.0.1:{profile['nav_port']}"
    control_port = profile.get("control_port")
    control = f"ws://127.0.0.1:{control_port}/" if control_port else ""
    control_ros = "humble" if board_id == "rdk-x5" else "lyrical"
    base = f"{origin}/competition/{board_id}/{role}/"
    odometry_port = profile.get("odometry_port", PORT_BY_BOARD.get(board_id))
    if odometry_port and name.startswith("odometry/"):
        return serve_odometry(handler, name, post, upstream, odometry_port)
    robot_media = role == "snow" and board_id == "pi-1"
    media_port = profile.get("media_port", 18796)
    if name.startswith("pi-route/"):
        if not robot_media:
            return handler.error(404, "Маршрут доступен только на снежном пульте.")
        return serve_pi_route(handler, name, post, upstream, origin,
                              port=profile.get("route_port", PI_ROUTE_PORT))
    if robot_media and name == "robot-media/status" and not post:
        ready = False
        if state["online"]:
            try:
                status, _ = upstream(media_port, "GET", "/status", limit=256, timeout=1)
                ready = status == 200
            except (OSError, HTTPException):
                pass
        return handler.json(200, {"ready": ready})
    if robot_media and name.startswith("robot-media/"):
        if not post or handler.headers.get("Origin") != origin:
            return handler.error(403, "Открой управление DJI из снежного пульта.")
        led = name == "robot-media/led"
        content_type, limit = ("text/plain", 6) if led else ("audio/wav", 1_500_000)
        try:
            size = int(handler.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if not 0 < size <= limit or handler.headers.get_content_type() != content_type:
            return handler.error(400, "Некорректный размер или формат.")
        body = handler.rfile.read(size)
        if len(body) != size:
            return handler.error(400, "Данные переданы не полностью.")
        try:
            status, reply = upstream(media_port, "POST", "/led" if led else "/play", body,
                                     {"Content-Type": content_type}, timeout=10)
        except (OSError, HTTPException):
            return handler.error(503, "Модуль звука и подсветки DJI недоступен.")
        return handler.send_body(status, reply, "application/json")
    if post:
        if (name != "connect" or handler.headers.get("Origin") != origin
                or handler.headers.get("Content-Type") != "application/json"
                or handler.headers.get("Content-Length") != "2" or handler.rfile.read(2) != b"{}"):
            return handler.error(403, "Открой пульт из списка роботов.")
        if not state["online"] or not state["navigation"]:
            return handler.error(503, "Ожидаем подключения платы.")
        try:
            if not start_operator(profile):
                return handler.error(503, "Загрузчик робота не подтвердил запуск служб.")
        except (OSError, HTTPException):
            return handler.error(503, "Нет ответа от загрузчика робота.")
        return handler.json(200, {"ok": True})
    if name == "state":
        return handler.json(200, {"online": state["online"], "web": state["web"], "navigation": state["navigation"],
                                  "launcher": state["services"].get("rtk-navigation-autostart.service"),
                                  "bridge": state["services"].get("rtk-navigation-browser.service") == "active"})
    if name == "robot-time":
        if state["online"]:
            try:
                status, raw = upstream(profile["http_port"], "GET", "/robot-time", limit=256)
                if status == 200 and isinstance(json.loads(raw).get("unix"), (int, float)):
                    return handler.send_body(200, raw, "application/json")
            except (OSError, HTTPException, AttributeError, ValueError):
                pass
        return handler.error(503, "Ожидаем часы платы.")
    main, generated = assets()
    layout_data = board_layout(role, profile["id"] != "rdk-x5", profile.get("video_preview") is True)
    if not name:
        params = {"ds": "foxglove-websocket", "ds.url": bridge, "layoutUrl": base + LAYOUTS[role]}
        if parse_qs(urlsplit(handler.path).query) != {key: [v] for key, v in params.items()}:
            handler.send_response(302)
            handler.send_header("Location", base + "?" + urlencode(params, safe=":/"))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Length", "0")
            return handler.end_headers()
        default = layout_data.decode().replace("<", "\\u003c")
        title = html.escape(TITLES[role])
        html_page = f"""<!doctype html><html lang="ru" data-role="{role}" data-board="{board_id}" data-control="{control}" data-control-ros="{control_ros}" data-media="http://127.0.0.1:{profile['http_port']}">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · {html.escape(label)}</title><link rel="stylesheet" href="desk.css">
<script>global=globalThis;globalThis.LICHTBLICK_SUITE_DEFAULT_LAYOUT={default};</script>
<script defer src="session.js"></script><script defer src="{main}"></script></head>
<body><header id="competition-header"><a class="back" href="/">← Роботы</a><h1>{title}</h1>
<span class="board">{html.escape(label)}</span><span id="desk-telemetry"></span><span id="competition-state" role="status" data-tone="waiting">Подключение…</span></header>
<div id="root"></div></body></html>"""
        policy = ("default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; "
                  f"connect-src 'self' {bridge} {control} blob:; img-src 'self' data: blob:; "
                  "style-src 'self' 'unsafe-inline'; font-src 'self' data:; media-src 'self' blob:; "
                  "worker-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        page = html_page.encode()
        if odometry_port:
            page = add_odometry(page)
        if robot_media:
            fragment = (HERE / "robot-media.html").read_bytes()
            page = page.replace(b"</body>", fragment + b"</body>", 1)
        return handler.send_body(200, page, "text/html", policy=policy)
    if name in LAYOUTS.values() and name != LAYOUTS[role]:
        return handler.error(404, "Раскладка другой задачи.")
    if name == LAYOUTS[role]:
        return handler.send_body(200, layout_data, "application/json")
    if name in generated:
        return handler.send_body(200, generated[name], mime(name))
    # No recordings, raw source maps, historical layouts or arbitrary filesystem paths.
    path = ROOT / name
    if (path.suffix not in {".js", ".css", ".wasm", ".png", ".ico", ".ttf", ".woff", ".woff2", ".svg"}
            or not path.is_file()):
        return handler.error(404, "Файл не найден.")
    handler.send_response(200)
    handler.send_header("Content-Type", mime(name))
    handler.send_header("Content-Length", str(path.stat().st_size))
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    with path.open("rb") as stream:
        shutil.copyfileobj(stream, handler.wfile)
