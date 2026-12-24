"""Copy this file into a separate directory. Both camera and controller are synthetic."""
import asyncio
import json
import threading
import time

import numpy as np

from simple_rua.real_robot import RealRobotEnvironment


class DemoStation(RealRobotEnvironment):
    def __init__(self, task_id, motion):
        self.position = 0.
        self.cancel = threading.Event()
        super().__init__(
            task_id, instruction="Observe the white marker on a synthetic one-axis stage.",
            robot={"description": "One joint in radians, range [-1, 1]. The marker moves right as q increases."},
            fps=15, tools=("move_j",) if motion else (), policy="local_station:inspect_camera")

    def capture(self):
        # Take one snapshot of the device. Pixels and telemetry share its timestamp.
        stamp = time.monotonic_ns()
        q = self.position
        rgb = np.zeros((360, 640, 3), dtype=np.uint8)
        x = 315 + round(300 * q)
        rgb[80:280, x:x+10] = 255
        return rgb, {"joints": [q]}, stamp

    def validate_motion(self, tool, arguments):
        for point in arguments["points"]:
            if len(point) != 1 or not -1 <= point[0] <= 1:
                raise ValueError("Expected one joint in [-1, 1]")

    def move_j(self, points):
        # Simulate a blocking SDK. A real driver must verify completion from feedback.
        for target, in points:
            start = self.position
            for i in range(1, 11):
                if self.cancel.wait(.03):
                    raise RuntimeError("Motion cancelled")
                self.position = start + (target - start) * i / 10
        return "completed"

    def stop(self):
        self.cancel.set()


def make(task_id=None, *, motion=False):
    if type(motion) is not bool:
        raise ValueError("motion must be a JSON boolean")
    return DemoStation(task_id or "camera_check", motion)


async def inspect_camera(call, update):
    for _ in range(3):
        reply = await call("observe")
        data = json.loads(reply.content[0].text)
        update(f"Captured {data['image_path']} with state {data['state']}")
        await asyncio.sleep(.3)


async def demo_move(call, update):
    """These waypoints are for DemoStation only."""
    update("Moving the synthetic marker.")
    reply = await call("move_j", points=[[-.5], [.5]])
    data = json.loads(reply.content[0].text)
    if "error" in data or data["state"]["joints"] != [.5]:
        raise RuntimeError(f"Unexpected feedback: {data}")
    update("Verified the final marker position.")
