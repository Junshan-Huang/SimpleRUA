"""Live playback follows flushed recording data. It never connects to the robot socket."""
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import av

from simple_rua.replay.live import Follower, Live, Tail, viewer


async def slow_move(call, update):
    update("Move the simulated base")
    await call("move_j", points=[[0.8], [-0.8]] * 25)


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def make_run(self, name, **extra):
        run = self.root / name
        for folder in ("video", "trace", "obs"):
            (run / folder).mkdir(parents=True)
        manifest = dict(instruction="Read <this> image", goal=False, **extra)
        (run / "trace/invocation.json").write_text(json.dumps(manifest), encoding="utf-8")
        return run

    def test_partial_lines_and_fragments(self):
        run = self.make_run("test")
        path = run / "trace/session.jsonl"
        tail = Tail(path)
        self.assertEqual(tail.read(), [])
        path.write_bytes(b'{"a":1}\n{"b"')
        self.assertEqual(tail.read(), [{"a": 1}])
        self.assertEqual(tail.read(), [])
        with path.open("ab") as f:
            f.write(b':2}\n')
        self.assertEqual(tail.read(), [{"b": 2}])

        live = Live(run)
        header = b"\0\0\0\x08moov"
        fragment = b"\0\0\0\x08moof\0\0\0\x0amdatab"
        movie = run / "video/scene.mp4"
        movie.write_bytes(header + fragment[:-1])
        self.assertEqual(live.media(None)[0], header)
        self.assertEqual(live.media(-1), (b"", -1))
        with movie.open("ab") as f:
            f.write(fragment[-1:] + fragment)
        self.assertEqual(live.media(-1), (fragment * 2, 1))
        self.assertEqual(live.media(0), (fragment, 1))
        self.assertEqual(live.media(1), (b"", 1))

    def test_no_run_then_follow_newest_while_pinned_view_stays_put(self):
        follower = Follower(self.root)
        self.assertIsNone(follower.latest())
        run = self.make_run("first")
        follower.checked = -1
        self.assertEqual(follower.latest().run, run)
        with viewer(run) as address:
            url = address.split()[-1]
            second = self.make_run("second")
            os.utime(run / "trace/invocation.json", (1, 1))
            follower.checked = -1
            self.assertEqual(follower.latest().run, second)
            with urlopen(url + "/state", timeout=3) as f:
                data = json.load(f)
                self.assertEqual((data["run"], data["tag"]), ("first", "WAIT"))
            try:
                (run / "obs/start.png").symlink_to(run / "trace/invocation.json")
                (run / "video/scene.mp4").symlink_to(run / "trace/invocation.json")
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise  # Windows without Developer Mode blocks symlinks.
            for path in ("second/start.png", "first/start.png", "first/init.mp4", "first/trace/invocation.json",
                         "first/robot.sock", "first/robot.endpoint", "first/../result.json"):
                with self.subTest(path=path), self.assertRaises(HTTPError) as error:
                    urlopen(url + "/" + path, timeout=3)
                self.assertEqual(error.exception.code, 404)
                error.exception.close()
            for request, status in [(Request(url, headers={"Host": "untrusted.invalid"}), 403),
                                    (Request(url + "/state", method="POST"), 501)]:
                with self.assertRaises(HTTPError) as error:
                    urlopen(request, timeout=3)
                self.assertEqual(error.exception.code, status)
                error.exception.close()

    def test_overlay_tracks_displayed_time_and_marks_stale_frames(self):
        run = self.make_run("times", agent="codex", model="test-vision-v2", effort="medium")
        frames = run / "video/frames.jsonl"
        frames.write_text('{"fps":10,"pts_us":0,"mono_ns":0,"wall_ns":0}\n'
                          '{"pts_us":500000,"gap_mm":21.3}\n', encoding="utf-8")
        events = [dict(event="tool.begin", id=1, tool="run", arguments={"cmd": "private"}, mono_ns=100_000_000),
                  dict(event="tool.end", id=1, error="private error", mono_ns=300_000_000)]
        (run / "trace/session.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        live = Live(run)
        def labels(ms):
            out = []
            for i in live.state(ms)["items"]:
                if "text" in i:
                    out.append(i["text"])
                for p in i.get("flow", ()):
                    if "text" in p:
                        out.append(p["text"])
            return out

        self.assertNotIn("run", labels(0))
        self.assertIn("Running tool", labels(200))
        self.assertNotIn("Failed", labels(200))
        self.assertIn("Failed", labels(400))
        self.assertIn("21.3 mm", labels(500))
        self.assertIn("test-vision-v2", labels(500))
        self.assertIn("medium", labels(500))
        self.assertIn("Codex", labels(500))
        self.assertTrue(any(p.get("cross") for i in live.state(500)["items"] for p in i.get("flow", ())))
        self.assertNotIn("private", json.dumps(live.state()))
        os.utime(frames, (1, 1))
        self.assertEqual(live.state()["tag"], "WAIT")

    def test_header_defaults_and_recorded_values(self):
        from simple_rua.replay.export import layout, subtitles

        data = dict(run="demo", agent="codex", start=0, duration=1000, fps=10, goal=False, instruction="demo",
                    calls=[], notes=[], views=[], motions=[], pauses=[], gap=[], evaluations=[], complete=True)
        flow, = (i["flow"] for i in layout(data, 10, 11) if "flow" in i)
        self.assertEqual([p["text"] for p in flow if "text" in p], ["SimpleRUA", "2×", "Codex"])
        data.update(agent="claude", model="fixture/vision-long-name-v2", effort="high")
        path = self.root / "overlay.ass"
        subtitles(data, path, 10, 11)
        text = path.read_text(encoding="utf-8")
        for key in ("model", "effort", "agent"):
            self.assertIn(data[key], text)
        self.assertNotIn("Codex", text)

    def test_cli_live_frames_during_motion_and_partial_replay(self):
        root = Path(__file__).resolve().parents[1]
        examples = root / "examples"
        tests = root / "tests"
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(examples), str(tests), *sys.path]))
        cmd = [sys.executable, "-B", "-m", "simple_rua.cli", "run", "--live", "--output", str(self.root),
               "--env", "local_station:make", "--config", '{"motion":true}', "--policy", "test_live:slow_move"]
        popen_kwargs = dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else {}
        with subprocess.Popen(cmd, env=env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, **popen_kwargs) as proc:
            try:
                line = proc.stdout.readline()
                self.assertTrue(line.startswith("Live view http://127.0.0.1:"), line)
                url = line.split()[-1]
                with urlopen(url, timeout=3) as page:
                    self.assertIn(b"SimpleRUA Live", page.read())
                deadline = time.monotonic() + 15
                labels = []
                state = {}
                while time.monotonic() < deadline:
                    with urlopen(url + "/state", timeout=3) as response:
                        state = json.load(response)
                    labels = [i.get("text") for i in state["items"]]
                    if "Moving" in labels:
                        with urlopen(url + "/" + state["run"] + "/media/-1", timeout=3) as body:
                            if int(body.headers["X-Fragment"]) >= 0:
                                break
                    time.sleep(.05)
                self.assertIn("Move the simulated base", labels)
                self.assertIn("Moving", labels)
                self.assertEqual(state["tag"], "LIVE")
                self.assertNotIn("2×", labels)
                run = self.root / state["run"]
                base = url + "/" + state["run"]
                self.assertFalse((run / "result.json").exists())
                with urlopen(base + "/init.mp4", timeout=3) as header, urlopen(base + "/media/-1", timeout=3) as body:
                    self.assertGreaterEqual(int(body.headers["X-Fragment"]), 0)
                    with av.open(io.BytesIO(header.read() + body.read())) as movie:
                        self.assertGreater(len(list(movie.decode(video=0))), 0)
                with urlopen(base + "/" + state["view"], timeout=3) as observation:
                    self.assertTrue(observation.read().startswith(b"\x89PNG"))
                if os.name == "nt":
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                    expected_sig = signal.SIGBREAK
                else:
                    proc.terminate()
                    expected_sig = signal.SIGTERM
                logs, _ = proc.communicate(timeout=45)
                self.assertEqual(proc.returncode, 128 + expected_sig, logs)
                self.assertNotIn("Traceback", logs)
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.assertFalse((run / "trace/robot.sock").exists())
        self.assertFalse((run / "trace/robot.endpoint").exists())
        replay = json.loads((run / "video/replay/index.json").read_text(encoding="utf-8"))
        self.assertEqual(replay["result"]["status"], "interrupted")
        self.assertFalse(replay["complete"])
        self.assertEqual(len(replay["motions"]), 1)
        self.assertNotIn("end", replay["motions"][0])
        final = Live(run).state()
        self.assertTrue(final["ended"])
        self.assertEqual(final["tag"], "END")
        self.assertIn("Interrupted", [i.get("text") for i in final["items"]])
