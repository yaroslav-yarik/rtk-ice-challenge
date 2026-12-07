"""Serve only the recorded Lichtblick distribution and the small inspection report."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import mimetypes
from pathlib import Path
import re
import shutil
import threading
from urllib.parse import urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[2] / "recordings/2026-10-31/pi/var/www/rtk-lichtblick"
REPORT = "rtk-inspection-report-20261031.mcap"
LAYOUT = "rtk-field-navigation-layout-v6.json"


class ArchiveHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_HEAD(self):
        self.serve(False)

    def do_GET(self):
        self.serve(True)

    def serve(self, include_body):
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            return self.send_error(403)
        name = urlsplit(self.path).path.removeprefix("/")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name) or name not in self.server.assets:
            return self.send_error(404)
        path = ROOT / name
        with path.open("rb") as source:
            size = path.stat().st_size
            start, end = 0, size - 1
            span = self.headers.get("Range")
            if span:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", span)
                if match and (match[1] or match[2]) and len(span) < 64:
                    if match[1]:
                        start = int(match[1])
                        end = min(end, int(match[2])) if match[2] else end
                    else:
                        start = max(0, size - int(match[2]))
                else:
                    start = size
                if not 0 <= start <= end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
            self.send_response(206 if span else 200)
            if span:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
            # Lichtblick uses blob workers for local user scripts and WASM for MCAP.
            origin = f"http://127.0.0.1:{self.server.server_port}"
            self.send_header("Content-Security-Policy", f"default-src 'self' blob: data:; connect-src {origin} blob: data:; script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; style-src 'self' 'unsafe-inline'; worker-src 'self' blob:; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
            self.end_headers()
            if include_body:
                source.seek(start)
                if span:
                    remaining = end - start + 1
                    while remaining:
                        chunk = source.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                else:
                    shutil.copyfileobj(source, self.wfile)


class ArchiveServer(ThreadingHTTPServer):
    allow_reuse_address = False


def start_archive(port):
    if not all((ROOT / name).is_file() for name in (REPORT, LAYOUT, "navigation.html")):
        return None
    with (ROOT / REPORT).open("rb") as report:
        if report.read(8) != b"\x89MCAP0\r\n":
            return None
    server = ArchiveServer(("127.0.0.1", port), ArchiveHandler)
    # Only the published application bundle, its layout and the inspection-only bag.
    server.assets = {p.name for p in ROOT.iterdir() if p.is_file() and
                     (p.suffix in {".js", ".wasm", ".png", ".ico", ".ttf"} or
                      p.name in {"navigation.html", REPORT, LAYOUT})}
    origin = f"http://127.0.0.1:{server.server_port}"
    server.url = origin + "/navigation.html?" + urlencode({
        "ds": "remote-file", "ds.url": f"{origin}/{REPORT}", "layoutUrl": f"{origin}/{LAYOUT}",
    }, safe=":/")
    threading.Thread(target=server.serve_forever, name="archive", daemon=True).start()
    return server
