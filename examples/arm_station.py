"""Template for a joint-controlled arm. Copy it to a station directory as station.py.

It runs as is on Double, a software arm and camera. Write my_arm.py with an open_arm() that
returns the same five methods for the real devices, then set the constants for your arm.
Nothing here moves hardware unless both device="hardware" and motion=true are configured.
"""
import json
import threading
import time

import numpy as np

from simple_rua.real_robot import MotionStalled, RealRobotEnvironment

# Radians, base to tip. Name every joint, because "joint 1" can mean the first or the second.
# Start well inside the limits of the arm and the workspace.
LIMITS = {"base": (-1., 1.), "shoulder": (-1., 1.), "elbow": (-1., 1.)}
SPEED = .2                # Radians per second for the fastest joint. Start slow.
TOLERANCE = .01           # Largest joint error that counts as arrived.
FPS = 15


class Double:
    """The interface that Station needs. Calls come from two threads and must return promptly."""

    def __init__(self):
        self.lock = threading.Lock()
        self.start = self.target = [0.] * len(LIMITS)
        self.since, self.speed = time.monotonic(), SPEED

    def read_joints(self):
        """Measured positions in radians, never the last command."""
        far = max(abs(b - a) for a, b in zip(self.start, self.target))
        part = min(1., (time.monotonic() - self.since) * self.speed / far) if far else 1.
        return [a + (b - a) * part for a, b in zip(self.start, self.target)]

    def read_image(self):
        """The newest RGB image and its exposure time in time.monotonic_ns()."""
        stamp = time.monotonic_ns()
        rgb = np.zeros((360, 640, 3), np.uint8)
        for row, q in enumerate(self.read_joints()):
            x = 315 + round(300 * q)
            rgb[60 + 90 * row:120 + 90 * row, x:x+10] = 255
        return rgb, stamp

    def start_move(self, target, speed):
        """Begin one move and return at once."""
        with self.lock:
            self.start, self.target = self.read_joints(), list(target)
            self.since, self.speed = time.monotonic(), speed

    def halt(self):
        """Stop and hold. Must work from another thread at any time, also when idle."""
        with self.lock:
            self.start = self.target = self.read_joints()

    def close(self):
        """Release the devices without moving."""


class Station(RealRobotEnvironment):
    def __init__(self, task_id, device, *, instruction, motion):
        self.device = device
        self.cancel, self.gate = threading.Event(), threading.Lock()
        super().__init__(
            task_id, instruction=instruction, fps=FPS, tools=("move_j",) if motion else (), motion_timeout_s=30,
            robot={"description": "Absolute joint positions in radians, in the order of joint_order.",
                   "joint_order": list(LIMITS), "limits": LIMITS},
            policy=f"{__name__}:inspect")

    def capture(self):
        rgb, exposure_ns = self.device.read_image()
        return rgb, {"joints": self.device.read_joints()}, exposure_ns

    def validate_motion(self, tool, arguments):
        path = [self.device.read_joints(), *arguments["points"]]
        for point in path[1:]:
            if len(point) != len(LIMITS):
                raise ValueError(f"Expected {len(LIMITS)} joints")
            for q, (name, (low, high)) in zip(point, LIMITS.items()):
                if not low <= q <= high:
                    raise ValueError(f"The {name} joint at {q} is outside [{low}, {high}]")
        if sum(self.duration(a, b) for a, b in zip(path, path[1:])) > 20:
            raise ValueError("This path takes over 20 s. Send fewer or closer waypoints")

    @staticmethod
    def duration(a, b):
        return max(abs(y - x) for x, y in zip(a, b)) / SPEED

    def move_j(self, points):
        for index, target in enumerate(points, 1):
            limit = time.monotonic() + 1.5 * self.duration(self.device.read_joints(), target) + 1
            with self.gate:  # stop() sets cancel first, so no move can start after its halt.
                if self.cancel.is_set():
                    raise RuntimeError("Motion cancelled")
                self.device.start_move(target, SPEED)
            while self.error(target) > TOLERANCE:
                if self.cancel.wait(.02):
                    raise RuntimeError("Motion cancelled")
                if time.monotonic() > limit:
                    self.hold()
                    raise MotionStalled(f"Stopped before waypoint {index}", waypoint=index)
        return "completed"

    def error(self, target):
        return max(abs(a - b) for a, b in zip(self.device.read_joints(), target))

    def hold(self):
        """A stall may be reported as such only after a confirmed standstill."""
        self.device.halt()
        time.sleep(.3)
        before = self.device.read_joints()
        time.sleep(.2)
        if self.error(before) > TOLERANCE:
            raise RuntimeError("The arm still moves after halt()")

    def stop(self):
        self.cancel.set()
        with self.gate:
            self.device.halt()

    def disconnect(self):
        self.device.close()


def make(task_id=None, *, device="double", motion=False, instruction="Describe what the camera shows."):
    if type(motion) is not bool or device not in ("double", "hardware"):
        raise ValueError("Expected a JSON boolean for motion and double or hardware for device")
    if device == "hardware":
        from my_arm import open_arm
        arm = open_arm()
    else:
        arm = Double()
    return Station(task_id or "task", arm, instruction=instruction, motion=motion)


async def inspect(call, update):
    """Read-only check of the image and the measured state."""
    data = json.loads((await call("observe")).content[0].text)
    update(f"Captured {data['image_path']} with state {data['state']}")


async def nudge(call, update, joint="base", step=.05):
    """The first motion on hardware. Move one joint by about 3 degrees and return."""
    start = json.loads((await call("observe")).content[0].text)["state"]["joints"]
    index = list(LIMITS).index(joint)
    away = [q + step * (i == index) for i, q in enumerate(start)]
    for target in (away, start):
        data = json.loads((await call("move_j", points=[target])).content[0].text)
        if "error" in data:
            raise RuntimeError(f"Unexpected feedback: {data}")
        update(f"The {joint} joint measured {data['state']['joints'][index]:.3f}, commanded {target[index]:.3f}")
