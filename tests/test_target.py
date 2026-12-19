"""Causality and absolute grids for deployment-time experiments."""
from importlib.util import find_spec
import unittest

from simple_rua.recording.target import Camera, NS, TargetClock


class Target(unittest.TestCase):
    def test_camera(self):
        cam = Camera()
        self.assertEqual(cam.observe(0)["ready_ns"], 10_000_000)
        self.assertEqual(cam.exposure(30*900), 900*NS)
        self.assertEqual(cam.observe(43_333_333)["frame"], 0)
        self.assertEqual(cam.observe(43_333_334)["frame"], 1)
        self.assertEqual(cam.observe(50_000_000, 33_333_334)["frame"], 1)
        self.assertEqual(cam.observe(50_000_000, 33_333_335)["ready_ns"], 76_666_667)
        self.assertEqual(cam.observe(100_000_000, 100_000_000)["ready_ns"], 110_000_000)
        slow = Camera(hz=5)
        self.assertEqual(slow.observe(100_000_000)["frame"], 0)
        self.assertEqual(slow.observe(100_000_001)["ready_ns"], 210_000_000)
        with self.assertRaises(ValueError):
            Camera(max_age_ns=1)

    def test_dependencies_and_resources(self):
        clock = TargetClock(250, 10*NS)
        clock.schedule("sense", 10_000_000)
        clock.schedule("plan", 3*NS+1, after=["sense"], resource="cpu")
        clock.schedule("infer", 2*NS, after=["sense"], resource="remote")
        action = clock.schedule("motion", NS, after=["plan", "infer"], align=True)
        self.assertEqual(action["start_ns"], 3_012_000_000)
        self.assertEqual(clock.schedule("audit", 1, resource="cpu")["start_ns"], 3_010_000_001)
        limit = clock.schedule("finish", 8*NS, after=["motion"])
        self.assertEqual(limit["end_ns"], 10*NS)
        self.assertTrue(limit["timeout"])
        with self.assertRaises(KeyError):
            clock.schedule("invalid", 1, after=["future"])


@unittest.skipUnless(find_spec("sapien"), "install the Panda environment")
class SerialClock(unittest.TestCase):
    """Exercise the real target driver with a synthetic stepper and no GPU."""
    def setUp(self):
        from types import SimpleNamespace
        from threading import Event, Lock
        from unittest.mock import Mock
        from simple_rua_envs.panda.target import TargetPanda, Profile

        spec = SimpleNamespace(fps=30, metadata={"time_limit_s": 1})
        self.driver = TargetPanda(SimpleNamespace(spec=spec), Profile(Camera(), 8, 10, 2))
        driver = self.driver
        driver.stop = Event()
        driver.frame = 1
        driver.bridge = Mock()
        driver.recorder = Mock()
        p = driver.physics = SimpleNamespace(tick=0, lock=Lock())
        p.advance = lambda: setattr(p, "tick", p.tick+1)

        def sample():
            driver.frame += 1
            return driver.now, p.tick

        driver.sample = sample

    def test_same_time_and_deadline(self):
        d = self.driver
        d.until(100_000_000)
        self.assertEqual(d.recorder.append.call_args.args[0], (100_000_000, 25))
        with self.assertRaises(TimeoutError):
            d.charge("decision", NS)
        self.assertEqual((d.now, d.physics.tick), (NS, 250))
        self.assertTrue(d.stop.is_set())

    def test_external_wait_measured_only_once(self):
        d = self.driver
        d.timestamp("agent.start", 100)
        d.timestamp("tool.begin", 1100)
        d.begin(1, "observe")
        self.assertEqual(d.now, 1002)
        self.assertEqual(d.timestamp("target.camera", 700_000_000), 1002)
        d.anchor = 700_000_000
        self.assertEqual(d.timestamp("agent.submitted", 700_000_005), 1007)
        self.assertEqual(d.timestamp("agent.reaped", 999_000_000), 1007)


class Presentation(unittest.TestCase):
    def test_public_submission_and_video_use_target_time(self):
        from simple_rua.replay.index import session
        events = [dict(event="message", text="done", mono_ns=9000000, target_ns=3000000),
                  dict(event="agent.submitted", mono_ns=9000000, target_ns=3000000)]
        _, notes, _ = session(None, None, events, lambda x: x)
        self.assertEqual(notes, [dict(ms=3, text="done", final=True)])
