"""Host intervals keep pauses, overlap, native receipts and incomplete boundaries."""
import json
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

from simple_rua.recording.host import frame_events, query_host, write_host_events


class FrameEvents(unittest.TestCase):
    def test_advanced_ticks_and_reused_pixels(self):
        host = dict(physics_pid=1, pid=2, advances=[[200, 205], [208, 211]], measured_ns=221,
                    received_ns=222, evaluate_start_ns=223, evaluate_end_ns=224,
                    publish_start_ns=227, report_end_ns=235, blocked_ns=236,
                    submit_ns=242, encode_start_ns=244, encode_end_ns=250)
        frame = dict(frame=9, tick=51, mono_ns=220, host=host, published_ns=230,
                     rendered=False, encoder_wait_ns=5)
        rows = []

        def emit(kind, a, b, **fields):
            rows.append((kind, a, b, fields))

        frame_events(frame, 49, emit)
        self.assertEqual(rows[1], ("physics", 208, 211, dict(tick=51, pid=1)))
        self.assertNotIn("render", [r[0] for r in rows])
        self.assertEqual(rows[-3][:3], ("encoder.wait", 236, 241))
        with self.assertRaises(ValueError):
            frame_events(frame, 48, emit)
        host.update(received_ns=219)
        with self.assertRaisesRegex(ValueError, "Reversed"):
            frame_events(frame, 49, emit)


@unittest.skipUnless(find_spec("pyarrow"), "install simple-rua[trajectory]")
class HostIndex(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name)
        self.trace = self.run / "trace"
        self.trace.mkdir()
        (self.run / "video").mkdir()
        (self.trace / "invocation.json").write_text(json.dumps(dict(agent="codex", metadata={})))
        (self.run / "video/frames.jsonl").write_text(json.dumps(
            dict(frame=0, tick=0, wall_ns=7777, mono_ns=100, published_ns=108)))
        with (self.trace / "codex.jsonl").open("w") as f:
            for t, phase in [(102, "started"), (130, "completed")]:
                item = dict(id="c1", type="mcp_tool_call", tool="run")
                print(json.dumps(dict(mono_ns=t, event=dict(type="item."+phase, item=item))), file=f)
        self.session = self.trace / "session.jsonl"

    def test_raw_boundaries(self):
        import pyarrow.parquet as pq
        rows = [
            ("agent.start", 101, {}), ("tool.begin", 103, dict(id=1, tool="run")),
            ("camera.pause", 105, {}), ("tool.end", 121, dict(id=1, shell_start_ns=107, shell_end_ns=120)),
            ("camera.resume", 114, {}), ("message", 125, {})
        ]
        self.session.write_text("".join(json.dumps(dict(event=k, source="sim", mono_ns=t, **data))+"\n"
                                        for k, t, data in rows))
        table = pq.read_table(write_host_events(self.run))
        self.assertEqual(table.schema.metadata[b"origin_ns"], b"100")
        values = {r["kind"]: (r["start_ns"], r["end_ns"]) for r in table.to_pylist()}
        self.assertEqual(values, {"camera.pipeline": (0, 8), "agent.session": (1, None),
                                  "tool": (3, 21), "shell": (7, 20), "camera.pause": (5, 14),
                                  "message": (25, 25), "cli.mcp": (2, 30)})
        index = self.trace / "host_events.parquet"
        events, covered = query_host(index, 4, 25, {"tool", "camera.pause", "shell", "message"})
        self.assertEqual([e["kind"] for e in events], ["tool", "camera.pause", "shell"])
        self.assertEqual(covered, 17)
        events, covered = query_host(index, 25, 50, {"message", "agent.session"})
        self.assertEqual(len(events), 2)
        self.assertEqual(covered, 0)
        with self.assertRaises(FileExistsError):
            write_host_events(self.run)

    def test_bad_interval_does_not_publish(self):
        self.session.write_text(json.dumps(dict(event="observation", mono_ns=120, id=1,
                                     image="obs.png", sampled_tick=0, requested_ns=101, copied_ns=130)))
        with self.assertRaisesRegex(ValueError, "Negative"):
            write_host_events(self.run)
        self.assertFalse((self.trace / "host_events.parquet").exists())


@unittest.skipUnless(find_spec("pyarrow"), "install simple-rua[trajectory]")
class ExternalAdapter(unittest.TestCase):
    def test_unknown_provider_needs_no_native_module(self):
        from dataclasses import asdict
        from simple_rua.agents import ModelRequest
        run = Path(self.enterContext(tempfile.TemporaryDirectory()))
        trace = run/"trace"
        trace.mkdir()
        (run/"video").mkdir()
        (run/"video/frames.jsonl").write_text(json.dumps(
            dict(frame=0, tick=0, wall_ns=700, mono_ns=100, published_ns=108)))
        (trace/"invocation.json").write_text(json.dumps(dict(agent="new-agent", metadata={})))
        (trace/"session.jsonl").write_text(json.dumps(
            dict(event="agent.submitted", source="new-agent", mono_ns=171)))
        row = ModelRequest("remote", points={"receipt": 167})
        (trace/"model_requests.jsonl").write_text(json.dumps(asdict(row)))
        events, _ = query_host(write_host_events(run), 66, 75)
        self.assertEqual([(r["kind"],r["start_ns"]) for r in events],
                         [("model.receipt",67),("agent.submitted",71)])
