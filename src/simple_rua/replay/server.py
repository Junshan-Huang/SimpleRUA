"""Local read-only viewer."""
import errno
import json
import os
import re
import threading
from pathlib import Path


def _owner_gone(owner):
    if owner is None:
        return False
    if os.name != "nt":
        return os.getppid() != owner
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x00100000, False, int(owner))
    if not handle:
        return True
    try:
        return kernel32.WaitForSingleObject(handle, 0) != 0x102
    finally:
        kernel32.CloseHandle(handle)


def serve(port, library, *, owner=None, run=None):
    """Serve recordings and the live page on the first free port. Stop when the owner process ends."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qsl, unquote, urlsplit

    from .live import Follower

    library = library.resolve()
    run = Path(run).resolve() if run else None
    follower = Follower(library, run)

    def albums():
        candidates = [run] if run else library.iterdir()
        return sorted((p for p in candidates if re.fullmatch(r"[\w-]+", p.name)
                       and not p.is_symlink() and (p / "video/replay/index.json").is_file()),
                      reverse=True)

    class Player(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.do_GET(head=True)

        def log_request(self, code="-", size="-"):
            if not self.path.startswith("/live/"):  # The live page polls several times a second.
                super().log_request(code, size)

        def do_GET(self, head=False):
            url = urlsplit(self.path)
            path = url.path
            if self.headers.get("Host", "").split(":")[0] not in {"localhost", "127.0.0.1"}:
                return self.send_error(403)
            if path.startswith("/live/"):
                try:
                    found = follower.get(unquote(path[6:]), dict(parse_qsl(url.query)))
                except (OSError, ValueError, KeyError, TypeError):
                    # A recording may be moved or incomplete between reads.
                    return self.send_error(404)
                if found is None:
                    return self.send_error(404)
                data, mime, after = found
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                if after is not None:
                    self.send_header("X-Fragment", str(after))
                self.end_headers()
                if not head:
                    try:
                        self.wfile.write(data)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return
            if path == "/runs":
                data = json.dumps([p.name for p in albums()]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if not head:
                    self.wfile.write(data)
                return
            if path in ("/", "/live"):
                file = Path(__file__).with_name("live.html" if path == "/live" else "index.html")
            else:
                run_name, _, name = path[1:].partition("/")
                run_name = unquote(run_name)
                if not re.fullmatch(r"[\w-]+", run_name):
                    return self.send_error(404)
                base = library / run_name
                if base not in albums():
                    return self.send_error(404)
                if name == "scene.mp4":
                    file = base / "video" / name
                elif re.fullmatch(r"(start|goal|step-\d+|look-\d+)\.png", name):
                    file = base / "obs" / name
                elif re.fullmatch(r"index\.json|2x\.mp4|view-\d+\.png", name):
                    file = base / "video/replay" / name
                else:
                    return self.send_error(404)
                if file.resolve() != file or not file.is_file():
                    return self.send_error(404)

            mime = {".html": "text/html; charset=utf-8", ".json": "application/json",
                    ".png": "image/png", ".mp4": "video/mp4"}
            with file.open("rb") as f:
                size = f.seek(0, 2)
                lo, hi = 0, size-1
                partial = self.headers.get("Range")
                if partial:
                    m = re.fullmatch(r"bytes=(\d*)-(\d*)", partial)
                    if not m or not any(m.groups()):
                        return self.send_error(416)
                    a, b = m.groups()
                    lo = int(a) if a else max(0, size-int(b))
                    hi = min(int(b), hi) if a and b else hi
                    if lo > hi:
                        return self.send_error(416)
                self.send_response(206 if partial else 200)
                if partial:
                    self.send_header("Content-Range", f"bytes {lo}-{hi}/{size}")
                self.send_header("Content-Type", mime[file.suffix])
                self.send_header("Content-Length", str(hi-lo+1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.end_headers()
                if not head:
                    f.seek(lo)
                    try:
                        while f.tell() <= hi:
                            self.wfile.write(f.read(min(hi+1-f.tell(), 256*1024)))
                    except (BrokenPipeError, ConnectionResetError):
                        return  # The browser cancelled this range during a seek.

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = os.name != "nt"

        def service_actions(self):
            if _owner_gone(owner):
                threading.Thread(target=self.shutdown, daemon=True).start()

    ports = [port, 0] if owner is not None else [port]
    for port in ports:
        try:
            server = Server(("127.0.0.1", port), Player)
            break
        except OSError as error:
            busy = error.errno in (errno.EADDRINUSE, 10048) or getattr(error, "winerror", None) == 10048
            if not busy or port == ports[-1]:
                raise
    with server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Live view {url}live" if owner is not None else f"{url}\n{url}live", flush=True)
        server.serve_forever()
