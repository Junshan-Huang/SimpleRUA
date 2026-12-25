import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from simple_rua.agents import HARNESSES, Harness, Launch
from simple_rua.system import select_host
from simple_rua.system.linux import landlock
from simple_rua.tools import sandbox

MACOS = sys.platform == "darwin"
# macOS needs no setup, but cannot nest sandboxes. Set 0 to run the other tests inside one.
ENABLED = os.environ.get("SIMPLE_RUA_SANDBOX_TESTS", str(int(MACOS))) == "1"


class SandboxTests(unittest.TestCase):
    def test_landlock_versions(self):
        with self.assertRaisesRegex(RuntimeError, r"ABI 4\+ required, found 3"):
            landlock._ruleset(3)
        for abi, expected in ((4, (0x7fff, 0)), (5, (0xffff, 0)),
                              (6, (0xffff, 0, 3)), (8, (0xffff, 0, 3))):
            with self.subTest(abi=abi):
                attrs, writable = landlock._ruleset(abi)
                self.assertEqual(struct.unpack("=" + "Q" * len(expected), attrs), expected)
                self.assertEqual(writable, 0x7fff & ~((1 << 6) | (1 << 9) | (1 << 11)))

    def test_no_fallback_on_other_hosts(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported SimpleRUA host: unknown"):
            select_host("unknown")

    @unittest.skipUnless(ENABLED, "requires Linux Landlock and a user systemd session")
    def test_shell_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("work", "obs", "trace"):
                (root / name).mkdir()
            goal = root / "obs/goal"
            goal.write_text("public")
            (root / "trace/private").write_text("hidden")
            sandbox.check(root)
            result = sandbox.run(root, """python3 - <<'PY'
import errno, os, socket
from pathlib import Path
goal = Path(os.environ["OBS"]) / "goal"
Path("copy").write_text(goal.read_text())
Path("link").symlink_to("../trace/private")
for name, op in {
    "overwrite observation": lambda: goal.write_text("changed"),
    "remove observation": goal.unlink,
    "read trace": Path("../trace/private").read_text,
    "read trace via symlink": Path("link").read_text,
    "write trace": Path("../trace/new").touch,
    "open device": lambda: os.open("/dev/zero", os.O_RDONLY),
    "signal": lambda: os.kill(os.getppid(), 0),
    "network socket": socket.socket,
    "Unix socket": lambda: socket.socket(socket.AF_UNIX),
}.items():
    try:
        op()
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EOPNOTSUPP):
            raise
    else:
        raise RuntimeError(f"Forbidden operation succeeded: {name}")
PY""")
            self.assertEqual(result["exit_code"], 0, result["output"])
            self.assertEqual((root / "work/copy").read_text(), "public")
            self.assertEqual(goal.read_text(), "public")


@unittest.skipUnless(ENABLED and MACOS, "requires macOS outside another sandbox")
class SeatbeltTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        # The profile must quote paths, and the kernel compares their canonical spelling.
        self.root = folder / 'Run "一" (a)'
        for name in ("work", "obs", "trace"):
            (self.root / name).mkdir(parents=True)
        (self.root / "obs/goal").write_text("public")
        (self.root / "trace/private").write_text("hidden")

    def shell(self, cmd):
        result = sandbox.run(self.root, cmd)
        return result["exit_code"], result["output"]

    def python(self, code):
        return self.shell(f"python3 - <<'PY'\n{code}\nPY")

    def running(self, marker):
        listing = subprocess.check_output(["ps", "-axo", "pid=,command="], text=True)
        return [int(row.split()[0]) for row in listing.splitlines() if marker in row]

    def test_path_spelling(self):
        sandbox.check(self.root)
        sandbox.check(self.root.parent / self.root.name.upper())  # Default APFS ignores case.
        work = self.root / "work"
        work.rmdir()
        work.symlink_to("trace")
        with self.assertRaisesRegex(RuntimeError, "preflight"):
            sandbox.check(self.root)

    def test_only_the_promised_packages(self):
        code, output = self.python("""
import importlib, os
import numpy as np
from PIL import Image
Image.fromarray(np.full((4, 4, 3), 7, np.uint8)).save("a.png")
assert np.asarray(Image.open("a.png")).sum() == 336
for name in ("simple_rua", "mcp", "av", "pip"):
    try:
        importlib.import_module(name)
    except ImportError:
        continue
    raise RuntimeError(f"Imported {name} from the runner")""")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.shell("python3 -I -c 'import numpy, PIL; print(1)'"), (0, "1\n"))

    def test_other_processes_stay_private(self):
        # A native CLI and the runner hold credentials in their environments.
        with patch.dict(os.environ, SECRET="canary"), subprocess.Popen(["/bin/sleep", "30"]) as other:
            self.addCleanup(other.kill)
            code, output = self.python(f"""
import ctypes, os
libc = ctypes.CDLL(None, use_errno=True)
for pid in ({os.getpid()}, {other.pid}, os.getppid()):
    data, size = ctypes.create_string_buffer(1 << 20), ctypes.c_size_t(1 << 20)
    assert libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, data, ctypes.byref(size), None, 0) == -1
    assert libc.proc_pidinfo(pid, 3, ctypes.c_uint64(0), data, 136) <= 0
    try:
        os.setpriority(os.PRIO_PROCESS, pid, 5)
    except PermissionError:
        continue
    raise RuntimeError("Changed the priority of another process")
assert libc.proc_listallpids(data, 4096) <= 0""")
            other.kill()
        self.assertEqual(code, 0, output)

    def test_no_way_out_through_system_services(self):
        # Each command works in an ordinary shell. None may do lasting harm if the sandbox fails.
        marker = self.root / "trace/escaped"
        touch = f"/usr/bin/touch '{marker}'"
        job = f"simple-rua.escape.{os.getpid()}"
        self.addCleanup(subprocess.run, ["launchctl", "remove", job], capture_output=True)
        server = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        port = server.getsockname()[1]
        (self.root / "work/escape.sh").write_text(touch)
        for command in (f"launchctl submit -l {job} -- /bin/bash \"$HOME/escape.sh\"", "at now < escape.sh",
                        "osascript -e 'do shell script \"bash \" & quoted form of (POSIX path of \"'$HOME'/escape.sh\")'",
                        f"curl -m 2 http://127.0.0.1:{port}", f"exec 3<>/dev/tcp/127.0.0.1/{port}", "ps ax",
                        "ln ../obs/goal linked", "mv ../obs/goal moved", 'mv "$HOME" ../other',
                        "chmod 700 .", "touch -t 200001010000 .", "cat /etc/passwd", f"ls '{Path.home()}'",
                        "ls /private/tmp"):
            with self.subTest(command):
                self.assertNotEqual(self.shell(command)[0], 0)
        server.settimeout(.1)
        with self.assertRaises(TimeoutError):
            server.accept()
        code, output = self.python("""
import ctypes
libc = ctypes.CDLL(None, use_errno=True)
assert libc.shmget(4242, 16, 0o1600) == libc.msgget(4242, 0o1600) == libc.semget(4242, 1, 0o1600) == -1""")
        self.assertEqual(code, 0, output)
        time.sleep(.5)  # A launchd job would start in the background.
        self.assertFalse(marker.exists())
        self.assertEqual((self.root / "obs/goal").read_text(), "public")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["obs", "trace", "work"])

    def test_nothing_outlives_the_command(self):
        marker = f"left-behind-{os.getpid()}"
        code, output = self.python(f"""
import os, subprocess, sys
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        subprocess.run([sys.executable, "-c", "import time; time.sleep(60)", "{marker}"])
    os._exit(0)
os.wait()
print("detached")""")
        self.assertEqual((code, output), (0, "detached\n"))
        self.assertEqual(self.running(marker), [])

    def test_limits(self):
        for name, code in {
            "32 processes": "import os\nwhile True:\n  try:\n    os.fork() or os.setsid()\n  except OSError: pass",
            # The supervisor freezes the group first. Members try to wake each other.
            "32 processes ": """
import os, signal
others = []
while True:
    try:
        pid = os.fork()
        others.append(pid or os.getppid())
        pid or os.setsid()
    except OSError:
        pass
    for other in others[-8:]:
        try:
            os.kill(other, signal.SIGCONT)
        except OSError:
            pass""",
            "1 GiB of memory": "import time\nblocks = [b'x' * (400 << 20) for _ in range(4)]\ntime.sleep(20)",
        }.items():
            with self.subTest(name):
                marker = f"limited-{os.getpid()}-{len(name)}.py"
                (self.root / "work" / marker).write_text(code)
                code, output = self.shell(f"python3 {marker}")
                self.assertEqual((code, self.running(marker)), (128 + signal.SIGKILL, []), output)
                self.assertIn(f"limit of {name.strip()}", output)
        code, output = self.python("open('big', 'wb').write(bytes(65 << 20))")
        self.assertIn("File too large", output)

    def test_the_supervisor_outlives_the_runner(self):
        marker = f"supervised-{os.getpid()}"
        code = ("import sys; from pathlib import Path; from simple_rua.tools import sandbox; "
                "sandbox.run(Path(sys.argv[1]), sys.argv[2])")
        command = f"python3 -c 'import time; time.sleep(60)' {marker}"
        with subprocess.Popen([sys.executable, "-c", code, str(self.root), command]) as runner:
            deadline = time.monotonic() + 10
            while len(self.running(marker)) < 2 and time.monotonic() < deadline:
                time.sleep(.05)
            runner.kill()
        supervisor = self.running(f"seatbelt.py {self.root}")[0]
        self.assertTrue(self.running(marker))
        os.kill(supervisor, signal.SIGTERM)
        while (self.running(marker) or self.running(str(supervisor))) and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(self.running(marker), [])


