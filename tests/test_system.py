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

from simple_rua import system


class HostFacilities(unittest.TestCase):
    def test_socket_in_a_deep_directory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for folder in (root, root / "深层目录" / ("x" * 150)):
            with self.subTest(length=len(os.fsencode(folder))), socket.socket(socket.AF_UNIX) as server, \
                    socket.socket(socket.AF_UNIX) as client:
                folder.mkdir(exist_ok=True, parents=True)
                with system.short_path(folder, "robot.sock") as path:
                    server.bind(path)
                server.listen()
                self.assertTrue((folder / "robot.sock").is_socket())
                with system.short_path(folder, "robot.sock") as path:
                    client.connect(path)
                if path != str(folder / "robot.sock"):
                    self.assertFalse(os.path.lexists(path), "The alias outlived its context")

    def test_signal_a_group_that_already_exited(self):
        with subprocess.Popen([sys.executable, "-c", ""], start_new_session=True) as proc:
            time.sleep(.5)  # Exited but not reaped, as during a race with the runner.
            system.signal_group(proc, signal.SIGTERM)
            self.assertEqual(proc.wait(), 0)
            system.signal_group(proc, signal.SIGTERM)

    def test_signal_the_whole_group(self):
        code = "import subprocess, sys; p = subprocess.Popen(['sleep', '30']); print(p.pid, flush=True); p.wait()"
        with subprocess.Popen([sys.executable, "-c", code], start_new_session=True, stdout=subprocess.PIPE) as proc:
            child = int(proc.stdout.readline())
            system.signal_group(proc, signal.SIGTERM)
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
        def lateness():
            samples = []
            for _ in range(15):
                start = time.monotonic()
                threading.Event().wait(.03)
                samples.append(time.monotonic() - start - .03)
            return statistics.median(samples)

        with system.steady_timers(30):
            self.assertLess(lateness(), .005)
        before = lateness()
        with system.steady_timers(1):
            pass
        self.assertLess(before, .05)  # The ordinary policy is back and still works.

    @unittest.skipUnless(sys.platform == "darwin", "macOS power assertion")
    def test_idle_sleep_is_blocked_only_during_the_episode(self):
        def blocked():
            listing = subprocess.check_output(["pmset", "-g", "assertions"], text=True)
            return any(f"pid {guard}(caffeinate)" in line and "PreventUserIdleSystemSleep" in line
                       for line in listing.splitlines())

        with system.awake():
            guard = subprocess.check_output(["pgrep", "-P", str(os.getpid()), "caffeinate"], text=True).strip()
            deadline = time.monotonic() + 5
            while not blocked() and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(blocked())
        self.assertFalse(blocked())
