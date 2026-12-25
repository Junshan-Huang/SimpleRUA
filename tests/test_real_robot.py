import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import numpy as np

from simple_rua.cli import check_agent
from simple_rua.environment import Frame
from simple_rua.real_robot import MotionStalled, RealRobotEnvironment
from simple_rua.system import host
from simple_rua.tools.bridge import Bridge


class Device(RealRobotEnvironment):
    def __init__(self, *, tools=("move_j", "solve_ik"), **kwargs):
        self.pixels = np.zeros((32, 64, 3), np.uint8)
        self.q = [0., 0.]
        self.calls = []
        self.started, self.release = Event(), Event()
        self.done = Event()
        self.stops = self.closed = 0
        super().__init__("station", instruction="Test", robot="Pair of joints", fps=20, tools=tools, **kwargs)

    def get_images(self):
        self.pixels.fill(round(self.q[0] * 100))
        return self.pixels

    def get_robot_state(self):
        return {"joints": self.q}

    def solve_ik(self, *, arm, **pose):
        return {"arm": arm, "joints": [.5]}

    def solve_fk(self, joints):
        return {"xyz": [*joints, 0.]}

    def validate_motion(self, tool, arguments):
        for point in arguments["points"]:
            if len(point) != 2 or not all(0 <= q <= 1 for q in point):
                raise ValueError("joint limits")

    def move_j(self, points):
        self.calls.append(points)
        self.started.set()
        if not self.release.wait(2):
            raise TimeoutError("driver not stopped")
        if self.stops:
            raise RuntimeError("driver stopped")
        self.q[:] = points[-1]
        self.done.set()
        return "completed"

    def stop(self):
        self.stops += 1
        self.release.set()

    def disconnect(self):
        self.closed += 1


