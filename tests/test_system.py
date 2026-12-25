"""Host facilities shared by every run. These need no agent, model or device."""
import os
from pathlib import Path
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from simple_rua.system import host


class HostSelection(unittest.TestCase):
    def test_session_imports_only_its_host(self):
        code = """
import sys
from simple_rua import cli, runner
from simple_rua.replay import live
print(*sorted(name for name in sys.modules if name.startswith("simple_rua.system.")))
"""
        modules = subprocess.check_output([sys.executable, "-B", "-c", code], text=True).split()
        expected = {"linux": "linux", "darwin": "macos", "win32": "windows"}[sys.platform]
        self.assertEqual({name.split(".")[2] for name in modules}, {expected})


@unittest.skipIf(os.name == "nt", "POSIX sockets and process groups")
class HostFacilities(unittest.TestCase):
    def test_socket_in_a_deep_directory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for folder in (root, root / "深层目录" / ("x" * 150)):
            with self.subTest(length=len(os.fsencode(folder))), socket.socket(socket.AF_UNIX) as server, \
                    socket.socket(socket.AF_UNIX) as client:
                folder.mkdir(exist_ok=True, parents=True)
                with host.short_path(folder, "robot.sock") as path:
                    server.bind(path)
                server.listen()
                self.assertTrue((folder / "robot.sock").is_socket())
                with host.short_path(folder, "robot.sock") as path:
                    client.connect(path)
                if path != str(folder / "robot.sock"):
                    self.assertFalse(os.path.lexists(path), "The alias outlived its context")

    def test_signal_a_group_that_already_exited(self):
        with subprocess.Popen([sys.executable, "-c", ""], start_new_session=True) as proc:
            time.sleep(.5)  # Exited but not reaped, as during a race with the runner.
            host.signal_group(proc, signal.SIGTERM)
            self.assertEqual(proc.wait(), 0)
            host.signal_group(proc, signal.SIGTERM)

    def test_signal_the_whole_group(self):
        code = "import subprocess, sys; p = subprocess.Popen(['sleep', '30']); print(p.pid, flush=True); p.wait()"
        with subprocess.Popen([sys.executable, "-c", code], start_new_session=True, stdout=subprocess.PIPE) as proc:
            child = int(proc.stdout.readline())
            host.signal_group(proc, signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=5), -signal.SIGTERM)
            for _ in range(100):
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    break
                time.sleep(.02)
            else:
                self.fail("The agent left a child process")

    def test_camera_loop_wakes_on_time(self):
        late = []
        with host.steady_timers(30):
            for _ in range(15):
                start = time.monotonic()
                threading.Event().wait(.03)
                late.append(time.monotonic() - start - .03)
        self.assertLess(statistics.median(late), .005)

    @unittest.skipUnless(sys.platform == "darwin", "macOS power assertion")
    def test_idle_sleep_is_blocked_only_during_the_episode(self):
        def blocked():
            listing = subprocess.check_output(["pmset", "-g", "assertions"], text=True)
            return any(f"pid {guard}(caffeinate)" in line and "PreventUserIdleSystemSleep" in line
                       for line in listing.splitlines())

        with host.awake():
            guard = subprocess.check_output(["pgrep", "-P", str(os.getpid()), "caffeinate"], text=True).strip()
            deadline = time.monotonic() + 5
            while not blocked() and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(blocked())
        self.assertFalse(blocked())
