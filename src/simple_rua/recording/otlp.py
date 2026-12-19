"""Per-episode, loopback-only OTLP/JSON receiver. Never persist raw OTLP bodies."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import secrets
import threading
import time


@contextmanager
def collector(path, select):
    route = "/" + secrets.token_hex(16)
    errors = []

    class Sink(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path not in (route+"/logs", route+"/traces"):
                self.send_error(404)
                return
            try:
                self.connection.settimeout(5)
                n = int(self.headers["Content-Length"])
                if not 0 < n <= 32 << 20:
                    raise ValueError("Unexpected OTLP payload size")
                rows = list(select(json.loads(self.rfile.read(n))))
                if rows:
                    a = time.monotonic_ns()
                    wall = time.time_ns()
                    b = time.monotonic_ns()
                    print(json.dumps(dict(mono_ns=(a+b)//2, wall_ns=wall, skew_ns=b-a,
                                          records=rows), separators=(",", ":")), file=stream, flush=True)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")
            except Exception as exc:
                errors.append(exc)
                self.send_error(400)

    with HTTPServer(("127.0.0.1", 0), Sink) as server, path.open("x") as stream:
        thread = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{route}"
        finally:
            server.shutdown()
            thread.join()
            if errors:
                raise RuntimeError("Invalid OTLP export") from errors[0]