class StationTests(unittest.TestCase):
    def start(self, device):
        self.addCleanup(device.close)
        self.enterContext(host.steady_timers(device.spec.fps))  # As the runner does.
        stop = Event()
        samples = device.stream(stop)
        self.addCleanup(samples.close)
        first = next(samples)
        self.assertIsInstance(first, Frame)
        self.assertEqual(first.tick, 0)
        self.assertIsNone(first.evaluation.success)
        return samples, stop, first

    def test_read_only_and_cleanup(self):
        device = Device(tools=())
        bridge = Bridge(Path("."), device, lambda *a, **k: None, shell=False)
        self.assertEqual(bridge.allowed, {"observe", "view_image", "get_robot_spec", "get_robot_state"})
        self.start(device)
        with self.assertRaises(ValueError):
            device.execute("move_j", {"points": [[1., 0.]]})
        device.close()
        device.close()
        self.assertEqual((device.closed, device.stops, device.calls), (1, 0, []))

    def test_require_explicit_hooks_and_valid_preview(self):
        for field in ("move_j", "validate_motion", "stop", "solve_ik"):
            with patch.object(Device, field, None), self.assertRaisesRegex(ValueError, field):
                Device()
        with patch.object(Device, "disconnect") as release, patch.object(Device, "get_images", return_value=None):
            with self.assertRaisesRegex(ValueError, "RGB"):
                Device()
            release.assert_called_once()

    def test_station_kinematics_and_native_state(self):
        import asyncio
        from simple_rua.tools.robot import create_server

        device = Device(tools=("solve_fk", "solve_ik"))
        self.start(device)
        for shell in (False, True):
            bridge = Bridge(Path("."), device, lambda *a, **k: None, shell=shell)
            self.assertTrue({"get_robot_state", "solve_fk", "solve_ik"} <= bridge.allowed)
            self.assertFalse({"execute", "move_j", "gripper"} & bridge.allowed)
            with patch.object(device, "get_robot_state", side_effect=AssertionError("unexpected sensor read")):
                state = bridge.call("get_robot_state", {})["data"]
                self.assertEqual(state, {"joints": [0., 0.]})
                state["joints"][0] = 1
                self.assertEqual(bridge.call("get_robot_state", {})["data"], {"joints": [0., 0.]})
            pose = dict(x=.2, y=.3, z=0., yaw=0., seed=[.1, .2])
            with patch.object(device, "solve_ik", return_value={"joints": [.2, .3]}) as solve:
                self.assertEqual(bridge.call("solve_ik", pose)["data"], {"joints": [.2, .3]})
                solve.assert_called_once_with(**pose)
            self.assertEqual(bridge.call("solve_fk", {"joints": [.2, .3]})["data"], {"xyz": [.2, .3, 0.]})
        server = create_server(Path("."), bridge.allowed)
        schemas = {t.name: t.inputSchema for t in asyncio.run(server.list_tools())}
        self.assertEqual(schemas["solve_fk"]["required"], ["joints"])
        self.assertIn("seed", schemas["solve_ik"]["properties"])
        self.assertNotIn("seed", schemas["solve_ik"]["required"])
        self.assertFalse(device.calls)
        with patch.object(Device, "solve_fk", None), self.assertRaisesRegex(ValueError, "solve_fk"):
            Device(tools=("solve_fk",))

    def test_plain_ik_does_not_advertise_or_accept_seed(self):
        import asyncio
        from simple_rua.tools.robot import create_server

        device = Device(tools=("solve_ik",))
        bridge = Bridge(Path("."), device, lambda *a, **kw: None, shell=True)
        server = create_server(Path("."), bridge.allowed)
        schemas = {t.name: t.inputSchema for t in asyncio.run(server.list_tools())}
        self.assertNotIn("solve_fk", schemas)
        self.assertNotIn("seed", schemas["solve_ik"]["properties"])
        self.start(device)
        with patch.object(device, "solve_ik") as solve:
            self.assertIn("error", bridge.call("solve_ik", {"seed": [.2, .3]}))
            solve.assert_not_called()

    def test_validation_before_actuation(self):
        device = Device()
        self.start(device)
        self.assertEqual(device.execute("solve_ik", dict(arm="left"))["joints"], [.5])
        for bad in ([], [[1.]], [[2., 0.]], [[float("nan"), 0.]]):
            with self.assertRaises(ValueError):
                device.validate_actions([dict(tool="move_j", points=[[0., 0.]]), dict(tool="move_j", points=bad)])
        with self.assertRaises(ValueError):
            device.execute("gripper", dict(width=0.))
        self.assertFalse(device.calls)

    def test_exposure_before_end_cannot_complete_motion(self):
        device = Device()
        samples, _, first = self.start(device)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(device.execute, "move_j", {"points": [[.25, 0.], [.5, 1.]]})
            self.assertTrue(device.started.wait(1))
            # Finish during the read. The first exposure still depicts the old position.
            def overlap():
                snapshot = RealRobotEnvironment.capture(device)
                snapshot = (snapshot[0], {"joints": snapshot[1]["joints"].copy()}, snapshot[2])
                device.release.set()
                self.assertTrue(device.done.wait(1))
                return snapshot
            with patch.object(device, "capture", overlap):
                self.assertEqual(next(samples).kind, "motion.begin")
                moving = next(samples)
            self.assertTrue(moving.moving)
            self.assertFalse(future.done())
            event, final = next(samples), next(samples)
            result = future.result(timeout=1)
        self.assertEqual((event.kind, result.step, result.end_tick, result.waypoint), ("motion.end", 1, final.tick, 2))
        self.assertFalse(final.moving)
        self.assertEqual(final.state, {"joints": [.5, 1.]})
        self.assertTrue((final.rgb == 50).all())
        self.assertTrue((first.rgb == 0).all())
        self.assertEqual(first.state, {"joints": [0., 0.]})
        self.assertEqual(device.execute("get_robot_state", {}), final.state)

    def test_stall_preserves_feedback(self):
        device = Device()
        samples, _, _ = self.start(device)
        def stalled(points):
            device.started.set()
            raise MotionStalled("blocked", waypoint=2)
        with patch.object(device, "move_j", stalled), ThreadPoolExecutor(1) as pool:
            job = pool.submit(device.execute, "move_j", dict(points=[[0., 0.], [1., 1.]]))
            self.assertTrue(device.started.wait(1))
            self.assertEqual(next(samples).kind, "motion.begin")
            end = next(samples)
            self.assertEqual(end.data["motion"], "stalled")
            self.assertFalse(next(samples).moving)
            result = job.result(timeout=1)
        self.assertEqual((result.motion, result.waypoint, result.detail), ("stalled", 2, "blocked"))

    def test_cancel_timeout_and_camera_fault_interrupt_sdk(self):
        for cause in ("cancel", "timeout", "camera", "close"):
            with self.subTest(cause=cause), ThreadPoolExecutor(1) as pool:
                device = Device(motion_timeout_s=.08 if cause == "timeout" else 1.)
                samples, stop, _ = self.start(device)
                job = pool.submit(device.execute, "move_j", dict(points=[[1., 1.]]))
                self.assertTrue(device.started.wait(1))
                if cause == "cancel":
                    stop.set()
                elif cause == "camera":
                    with patch.object(device, "get_images", side_effect=OSError("camera disappeared")):
                        with self.assertRaisesRegex(OSError, "camera disappeared"):
                            next(samples)
                elif cause == "close":
                    device.close()
                with self.assertRaises(RuntimeError):
                    job.result(timeout=1)
                self.assertEqual(device.stops, 1)
                self.assertFalse(device.done.is_set())
                with self.assertRaises(RuntimeError):
                    device.execute("move_j", dict(points=[[1., 1.]]))
                device.close()
                self.assertEqual((device.stops, device.closed), (1, 1))

    def test_bad_exposures_and_driver_error(self):
        for offset in (-1_000_000_000, 1_000_000_000, 0):
            device = Device()
            stream, _, first = self.start(device)
            with patch.object(device, "capture", return_value=(first.rgb, first.state, first.mono_ns + offset)):
                with self.assertRaises(RuntimeError):
                    next(stream)
        device = Device()
        self.start(device)
        with patch.object(device, "move_j", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "measured completion"):
                device.execute("move_j", dict(points=[[0., 0.]]))
        self.assertEqual(device.stops, 1)

    def test_host_check(self):
        with patch("simple_rua.tools.sandbox.check") as shell, patch("shutil.which", return_value=sys.executable):
            check_agent("scripted")
            shell.assert_not_called()
            if os.name == "nt":
                with patch("simple_rua.system.windows.win_analysis.Analysis") as analysis:
                    check_agent("codex")
                    analysis.assert_called_once()
                shell.assert_not_called()
                return
            check_agent("codex")
            shell.assert_called_once()
        with patch("shutil.which", return_value="/usr/bin/false"), self.assertRaisesRegex(RuntimeError, "--version"):
            check_agent("codex")

    def test_external_station_cli(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            examples = Path(__file__).resolve().parents[1] / "examples"
            source = (examples / "local_station.py").read_text()
            (root / "local_station.py").write_text(source)
            env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(root), *sys.path]))
            subprocess.run([sys.executable, "-B", "-m", "simple_rua.cli", "run", "--env", "local_station:make",
                            "--config", '{"motion":true}', "--agent", "scripted", "--policy", "local_station:demo_move"],
                           cwd=root, env=env, check=True, timeout=60)
            run, = (root / "output").iterdir()
            result = json.loads((run/"result.json").read_text())
            self.assertEqual((result["status"], result["step"], result["success"]), ("finished", 1, None))
            self.assertTrue((run / "obs/step-001.png").is_file())
            replay = json.loads((run / "video/replay/index.json").read_text())
            self.assertEqual(replay["motions"][0]["status"], "completed")


