"""Serial, demand-driven Panda execution. One owner advances the world through all T events."""
from collections import deque
from dataclasses import asdict, dataclass
import os
import threading
import time

import numpy as np
import sapien

from simple_rua.environment import Frame, bridge_call
from simple_rua.recording.target import Camera, NS, TargetClock

from .physics import Physics, PHYSICS_HZ
from .robot import observe


@dataclass(frozen=True)
class Profile:
    camera: Camera
    plan_ns: int
    image_ns: int
    tool_ns: int
    decision_ns: int | None = None
    shell_ns: int | None = None
    decisions_ns: tuple[int, ...] = ()
    plans_ns: tuple[int, ...] = ()

    def __post_init__(self):
        for duration in (self.plan_ns, self.image_ns, self.tool_ns, self.decision_ns, self.shell_ns,
                         *self.decisions_ns, *self.plans_ns):
            if duration is not None and (type(duration) is not int or duration < 0):
                raise ValueError("Expected nonnegative integer latencies in ns")


class TargetPanda:
    def __init__(self, env, profile):
        self.env, self.spec, self.profile = env, env.spec, profile
        self.camera = profile.camera
        if self.camera.hz != self.spec.fps:
            raise ValueError("Camera and recording rates must match")
        self.clock = TargetClock(PHYSICS_HZ, round(self.spec.metadata["time_limit_s"]*NS))
        self.spec.metadata.update(target_profile=asdict(profile), revalidate_static_frames=False)
        self.period = self.clock.period
        self.now = self.frame = self.seq = 0
        self.anchor = self.submission = self.request = None
        self.timed_out = False
        self.recent = deque(maxlen=3+self.camera.hz*self.camera.latency_ns//NS)
        self.steps = []
        self.decision_index = 0
        self.plans = iter(profile.plans_ns)

    def timestamp(self, event, host_ns):
        """External computation runs only between serial replies and the next input."""
        if event == "agent.start":
            self.anchor = host_ns
        if self.anchor is None:
            return self.now
        cost = self.profile.decision_ns
        if self.decision_index < len(self.profile.decisions_ns):
            cost = self.profile.decisions_ns[self.decision_index]
        if cost is None:
            cost = max(0, host_ns-self.anchor)
        elif event not in ("agent.submitted", "agent.reaped", "tool.begin"):
            cost = 0
        value = min(self.clock.limit, self.now+cost)
        if event == "tool.begin":
            self.request = value
        if event in ("agent.submitted", "agent.reaped") and self.submission is None:
            self.submission = value
        return self.submission if self.submission is not None else value

    def send(self, event):
        self.bridge.log(event.kind, source="environment", tick=event.tick, data=event.data,
                        mono_ns=event.mono_ns, wall_ns=event.wall_ns)

    def record(self, kind, start, **data):
        self.seq += 1
        self.bridge.log("target."+kind, source="environment", tick=self.physics.tick,
                        data=dict(seq=self.seq, call=bridge_call.get(), start_ns=start,
                                  end_ns=self.now, **data))

    def sample(self, terminal=False):
        p = self.physics
        start = time.monotonic_ns()
        row = p.snapshot()
        timing = dict(physics_pid=os.getpid(), measured_ns=time.monotonic_ns(), advances=self.steps)
        self.steps = []
        timing["received_ns"] = time.monotonic_ns()
        timing["render_start_ns"] = time.monotonic_ns()
        self.env.arm.qpos = np.array(row["q"])
        for key, pose in row["poses"].items():
            self.env.scene.objects[key].entity.set_pose(sapien.Pose(pose[:3], pose[3:]))
        rgb = observe(self.env.scene.scene, self.env.camera)
        timing["render_end_ns"] = time.monotonic_ns()
        row["host"] = timing
        timing["evaluate_start_ns"] = time.monotonic_ns()
        result = self.env.evaluate(row, self.now/NS)
        timing["evaluate_end_ns"] = time.monotonic_ns()
        state = row["state"]
        public = {k: state[k] for k in ("joints", "xyz", "quat_wxyz", "width", "yaw_deg") if k in state}
        frame = Frame(p.tick, rgb, public, result, p.step, row["moving"], mono_ns=start,
                      gripper_gap_m=state["width"], host=timing, target_ns=self.now, terminal=terminal)
        if not terminal:
            self.recent.append(frame)
            self.frame += 1
        return frame

    def until(self, end, *, job=None):
        """Process controls before equal-time exposures. Never step past a completed motion."""
        p = self.physics
        if end < self.now:
            raise ValueError("Cannot rewind target time")
        while self.now < end:
            exposure = self.camera.exposure(self.frame)
            self.now = min(end, exposure, (p.tick+1)*self.period)
            if self.now == (p.tick+1)*self.period:
                start = time.monotonic_ns()
                with p.lock:
                    p.advance()
                self.steps.append((start, time.monotonic_ns()))
            if self.now == exposure:
                self.recorder.append(self.sample(), self.bridge.publish)
            if job is not None and "result" in job:
                break
        if self.now == self.clock.limit:
            self.timed_out = True
            self.stop.set()

    def charge(self, kind, duration, **fields):
        start = self.now
        self.until(min(start + duration, self.clock.limit))
        self.record(kind, start, **fields)
        if self.timed_out:
            raise TimeoutError("Target deadline reached")

    def released(self):
        self.anchor = time.monotonic_ns()

    def begin(self, key, tool):
        if self.submission is not None:
            raise RuntimeError("Agent already submitted")
        ready = self.request
        self.anchor = None
        self.decision_index += 1
        self.charge("decision", ready-self.now, tool=tool)
        self.charge("dispatch", self.profile.tool_ns)

    def complete(self, key, tool, meta):
        if "shell_end_ns" in meta:
            cost = self.profile.shell_ns
            self.charge("shell", meta["shell_end_ns"]-meta["shell_start_ns"] if cost is None else cost)

    def validate_actions(self, actions):
        self.physics.validate_actions(actions)
        self.charge("validate", self.profile.plan_ns)

    def execute(self, tool, args):
        p = self.physics
        if tool == "get_robot_state":
            return p.measure()
        if tool == "solve_ik":
            solution = p.solve_ik(**args)
            self.charge("ik", self.profile.plan_ns)
            return solution
        snapshot = p.planning_state()
        self.charge("plan", next(self.plans, self.profile.plan_ns), plan_tick=snapshot[0])
        self.charge("grid", -self.now % self.period)
        start = self.now
        p.call = bridge_call.get()
        try:
            req = p.submit(tool, args, snapshot=snapshot)
            self.until(self.clock.limit, job=req)
            self.record("motion", start, step=p.step, tool=tool)
            if self.timed_out:
                raise TimeoutError("Target deadline reached during motion")
            return req["result"]
        finally:
            p.call = None

    def observe(self, key, end_tick):
        frame = self.camera.observe(self.now, end_tick*self.period)
        self.charge("camera", frame["ready_ns"]-self.now, **frame)
        sample = next(s for s in self.recent if s.target_ns == frame["sample_ns"])
        if sample.tick < end_tick:
            raise ValueError("Feedback precedes motion completion")
        return sample

    def image(self, key, sample):
        self.charge("image", self.profile.image_ns, frame=sample.host["frame"])

    def stream(self, stop, server, recorder, bridge):
        self.stop, self.recorder, self.bridge = stop, recorder, bridge
        self.physics = Physics(self.env.load(self.env.directory), self.env.gripper, self, None, stop)
        yield self.sample()
        while not stop.is_set():
            server.handle_request()
            if (self.profile.decision_ns is None and self.decision_index >= len(self.profile.decisions_ns)
                    and self.submission is None and self.anchor is not None
                    and time.monotonic_ns()-self.anchor >= self.clock.limit-self.now):
                self.submission = self.clock.limit
                stop.set()
        end = self.submission if self.submission is not None else self.now
        self.anchor = None
        start = self.now
        self.until(end)
        if (self.now + 500)//1000 > self.recorder.pts:
            self.recorder.append(self.sample(terminal=True), bridge.publish)
        self.record("timeout" if self.timed_out else "finish", start)
