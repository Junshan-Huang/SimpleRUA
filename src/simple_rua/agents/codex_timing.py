"""Per-episode, loopback-only OTLP/JSON receiver. Never persist raw OTLP bodies."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import secrets
import threading
import time

from .base import ModelRequest

SPANS = {"try_run_sampling_request", "stream_request", "receiving_stream", "handle_responses"}
COUNTS = {"gen_ai.usage.input_tokens": "input_tokens",
          "gen_ai.usage.cache_read.input_tokens": "cached_input_tokens",
          "gen_ai.usage.output_tokens": "output_tokens",
          "codex.usage.reasoning_output_tokens": "reasoning_output_tokens"}
SIGNALS = {"response.created": "created", "response.output_text.delta": "text",
           "response.function_call_arguments.delta": "arguments",
           "response.function_call_arguments.done": "arguments_ready",
           "response.custom_tool_call_input.delta": "arguments",
           "response.custom_tool_call_input.done": "arguments_ready",
           "response.output_item.done": "item_ready", "response.completed": "completed"}


def select(packet):
    for resource in packet.get("resourceSpans", []):
        for scope in resource["scopeSpans"]:
            for span in scope["spans"]:
                if span["name"] not in SPANS:
                    continue
                usage = {COUNTS[v["key"]]: int(v["value"]["intValue"])
                         for v in span["attributes"] if v["key"] in COUNTS}
                yield dict(name=span["name"], trace=span["traceId"], span=span["spanId"],
                           parent=span.get("parentSpanId"), start=int(span["startTimeUnixNano"]),
                           end=int(span["endTimeUnixNano"]), usage=usage)
    for resource in packet.get("resourceLogs", []):
        for scope in resource["scopeLogs"]:
            for record in scope["logRecords"]:
                kind = next((a["value"].get("stringValue") for a in record["attributes"]
                             if a["key"] == "event.kind"), None)
                if kind in SIGNALS:
                    yield dict(signal=SIGNALS[kind], at=int(record["observedTimeUnixNano"]))


@contextmanager
def collector(trace):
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

    with HTTPServer(("127.0.0.1", 0), Sink) as server, (trace/"codex-timing.jsonl").open("x") as stream:
        thread = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{route}"
        finally:
            server.shutdown()
            thread.join()
            if errors:
                raise RuntimeError("Invalid Codex timing export") from errors[0]


def requests(trace):
    """Link spans by OTLP IDs. Delta logs have no ID: accept only unambiguous windows."""
    spans, signals = {}, []
    path = trace / "codex-timing.jsonl"
    if not path.exists():
        return
    with path.open() as stream:
        for line in stream:
            batch = json.loads(line)
            for row in batch["records"]:
                if "signal" in row:
                    signals.append(row)
                else:
                    row["offset"] = batch["mono_ns"] - batch["wall_ns"]
                    spans[row["trace"], row["span"]] = row
    results = {}
    for key, row in spans.items():
        if row["name"] == "try_run_sampling_request":
            results[key] = dict(id="/".join(key), start_ns=row["start"]+row["offset"],
                                end_ns=row["end"]+row["offset"], usage={}, points={})
    for key, row in spans.items():
        parent = spans.get((key[0], row["parent"]))
        if row["name"] == "handle_responses" and parent:
            parent = spans.get((key[0], parent["parent"]))
        if not parent:
            continue
        root = (key[0], parent["span"])
        if root not in results:
            continue
        req = results[root]
        if row["name"] == "stream_request":
            req["points"]["dispatch"] = row["start"]+parent["offset"]
        elif row["name"] == "handle_responses" and row["usage"]:
            req["usage"] = row["usage"]
            req["points"]["usage"] = row["end"]+parent["offset"]
    for point in sorted(signals, key=lambda s: s["at"]):
        hits = [k for k in results if spans[k]["start"] <= point["at"] <= spans[k]["end"]]
        if len(hits) == 1:
            key = hits[0]
            results[key]["points"].setdefault(point["signal"], point["at"]+spans[key]["offset"])
    for result in sorted(results.values(), key=lambda s: s["start_ns"]):
        yield ModelRequest(**result)