class ArmTemplate(unittest.TestCase):
    """Station authors copy examples/arm_station.py, so its safety logic is tested here."""

    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(Path(__file__).parents[1] / "examples"), *sys.path]))
        import arm_station
        self.module = arm_station
        self.enterContext(patch.object(arm_station, "SPEED", 2.))

    def start(self):
        station = self.module.make(motion=True)
        stop, ready = Event(), Event()

        def pump():
            with host.steady_timers(station.spec.fps):
                for _ in station.stream(stop):
                    ready.set()

        pool = ThreadPoolExecutor(1)
        self.addCleanup(station.close)
        self.addCleanup(pool.shutdown)
        self.addCleanup(stop.set)
        pool.submit(pump)
        self.assertTrue(ready.wait(2))
        return station, stop

    def test_read_only_by_default(self):
        station = self.module.make(instruction="Touch the red block")
        self.addCleanup(station.close)
        self.assertEqual((station.spec.tools, station.spec.instruction), ((), "Touch the red block"))
        with self.assertRaises(ValueError):
            self.module.make(motion="yes")
        with self.assertRaises(ImportError):  # Hardware needs the author's own driver.
            self.module.make(device="hardware")

    def test_motion_and_rejection(self):
        station, _ = self.start()
        result = station.execute("move_j", {"points": [[.2, 0., -.2], [.1, .1, .1]]})
        self.assertEqual((result.motion, result.waypoint), ("completed", 2))
        self.assertLess(station.error([.1, .1, .1]), self.module.TOLERANCE)
        with patch.object(station.device, "start_move") as send:
            for points in ([[1.1, 0., 0.]], [[0., 0.]], [[1., 1., 1.], [-1., -1., -1.]] * 20):
                with self.assertRaises(ValueError):
                    station.execute("move_j", {"points": points})
        send.assert_not_called()

    def test_stall_follows_a_confirmed_halt(self):
        station, _ = self.start()
        with patch.object(station.device, "start_move"), patch.object(station.device, "halt") as halt:
            result = station.execute("move_j", {"points": [[.1, 0., 0.]]})
        self.assertEqual((result.motion, result.waypoint), ("stalled", 1))
        halt.assert_called()

    def test_stop_holds_position(self):
        station, stop = self.start()
        with patch.object(self.module, "SPEED", .2), ThreadPoolExecutor(1) as pool:
            future = pool.submit(station.execute, "move_j", {"points": [[1., 0., 0.]]})
            while station.device.read_joints()[0] < .02 and not future.done():
                stop.wait(.01)
            stop.set()
            with self.assertRaisesRegex(RuntimeError, "Station fault"):
                future.result(timeout=5)
        held = station.device.read_joints()
        Event().wait(.1)
        self.assertEqual(station.device.read_joints(), held)
        self.assertLess(held[0], .5)
        with self.assertRaisesRegex(RuntimeError, "cancelled"):  # No later command may start.
            station.move_j([[0., 0., 0.]])
