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

    def native(self, adapter, *events):
        with (self.trace / "agent.jsonl").open("w") as stream:
            for i, event in enumerate(events, 1):
                print(json.dumps(dict(mono_ns=i, event=event)), file=stream)
        return export_requests(HARNESSES[adapter], self.trace, self.trace)

    def claude_batch(self, *records):
        with (self.trace / "claude-timing.jsonl").open("a") as stream:
            print(json.dumps(dict(wall_ns=800, mono_ns=1800, records=records)), file=stream)

    def test_claude_attempt_timing_and_redaction(self):
        from simple_rua.agents.claude_timing import select
        attrs = [dict(key=k, value=dict(stringValue=v)) for k, v in (
            ("request_id", "req"), ("attempt", "2"), ("ttft_ms", "54"), ("prompt", "secret"))]
        span = dict(name="claude_code.llm_request", traceId="t", spanId="s", attributes=attrs,
                    startTimeUnixNano="100", endTimeUnixNano="300",
                    events=[dict(name="gen_ai.request.attempt", timeUnixNano=t) for t in ("105", "155")])
        packet = dict(resourceSpans=[dict(scopeSpans=[dict(spans=[span, dict(span, name="other")])])])
        raw, = select(packet)
        self.assertNotIn("secret", json.dumps(raw))
        self.claude_batch(raw, raw)

        def event(kind, **kw):
            return dict(type="stream_event", api_message_id="m", event=dict(type=kind, **kw))

        msg = dict(id="m", usage=dict(input_tokens=2, output_tokens=0))
        arg = event("content_block_delta", delta=dict(type="input_json_delta", partial_json="{}"))
        result = self.native("claude", dict(type="system", subtype="status", status="requesting"),
                             event("message_start", message=msg), arg, arg,
                             dict(type="assistant", message=msg, request_id="req"),
                             event("message_delta", usage=dict(output_tokens=19)), event("message_stop"),
                             dict(type="result", usage=dict(input_tokens=2, output_tokens=19)))
        self.assertEqual(result["status"], "verified")
        self.assertEqual((result["timed"], result["with_sampling"], result["with_output_delta"]), (1, 1, 1))
        row, = HARNESSES["claude"].model_requests(self.trace)
        self.assertEqual((row.start_ns, row.end_ns, row.attempts, row.ttft_ms), (1100, 1300, 2, 54))
        self.assertEqual(row.timing_source, "claude_code.llm_request")
        self.assertEqual(row.points["attempt_2"], 1155)
        self.assertEqual((row.points["receipt"], row.points["arguments"], row.points["stop"]), (2, 3, 7))

    def test_claude_cancelled_unknown_and_pending(self):
        from simple_rua.agents.claude_timing import select
        attrs = [dict(key=k, value=dict(stringValue=v)) for k, v in (
            ("event.name", "api_request"), ("request_id", "req"), ("request_status", "cancelled"),
            ("error", "secret"))]
        log = dict(attributes=attrs, timeUnixNano="400")
        record, = select(dict(resourceLogs=[dict(scopeLogs=[dict(logRecords=[log])])]))
        self.assertNotIn("secret", json.dumps(record))
        self.claude_batch(record, dict(id="unrelated", span="s", trace="t", start=1, end=2, failed=False,
                                      attempts=[], attempt=None, ttft_ms=None, model="test"))
        msg = dict(id="m", usage=dict(input_tokens=2, output_tokens=0))
        result = self.native("claude", dict(type="assistant", message=msg, request_id="req"),
                             dict(type="stream_event", api_message_id="m",
                                  event=dict(type="message_delta", usage=dict(output_tokens=100))),
                             dict(type="stream_event", api_message_id="m", event=dict(type="message_stop")),
                             dict(type="system", subtype="status", status="requesting"))
        self.assertEqual(result["completed_totals"], {})
        self.assertEqual(result["by_status"], {"cancelled": 1, "unlinked_span": 1, "partial": 1})
        cancelled, pending, other = HARNESSES["claude"].model_requests(self.trace)
        self.assertIsNone(cancelled.start_ns)
        self.assertEqual(cancelled.points["cancelled"], 1400)
        self.assertEqual(pending.points, {"sampling_start": 4})
        self.assertIsNone(pending.end_ns)
        self.assertEqual(other.id, "unrelated")

    def test_claude_missing_span_does_not_infer_dispatch(self):
        result = self.native("claude", dict(type="system", subtype="status", status="requesting"),
                             dict(type="stream_event", api_message_id="m", ttft_ms=70,
                                  event=dict(type="message_start", message=dict(id="m"))),
                             dict(type="assistant", is_api_error_message=True,
                                  message=dict(id="m"), request_id="failed"))
        self.assertEqual(result["by_status"], {"failed": 1})
        row, = HARNESSES["claude"].model_requests(self.trace)
        self.assertIsNone(row.start_ns)
        self.assertIsNone(row.end_ns)
        self.assertEqual((row.points["sampling_start"], row.points["sampling_end"], row.ttft_ms), (1, 3, 70))

    def test_antigravity_interrupted_receipt_separate_from_completed_steps(self):
        step = dict(conversation_id="s", step_type="agent_response", state="DONE",
                    step_index=4, usage=dict(input_tokens=8, cache_read_tokens=10, output_tokens=3))
        reply = dict(event="step_update", step_update=step)
        pending = dict(event="step_update", step_update=dict(step, step_index=5, state="ACTIVE"))
        end = dict(event="result", result=dict(status="ERROR", error="interrupted",
                                              usage=dict(input_tokens=10, cache_read_tokens=20, output_tokens=6)))
        result = self.native("agy", reply, reply, pending, end)
        self.assertEqual(result["by_status"], {"completed": 1})
        self.assertEqual(result["completed_totals"], step["usage"])
        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["completed_minus_native"]["output_tokens"], -3)

    def test_claude_completed_before_timeout_without_turn_receipt(self):
        def stream(mid, kind, **kw):
            return dict(type="stream_event", api_message_id=mid, event=dict(type=kind, **kw))
        msg = dict(id="m", usage=dict(input_tokens=100, output_tokens=2))
        block = dict(type="assistant", request_id="req", message=msg)
        result = self.native("claude", stream("m", "message_start", message=msg), block, block,
                             stream("m", "message_delta", usage=dict(output_tokens=5)),
                             stream("m", "message_delta", usage=dict(output_tokens=37)),
                             stream("m", "message_stop"),
                             stream("next", "message_start", message=dict(id="next", usage=msg["usage"])),
                             stream("next", "message_delta", usage=dict(output_tokens=18)))
        self.assertEqual(result["by_status"], {"completed": 1, "partial": 1})
        self.assertEqual(result["completed_totals"], dict(input_tokens=100, output_tokens=37))
        rows = (self.trace / "model_requests.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(rows[0])["id"], "req")

    def test_claude_legacy_snapshot_is_not_complete(self):
        msg = dict(id="m", usage=dict(input_tokens=100, output_tokens=2))
        result = self.native("claude", dict(type="assistant", request_id="req", message=msg),
                             dict(type="result", usage=dict(input_tokens=100, output_tokens=37)))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["completed_totals"], {})
        self.assertEqual(result["native_totals"]["output_tokens"], 37)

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
