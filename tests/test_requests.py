"""Offline model telemetry. No credentials, external API or simulator."""
import json
from pathlib import Path
import tempfile
import unittest

from simple_rua.agents import HARNESSES, ModelRequest
from simple_rua.agents.codex_timing import requests, select
from simple_rua.recording.requests import export_requests, summarize


def span(name, sid, parent, start, end, **fields):
    return dict(name=name, trace="trace", span=sid, parent=parent, start=start, end=end,
                usage=fields.get("usage", {}), model=fields.get("model"))


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.trace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.outer = span("try_run_sampling_request", "a", None, 100, 500, model="test")
        self.send = span("stream_request", "b", "a", 120, 150)
        self.recv = span("receiving_stream", "c", "a", 160, 490)
        self.usage = span("handle_responses", "d", "c", 195, 205,
                          usage=dict(input_tokens=21, output_tokens=9, reasoning_output_tokens=4))

    def batch(self, *records):
        with (self.trace / "codex-timing.jsonl").open("a") as f:
            print(json.dumps(dict(wall_ns=800, mono_ns=1800, records=records)), file=f)

    def test_tool_tail_excluded_and_native_totals_verified(self):
        self.batch(self.usage, self.send, dict(signal="completed", at=200))
        self.batch(self.recv, self.outer, self.usage, dict(signal="arguments", at=180),
                   dict(signal="arguments", at=181), dict(signal="completed", at=201))
        native = dict(type="turn.completed", usage=self.usage["usage"])
        (self.trace / "codex.jsonl").write_text(json.dumps(dict(event=native)))
        summary = export_requests(HARNESSES["codex"], self.trace, self.trace, pid=17)
        row = json.loads((self.trace / "model_requests.jsonl").read_text())
        self.assertEqual((row["start_ns"], row["end_ns"]), (1120, 1200))
        self.assertEqual((row["model"], row["pid"], row["status"]), ("test", 17, "completed"))
        self.assertEqual(row["points"]["sampling_end"], 1500)
        self.assertEqual(row["points"]["arguments"], 1180)
        self.assertEqual(summary["status"], "verified")
        self.assertEqual(summary["completed_totals"], self.usage["usage"])

    def test_interrupted_and_unlinked_evidence(self):
        self.batch(self.send, self.usage, dict(signal="completed", at=200))
        first, orphan = requests(self.trace)
        self.assertEqual(first.status, "partial")
        self.assertIsNone(first.end_ns)
        self.assertEqual(orphan.status, "unlinked_usage")
        self.assertEqual(orphan.usage, self.usage["usage"])
        self.assertEqual(summarize([first, orphan], [])["completed_totals"], {})

    def test_ambiguous_signal_is_not_assigned(self):
        self.batch(self.outer, self.send, dict(signal="completed", at=220),
                   span("try_run_sampling_request", "other", None, 160, 400),
                   span("stream_request", "dispatch", "other", 170, 190))
        first, second = requests(self.trace)
        self.assertIsNone(first.end_ns)
        self.assertIsNone(second.end_ns)

    def test_multiple_dispatches_keep_separate_boundaries(self):
        self.batch(self.outer, self.send, dict(signal="failed", at=160),
                   span("stream_request", "retry", "a", 166, 170),
                   self.recv, self.usage, dict(signal="completed", at=201))
        first, second = requests(self.trace)
        self.assertEqual((first.status, first.end_ns, first.usage), ("failed", 1160, {}))
        self.assertEqual((second.status, second.end_ns, second.usage), ("completed", 1201, self.usage["usage"]))
        self.assertNotEqual(first.id, second.id)

    def test_otel_whitelist_and_explicit_zero(self):
        attrs = [dict(key="gen_ai.usage.cache_write.input_tokens", value=dict(intValue="0")),
                 dict(key="model", value=dict(stringValue="known")),
                 dict(key="secret", value=dict(stringValue="sensitive"))]
        raw = dict(name="try_run_sampling_request", traceId="t", spanId="s", attributes=attrs,
                   startTimeUnixNano="11", endTimeUnixNano="12")
        row, = select(dict(resourceSpans=[dict(scopeSpans=[dict(spans=[raw])])]))
        self.assertEqual(row["model"], "known")
        self.assertEqual(row["usage"], {"cache_write_input_tokens": 0})
        self.assertNotIn("sensitive", json.dumps(row))

    def test_mismatch_missing_and_duplicate(self):
        usage = dict(input_tokens=10, output_tokens=2)
        row = ModelRequest("x", 10, 20, usage=usage, status="completed")
        self.assertEqual(summarize([row], [])["status"], "unverified")
        self.assertEqual(summarize([], [usage])["status"], "unavailable")
        self.assertEqual(summarize([row], [dict(usage, output_tokens=3)])["status"], "mismatch")
        partial = ModelRequest("y", 50, 60, usage={"input_tokens": 4}, status="completed")
        self.assertEqual(summarize([row, partial], [usage])["status"], "partial")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            summarize([row, row], [usage])
