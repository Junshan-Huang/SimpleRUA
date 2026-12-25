"""Offline contract tests for native CLI adapters."""
import base64
from contextlib import ExitStack, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from simple_rua import cli
from simple_rua.system import host, linux
from simple_rua.agents import HARNESSES, Harness, Launch, Opening
from simple_rua.runner import launch_detached


class NativeAgents(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("work", "obs", "trace"):
            (self.out / name).mkdir()
        self.opening = Opening("Match the reference", {"width": .14}, ("observe", "view_image"),
                               {"image_path": "../obs/start.png", "state": {"width": .12}}, "../obs/goal.png")
        for image in ("goal.png", "start.png"):
            (self.out / "obs" / image).write_bytes(image.encode())

    def adapter(self, name, url="http://127.0.0.1:1"):
        return HARNESSES[name](self.out, "test", None, stack=self.stack, test_url=url)

    def test_native_inputs(self):
        codex = self.adapter("codex", None).prepare(self.opening)
        self.assertEqual([codex.argv[i+1] for i, v in enumerate(codex.argv) if v == "--image"],
                         list(self.opening.images))
        with patch("simple_rua.agents.codex.codex_argv", side_effect=AssertionError):
            for name in ("claude", "qwen", "dsh", "agy"):
                with self.subTest(name=name):
                    launch = self.adapter(name).prepare(self.opening)
                    self.assertEqual(launch.env["HOME"], str(self.out / "trace/home"))
                    self.assertNotIn("local-fixture", str(launch.argv))
                    if name == "claude":
                        message = json.loads(launch.stdin.read_text())
                        text, *images = message["message"]["content"]
                        self.assertEqual(text["text"], codex.argv[-1])
                        self.assertEqual(message["session_id"], launch.argv[launch.argv.index("--session-id")+1])
                        self.assertEqual([base64.b64decode(b["source"]["data"]) for b in images],
                                         [b"goal.png", b"start.png"])
                    else:
                        self.assertEqual(launch.argv[-1], self.opening.prompt())
                        self.assertEqual(launch.image_delivery, "robot_paths")

    def test_claude_effort(self):
        default = self.adapter("claude").prepare(self.opening)
        self.assertNotIn("--effort", default.argv)
        adapter = HARNESSES["claude"](self.out, "claude-fable-5-2", "high", stack=self.stack,
                                      test_url="http://127.0.0.1:1")
        argv = adapter.prepare(self.opening).argv
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        with self.assertRaises(ValueError):
            HARNESSES["claude"].options("claude-fable-5-2", "invalid")

    def test_optional_goal(self):
        opening = Opening("Move to a pad", {}, ("observe",), self.opening.initial, None)
        launch = self.adapter("claude").prepare(opening)
        text, image = json.loads(launch.stdin.read_text())["message"]["content"]
        self.assertNotIn("goal.png", text["text"])
        self.assertEqual(base64.b64decode(image["source"]["data"]), b"start.png")

    def test_opencode(self):
        adapter = HARNESSES["opencode"](self.out, "opencode/example", None, stack=self.stack)
        with patch.dict(os.environ, DEEPSEEK_API_KEY="private", OPENCODE_API_KEY="private"):
            launch = adapter.prepare(self.opening)
        self.assertNotIn("DEEPSEEK_API_KEY", launch.env)
        self.assertNotIn("OPENCODE_API_KEY", launch.env)
        self.assertIn("--standalone", launch.argv)
        self.assertEqual(launch.argv[-6:], ["--file", "../obs/goal.png", "--file", "../obs/start.png",
                                           "--", self.opening.prompt(attachments=True)])
        config = json.loads((adapter.home / ".config/opencode/opencode.json").read_text())
        self.assertFalse(config["media"]["image"]["auto_resize"])
        self.assertEqual(config["permissions"], [
            dict(action="*", resource="*", effect="deny"),
            dict(action="robot_observe", resource="*", effect="allow"),
            dict(action="robot_view_image", resource="*", effect="allow"),
        ])
        self.assertEqual(list(config["mcp"]["servers"]), ["robot"])
        self.assertNotIn("providers", config)
        with self.assertRaises(ValueError):
            self.adapter("opencode").prepare(self.opening)
        fixture = HARNESSES["opencode"](self.out, "fixture/vision", None, stack=self.stack,
                                         test_url="http://127.0.0.1:1")
        launch = fixture.prepare(Opening("", {}, ("observe",), self.opening.initial, None))
        self.assertEqual(launch.argv.count("--file"), 1)
        self.assertNotIn("goal.png", launch.argv[-1])
        config = json.loads((fixture.home / ".config/opencode/opencode.json").read_text())
        self.assertEqual(config["providers"]["fixture"]["settings"]["baseURL"], "http://127.0.0.1:1/v1")

    def test_errors_and_messages(self):
        for name in ("claude", "qwen", "dsh", "agy", "codex", "opencode"):
            raw = {"event": "error"} if name == "agy" else {"type": "error"}
            self.assertEqual(list(HARNESSES[name].events(raw)), [dict(event="agent.error", info=raw)])
        content = [{"type": "tool_use"}, {"type": "text", "text": "Done"}]
        for name in ("claude", "qwen"):
            raw = dict(type="assistant", message=dict(content=content))
            self.assertEqual(list(HARNESSES[name].events(raw)), [dict(event="message", text="Done")])
        raw = dict(type="text", part=dict(text="Done"))
        self.assertEqual(list(HARNESSES["opencode"].events(raw)), [dict(event="message", text="Done")])

    def test_options_and_fixture_origin(self):
        HARNESSES["codex"].options(None, "medium")
        for argv in (["--agent", "dsh"], ["--agent", "claude", "--model", "m", "--policy", "x"],
                     ["--agent", "qwen", "--model", "m", "--effort", "medium"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as err:
                cli.main(["run", *argv])
            self.assertEqual(err.exception.code, 2)
        with self.assertRaises(ValueError):
            self.adapter("dsh", "http://127.0.0.1:80@invalid.example")

    def test_agent_registration(self):
        class Example(Harness):
            name = "example"

            def prepare(self, opening):
                return Launch(["example", opening.prompt()], self.environment(), "paths")

            @staticmethod
            def events(event):
                yield dict(event="message", text=event["answer"])

        with patch.dict(HARNESSES, {Example.name: Example}), patch("simple_rua.runner.run_episode") as run:
            with patch("simple_rua.cli.factory") as factory:
                cli.main(["run", "--agent", "example", "--model", "demo"])
                self.assertIs(run.call_args.args[0], factory.return_value.return_value)
                self.assertEqual(run.call_args.kwargs["agent"], "example")

    @unittest.skipIf(os.name == "nt", "systemd service parameters")
    def test_detach_forwards_names_only(self):
        with patch.dict(os.environ, DEEPSEEK_API_KEY="private-value"), patch("subprocess.run") as run, \
                patch("simple_rua.runner.host", linux):
            launch_detached(self.out, ["run", "--agent", "dsh"], HARNESSES["dsh"].session_env)
            self.assertIn("--setenv=DEEPSEEK_API_KEY", run.call_args.args[0])
            self.assertNotIn("private-value", str(run.call_args))

    @unittest.skipIf(os.name == "nt", "POSIX sessions")
    def test_detach_without_systemd(self):
        from simple_rua.system import macos
        code = "import json, os; print(json.dumps(dict(os.environ, SID=os.getsid(0), PID=os.getpid())))"
        log = self.out / "runner.log"
        with patch.dict(os.environ, DEEPSEEK_API_KEY="private-value", UNRELATED="hidden"), \
                patch("subprocess.Popen", wraps=subprocess.Popen) as start:
            job = macos.detach([sys.executable, "-c", code], unit="simple-rua-test", log=log,
                                pythonpath="/station", forward=("DEEPSEEK_API_KEY",))
        self.assertNotIn("private-value", str(start.call_args.args))
        deadline = time.monotonic() + 10
        while not log.read_text().endswith("\n") and time.monotonic() < deadline:
            time.sleep(.02)
        env = json.loads(log.read_text())
        self.assertEqual((env["DEEPSEEK_API_KEY"], env["PYTHONPATH"]), ("private-value", "/station"))
        self.assertNotIn("UNRELATED", env)
        self.assertEqual(env["SID"], env["PID"])
        self.assertIn(f"kill -TERM {env['PID']}", job)

    @unittest.skipIf(os.name == "nt", "POSIX keychain link")
    def test_claude_login_on_macos(self):
        from simple_rua.system import macos
        opening = self.opening
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ, HOME=str(folder)), patch("simple_rua.agents.claude.host", macos):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            with ExitStack() as stack:
                adapter = HARNESSES["claude"](self.out, "test", None, stack=stack)
                env = adapter.prepare(opening).env
                link = adapter.home / "Library/Keychains"
                self.assertEqual(link.readlink(), folder / "Library/Keychains")
                self.assertEqual(env["HOME"], str(adapter.home))
                self.assertNotIn("CLAUDE_CONFIG_DIR", env)
                self.assertTrue(env["USER"])
            self.assertFalse(link.is_symlink())
            os.environ["CLAUDE_CONFIG_DIR"] = "/custom"
            self.assertEqual(HARNESSES["claude"](self.out, "test", None, stack=self.stack)
                             .prepare(opening).env["CLAUDE_CONFIG_DIR"], "/custom")
            os.environ["ANTHROPIC_API_KEY"] = "private"
            (adapter.home / "Library/Keychains").unlink()
            HARNESSES["claude"](self.out, "test", None, stack=self.stack).prepare(opening)
            self.assertFalse(link.is_symlink())

    @unittest.skipIf(os.name == "nt", "POSIX directory fsync")
    def test_dsh_directory_sync(self):
        with patch("os.fsync", side_effect=OSError(22, "Invalid argument")):
            self.assertFalse(host.supports_directory_sync(self.out))
        with patch("os.fsync", side_effect=OSError(5, "I/O error")), self.assertRaises(OSError):
            host.supports_directory_sync(self.out)


class TimingContract(unittest.TestCase):
    def test_submission_is_adapter_owned(self):
        from types import SimpleNamespace
        from simple_rua.runner import collect

        records = dict(codex=dict(type="item.completed", item=dict(type="agent_message", text="ok",
                                                                  phase="final_answer")),
                       claude=dict(type="result", subtype="success"),
                       qwen=dict(type="result", subtype="success"),
                       agy=dict(event="result", result=dict(status="SUCCESS", response="ok")),
                       dsh=dict(type="text", text="ok"),
                       opencode=dict(type="text", part=dict(text="ok")))
        for name, record in records.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                harness = HARNESSES[name]
                proc = SimpleNamespace(stdout=[json.dumps(record)], pid=123, wait=lambda: 0)
                events = []
                collect(proc, Path(directory), name, lambda event, **_: events.append(event), harness, True)
                self.assertEqual(events.count("agent.submitted"), int(name in ("codex","claude","qwen","agy")))
                self.assertEqual(events[-1], "agent.reaped")

    def test_terminated_stdout_keeps_completed_lines(self):
        from types import SimpleNamespace
        from simple_rua.runner import collect
        trace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        good = json.dumps(dict(type="system", subtype="status", status="requesting"))+"\n"
        proc = SimpleNamespace(stdout=[good.encode(), b'{"type":"text","text":"\xe4\xbd'], pid=123, wait=lambda: -9)
        events = []
        code = collect(proc, trace, "claude", lambda name, **kw: events.append(name), HARNESSES["claude"], True)
        self.assertEqual(code, -9)
        self.assertEqual(events, ["agent.truncated", "agent.reaped"])
        row, = HARNESSES["claude"].model_requests(trace)
        self.assertEqual(row.status, "partial")
        self.assertIn("sampling_start", row.points)
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(json.JSONDecodeError):
            proc.stdout = ['{"type":\n']
            collect(proc, Path(folder), "claude", lambda *a, **kw: None, HARNESSES["claude"])

    def test_two_responses_with_one_native_id(self):
        trace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        native = dict(type="assistant", request_id="r1", message=dict(usage=dict(output_tokens=12)))
        with (trace/"agent.jsonl").open("w") as f:
            for stamp in (500, 700):
                print(json.dumps(dict(event=native, mono_ns=stamp)), file=f)
        row, = HARNESSES["claude"].model_requests(trace)
        self.assertIsNone(row.start_ns)
        self.assertEqual(row.points, {"receipt": 500, "usage": 700})
        self.assertEqual(row.usage, dict(output_tokens=12))

    def test_telemetry_is_optional_and_sanitized(self):
        from simple_rua.agents.codex_timing import select, requests
        trace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertEqual(list(requests(trace)), [])
        span = dict(name="try_run_sampling_request", traceId="trace", spanId="1",
                    attributes=[dict(key="prompt", value=dict(stringValue="private"))],
                    startTimeUnixNano="1000", endTimeUnixNano="1300")
        packet = dict(resourceSpans=[dict(scopeSpans=[dict(spans=[span])])])
        records = list(select(packet))
        self.assertNotIn("private", json.dumps(records))
        records.append(dict(signal="text", at=1050))
        (trace/"codex-timing.jsonl").write_text(json.dumps(dict(mono_ns=801, wall_ns=1600, records=records)))
        row, = requests(trace)
        self.assertIsNone(row.start_ns)
        self.assertIsNone(row.end_ns)
        self.assertEqual(row.points, dict(sampling_start=201, text=251, sampling_end=501))