class Probe(Harness):
    """The shared MCP client in place of a model. The runner treats it as a native CLI."""
    name = "probe"

    def prepare(self, opening):
        argv = [sys.executable, "-B", "-m", "simple_rua.agents.scripted", str(self.out),
                f"{__name__}:use_the_shell", *opening.tools]
        return Launch(argv, dict(self.environment(), PYTHONPATH=os.pathsep.join(sys.path)), "robot_paths")

    @staticmethod
    def events(event):
        yield dict(event="message", text=event["text"])


async def use_the_shell(call, update):
    reply = await call("run", cmd="""python3 - <<'PY'
import os
import numpy as np
from PIL import Image
frame = np.asarray(Image.open(os.path.join(os.environ["OBS"], "start.png")))
Image.fromarray(frame[80:280]).save("crop.png")
print(int(np.argwhere(frame[180, :, 0]).mean()))
PY""")
    data = json.loads(reply.content[0].text)
    assert data["exit_code"] == 0, data
    update(f"Marker at x={data['output'].strip()}")
    assert (await call("view_image", path="crop.png")).content[0].type == "image"
    result = json.loads((await call("move_j", points=[[.5]])).content[0].text)
    update(f"Joint at {result['state']['joints'][0]}")


@unittest.skipUnless(ENABLED, "requires the command sandbox")
class NativeEpisode(unittest.TestCase):
    def test_native_agent_on_a_simulated_station(self):
        from examples.local_station import make
        from simple_rua.runner import run_episode

        # Longer than a Unix socket path on either host.
        output = Path(self.enterContext(tempfile.TemporaryDirectory())) / ("output" * 20)
        with patch.dict(HARNESSES, probe=Probe):
            run = run_episode(make(motion=True), output=output, agent="probe", model="none")
        result = json.loads((run / "result.json").read_text())
        self.assertEqual((result["status"], result["exit_code"], result["step"]), ("finished", 0, 1))
        replay = json.loads((run / "video/replay/index.json").read_text())
        self.assertEqual([c["name"] for c in replay["calls"]], ["run", "view_image", "move_j"])
        self.assertEqual([n["text"] for n in replay["notes"]], ["Marker at x=319", "Joint at 0.5"])
        self.assertFalse((run / "trace/robot.sock").exists())
