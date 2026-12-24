# Connect a local robot

Give this guide to the coding agent on the station computer. Keep local SDKs, calibration and hardware code in a separate directory. The task agent uses the same MCP calls as a simulated task. SimpleRUA handles sampling, command dispatch, feedback, video and replay. The station owns device timing, interlocks, path validation, measured completion and fault handling.

## Try the interface without hardware

Use Linux with Python 3.11 or newer, FFmpeg with libx264 and libass, ffprobe and DejaVu fonts. On a Mac, [install the macOS dependencies](macos.md#install) instead. Set `SIMPLE_RUA` to the checkout's absolute path. Run the following in a new station directory. These commands use synthetic pixels and a software controller. No model, GPU or simulator package is needed.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install "${SIMPLE_RUA}[run]"
cp "$SIMPLE_RUA/examples/local_station.py" .
export PYTHONPATH="$PWD"

simple-rua doctor --agent scripted --env local_station:make
simple-rua render --env local_station:make --task preview
simple-rua run --env local_station:make --agent scripted
simple-rua run --env local_station:make --agent scripted --task demo_move \
    --config '{"motion":true}' --policy local_station:demo_move
```

The first run exposes observations only. The second moves a synthetic marker and checks the returned joint measurement. Inspect the images in `obs/`, the tool and motion events in `trace/session.jsonl`, `video/scene.mp4`, the replay and `result.json`. The default success verdict is unknown. A finished client does not establish task success. Keep the demo's motion policy separate from all hardware code.

For a native agent, run e.g. `simple-rua doctor --agent codex` first. See the host checks for [Linux](linux.md) or [macOS](macos.md) and [agent setup](agents.md).

## Start with a read-only station

Save this as `station.py` next to `local_station.py`. Implement `my_devices.open_sensors` locally. The returned object in this example provides the station description, rate, synchronized sensor reads and cleanup. Only the [base class](../src/simple_rua/real_robot.py) and its hooks are part of SimpleRUA.

```python
from simple_rua.real_robot import RealRobotEnvironment


class Station(RealRobotEnvironment):
    def __init__(self, task_id, sensors):
        self.sensors = sensors
        super().__init__(task_id, robot=sensors.description, fps=sensors.fps,
                         instruction="Inspect the camera and robot state.", tools=())

    def capture(self):
        rgb, state, exposure_ns = self.sensors.read_pair(timeout_s=1)
        return rgb, state, exposure_ns

    def disconnect(self):
        self.sensors.close()


def make(task_id=None, *, profile="desk"):
    from my_devices import open_sensors
    return Station(task_id or "camera_check", open_sensors(profile))
```

```sh
simple-rua doctor --env station:make --agent scripted
simple-rua render --env station:make --config '{"profile":"desk"}'
simple-rua run --env station:make --config '{"profile":"desk"}' \
    --agent scripted --policy local_station:inspect_camera
```

On a Mac, first [prepare permissions, ports and timing](macos.md#prepare-the-mac-for-a-real-station).

Import and construction must not enable drives, home a robot or send targets. `doctor --env` imports the factory without calling it. Construction reads a preview even for `render`. Set up the devices before calling `super().__init__`. Clean up partial failures in your own opening code. The base class calls `disconnect()` on preview failure and on close. The first streamed frame supplies the actual opening image and state.

### Camera and telemetry

- For simple, fresh, unbuffered sensors implement `get_images() -> rgb` and `get_robot_state() -> dict`. The base class uses the host monotonic time immediately before these two reads. The camera hook returns one RGB array. Combine multiple views locally.
- For buffered or synchronized cameras override `capture() -> (rgb, state, exposure_ns)`. Use the earliest exposure mapped to the host's `time.monotonic_ns()` domain. Pair robot measurements with the image by timestamp. Check inter-camera skew, telemetry age and sequence numbers in the driver. Never refresh the timestamp of an old image.
- Use fixed even dimensions and RGB uint8 with shape `(height, width, 3)`. Convert BGR locally. State must be public, finite and JSON-compatible. The base class copies both buffers, supplies ticks and timestamps, and caches measurements for the scripted `get_robot_state` tool. The sensor hook runs on the stream thread while the motion hook can run on a worker. Keep reads bounded and SDK access thread-safe. A blocked sensor call can block the stream.
- `fps` limits sampling rate. Timestamps must increase, must not be in the future and must be within three frame periods of the host clock. This is also the feedback freshness budget during motion. A software time check cannot detect frozen pixels stamped as new. Measure latency on the actual host under load.
- Pass `goal=rgb` to enable `observe_goal`. Optionally override `evaluate(rgb, state)` to return an [Evaluation](evaluation.md) per frame. The default emits `Evaluation(success=None)` on every frame for replay compatibility. Keep private scores and credentials out of the observation, robot spec, command arguments and logs.

## Connect an existing motion controller

Keep servo control, limits, watchdogs and emergency stopping independent of the task agent and Python recorder. The station integrator must verify protective measures for the application. See the [OSHA robot systems guide, sections VII–VIII](https://www.osha.gov/otm/section-4-safety-hazards/chapter-4). A software timeout or `stop()` call cannot guarantee a physical stop.

Leave tools empty during sensor commissioning. Enable only implemented tools on the station side, for example `tools=("move_j", "solve_ik")`. Never let a model enable motion through tool arguments. Use a separate offline controller double before live testing.

| Station hook | Contract |
| --- | --- |
| `validate_motion(tool, arguments)` | Required for motion. Check the complete command, station readiness, dimensions, units, limits, clearance and interlocks. Raise `ValueError` or `RuntimeError` before writing anything. Return `None` on acceptance. Validation can run more than once. |
| `move_j(points)`, `move_l(points)`, `move_xyzyaw(points)`, `gripper(width)` | Implement the selected [primitives](primitives.md). One command at a time runs on a worker while observations continue. Block until verified by device feedback, then return the literal `"completed"`. A transmission acknowledgement does not establish completion. |
| `stop()` | Required for motion. From a different thread, inhibit new writes, invoke the controller's stop procedure and unblock the active call. Make the stop and dispatch paths race-safe even if cancellation arrives just before SDK submission. |
| `solve_ik(x, y, z, yaw=None, quat_wxyz=None, arm=None)` | Optional, bounded and read-only. Return a public dictionary containing `joints`. Reject unsupported poses or arm names. |
| `disconnect()` | Release device workers, cameras and controller handles. The base class owns `close()`. |

**Motion outcomes.** A controlled stop with confirmed valid feedback can raise `MotionStalled("blocked", waypoint=2)` from `simple_rua.real_robot`. The waypoint index starts at one. This returns the measured observation and an error and skips later actions in a batch. For unknown execution state, loss of feedback or a controller fault, raise an exception. Faults inhibit further dispatch in this episode. Never retry an uncertain command automatically.

**Timing.** The base class emits motion begin and end events, assigns step numbers, and waits for an exposure taken after the outcome. The default `motion_timeout_s=15` includes that wait. The bridge serializes calls. An `execute` batch is prevalidated, rechecked before each action, and bounded by `number of actions × motion_timeout_s <= 90` seconds. Give every SDK call its own deadline. On cancellation or a fault during motion, SimpleRUA calls `stop()` and waits up to one second for the worker after the hook returns. A worker that fails to return is an error. The framework cannot forcibly interrupt a vendor library.

### Dual YAM conventions for AsPictured

- For the same view as Newton use `np.vstack((top, np.hstack((left_wrist, right_wrist))))`. The top image is 1280 × 720 and each wrist is 640 × 360. The result is one 1280 × 1080 image. Use the same layout for the optional goal.
- `state["joint_pos"]` holds 14 measured values, left then right. Each group has six joint angles in radians and one normalized gripper opening from 0 closed to 1 open. Both `state["left"]` and `state["right"]` contain TCP `xyz` in metres and `quat_wxyz`.
- Each `move_j` waypoint has the same layout with absolute targets. Submit both arms as one controller operation. Preserve the stationary side's previous commanded target, including its gripper. The measured opening under load can differ from the command. `solve_ik` accepts `arm="left"` or `"right"` and returns six angles for the requested side.
- The table origin is at the centre of its surface, +x right, +y away from the operator and +z up. Measure base transforms, tool offsets, finger travel and camera calibration locally. Publish actual values in `robot`. Never assume simulated geometry or gains transfer to hardware. SimpleRUA alone does not supply AsPictured's sandbox `camera.py`, Newton checkpoints or ground-truth scoring.

## Hand off the station

Provide the station directory, dependencies, calibration IDs, exact commands, enabled tools and paths to test evidence. Distinguish synthetic, recorded and live hardware checks.

1. Verify preview, fresh synchronized readings, axes, colour, joint signs and cleanup with motion disabled.
2. On a controller double, verify invalid commands send nothing, a stall skips later commands, and camera loss, controller loss, timeouts and cancellation interrupt active calls without retry.
3. Under the site's commissioning procedure, check motion direction, gripper behaviour, single-arm holds, synchronization, stopping and feedback after completion. Review the timeline and recording.
4. Once validated, keep the same `--env station:make` and select a native agent instead of the scripted probe. Check whether the camera images can be shared with its provider first.
