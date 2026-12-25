"""A station supplies sensor reads and blocking SDK calls. SimpleRUA owns the episode."""

from collections import deque
from copy import deepcopy
from dataclasses import replace
import json
import math
import threading
import time

from .environment import KINEMATICS, MOTIONS, Evaluation, Event, Frame, MotionResult, TaskSpec


class MotionStalled(Exception):
    """A controlled, confirmed stop at a one-based waypoint. Feedback is still valid."""

    def __init__(self, message, *, waypoint=1):
        super().__init__(message)
        self.waypoint = waypoint


class RealRobotEnvironment:
    """Subclass in a station directory. No device or simulator packages are imported here.

    Supply get_images() -> RGB and get_robot_state() -> dict, or override capture()
    for timestamped hardware. Enable tools explicitly. Motion hooks block until
    measured completion and return "completed", or raise MotionStalled after a stop.
    """

    def __init__(self, task_id, *, robot, instruction=None, goal=None, fps=30, tools=(),
                 motion_timeout_s=15., policy=None, metadata=None):
        self._cv = threading.Condition()
        self._abort_lock = threading.Lock()
        self._events = deque()
        self._step = 0
        self._last = self._stop = None
        self._worker = self._result = self._failure = None
        self._closed = False
        self._timeout = motion_timeout_s
        try:
            if type(fps) is not int or fps <= 0:
                raise ValueError("Expected a positive integer fps")
            self._max_age = 3_000_000_000 // fps
            tools = tuple(tools)
            for name in tools:
                if name not in (*MOTIONS, *KINEMATICS) or not callable(getattr(self, name, None)):
                    raise ValueError(f"Unsupported or missing tool: {name}")
            if set(tools).intersection(MOTIONS):
                if not 0 < motion_timeout_s <= 90:
                    raise ValueError("Expected 0 < motion_timeout_s <= 90")
                for name in ("validate_motion", "stop"):
                    if not callable(getattr(self, name, None)):
                        raise ValueError(f"Motion tools require {name}()")
                self.validate_actions = self._validate_actions
            rgb, _, self._stamp = self._read()
            self.spec = TaskSpec(task_id, instruction, robot, rgb, fps, goal=goal, tools=tools,
                                 policy=policy, metadata=dict(metadata or {}, backend="real_robot"))
        except BaseException:
            self.close()
            raise

    def capture(self):
        """Override for synchronized sensors. Use the earliest exposure in host monotonic ns."""
        stamp = time.monotonic_ns()
        return self.get_images(), self.get_robot_state(), stamp

    def _read(self):
        import numpy as np

        rgb, state, stamp = self.capture()
        if not isinstance(rgb, np.ndarray) or rgb.ndim != 3 or rgb.shape[2] != 3 or rgb.dtype != np.uint8:
            raise ValueError("Expected H x W x 3 RGB uint8")
        if not isinstance(state, dict):
            raise TypeError("Robot state must be a public dictionary")
        state = deepcopy(state)
        json.dumps(state, allow_nan=False)
        rgb = rgb.copy()
        if type(stamp) is not int or not 0 <= time.monotonic_ns() - stamp <= self._max_age:
            raise RuntimeError("Stale or future sensor timestamp")
        return rgb, state, stamp

    def evaluate(self, rgb, state):
        """Optional per-frame task verdict. Physical success defaults to unknown."""
        return Evaluation()

    def stream(self, stop):
        if self._stop is not None or self._closed:
            raise RuntimeError("Create a fresh station for each episode")
        self._stop = stop
        tick = step = 0
        moving = False
        period = 1 / self.spec.fps
        try:
            while not stop.is_set() and not self._closed:
                deadline = time.monotonic() + period
                # Python 3.11 on Windows can put preview and first exposure in
                # the same GetTickCount64 tick. Wait before sampling, never relabel a frame.
                if tick == 0 and time.monotonic_ns() == self._stamp:
                    stop.wait(time.get_clock_info("monotonic").resolution)
                with self._cv:
                    queued = len(self._events)
                rgb, state, stamp = self._read()
                if stop.is_set() or self._closed:
                    return
                if rgb.shape != self.spec.start.shape or stamp <= self._stamp:
                    raise RuntimeError("Camera dimensions changed or capture time did not advance")
                self._stamp = stamp
                wall = time.time_ns() - (time.monotonic_ns() - stamp)
                report = self.evaluate(rgb, state)
                events = []
                with self._cv:
                    if self._failure:
                        raise RuntimeError("Station fault") from self._failure
                    # A camera read can overlap an entire motion. Only an exposure
                    # taken after its end can satisfy the bridge's end_tick.
                    # Equal clock ticks cannot prove a motion ended before exposure.
                    while self._events and self._events[0].mono_ns <= stamp:
                        if self._events[0].mono_ns == stamp and len(events) >= queued:
                            break
                        event = self._events.popleft()
                        events.append(replace(event, tick=tick))
                        step = event.data["step"]
                        moving = event.kind == "motion.begin"
                        if not moving:
                            self._result = MotionResult(step, tick, event.data["motion"],
                                                        event.data["waypoint"], event.data["detail"])
                    gap = state.get("width")
                    self._last = Frame(tick, rgb, state, report, step, moving,
                                       gripper_gap_m=float(gap) if isinstance(gap, (int, float)) else None,
                                       mono_ns=stamp, wall_ns=wall)
                    self._cv.notify_all()
                yield from events
                yield self._last
                tick += 1
                stop.wait(max(0., deadline - time.monotonic()))
        finally:
            stop.set()
            self._abort()

    def _validate(self, tool, args):
        if tool not in MOTIONS or tool not in self.spec.tools:
            raise ValueError(f"Unavailable motion: {tool}")
        if tool == "gripper":
            if not math.isfinite(args["width"]) or args["width"] < 0:
                raise ValueError("Expected a finite nonnegative gap")
        else:
            points = args["points"]
            if not points or not points[0]:
                raise ValueError("Expected nonempty waypoints")
            width = {"move_l": 7, "move_xyzyaw": 4}.get(tool, len(points[0]))
            if not all(len(row) == width and all(map(math.isfinite, row)) for row in points):
                raise ValueError("Expected finite waypoints of consistent size")
        if self.validate_motion(tool, args) is not None:
            raise ValueError("validate_motion must raise on rejection and return None on acceptance")

    def _validate_actions(self, actions):
        if len(actions) * self._timeout > 90:
            raise ValueError("Batch exceeds the bridge timeout. Split the actions.")
        for action in actions:
            self._validate(action["tool"], {k: v for k, v in action.items() if k != "tool"})

    def _ready(self):
        if self._closed or self._failure or self._stop is None or self._stop.is_set():
            raise RuntimeError("Station is stopped or unavailable")
        if self._last is None or time.monotonic_ns() - self._last.mono_ns > self._max_age:
            raise RuntimeError("No fresh sensor feedback")

    def _drive(self, tool, args):
        try:
            with self._cv:
                self._ready()
                self._step += 1
                self._events.append(Event("motion.begin", 0, dict(step=self._step, tool=tool, **deepcopy(args))))
            count = len(args["points"]) if "points" in args else 1
            try:
                status = getattr(self, tool)(**args)
                if status != "completed":
                    raise RuntimeError("Motion hook must confirm measured completion")
                index, detail = count, ""
            except MotionStalled as exc:
                if not 1 <= exc.waypoint <= count:
                    raise ValueError("Invalid stalled waypoint") from exc
                status, index, detail = "stalled", exc.waypoint, str(exc)
            with self._cv:
                self._events.append(Event("motion.end", 0, dict(step=self._step, motion=status,
                                                               waypoint=index, detail=detail)))
        except BaseException as exc:
            with self._cv:
                if self._failure is None:
                    self._failure = exc
                self._cv.notify_all()

    def execute(self, tool, arguments):
        with self._cv:
            self._ready()
            if tool == "get_robot_state":
                return deepcopy(self._last.state)
            if tool not in self.spec.tools:
                raise ValueError(f"Unavailable tool: {tool}")
        if tool == "solve_ik" and "seed" in arguments and "solve_fk" not in self.spec.tools:
            raise ValueError("This station does not support an IK seed")
        if tool in KINEMATICS:
            return getattr(self, tool)(**arguments)
        self._validate(tool, arguments)
        with self._cv:
            self._ready()
            if self._worker is not None:
                raise RuntimeError("Station is busy")
            self._result = None
            deadline = time.monotonic() + self._timeout
            self._worker = threading.Thread(target=self._drive, args=(tool, arguments), daemon=True)
            self._worker.start()
            while self._failure is None:
                try:
                    self._ready()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Motion deadline expired")
                except (RuntimeError, TimeoutError) as exc:
                    self._failure = exc
                    break
                if self._result is not None:
                    self._worker = None
                    return self._result
                self._cv.wait(min(.02, remaining))
        # The runner drains the bridge before close(). Interrupt the SDK now.
        self._abort()
        raise RuntimeError(f"Station fault: {self._failure}") from self._failure

    def _abort(self):
        # Cancellation, camera failure and the command deadline can race.
        with self._abort_lock:
            with self._cv:
                worker = self._worker
                if worker is None:
                    return
                self._worker = None
                if self._failure is None:
                    self._failure = RuntimeError("Station stopped during motion")
                self._cv.notify_all()
            self.stop()
            worker.join(timeout=1)
            if worker.is_alive():
                raise RuntimeError("Controller did not release the motion call after stop()")

    def disconnect(self):
        """Release the local SDK and cameras, including after failed preview."""

    def close(self):
        with self._cv:
            if self._closed:
                return
            self._closed = True
            self._cv.notify_all()
        try:
            self._abort()
        finally:
            self.disconnect()
