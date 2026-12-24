# Connect a local robot

Give this guide to the coding agent on the station computer. Keep local SDKs, calibration and hardware code in a separate directory. The task agent uses the same MCP calls as a simulated task. SimpleRUA handles sampling, command dispatch, feedback, video and replay. The station owns device timing, interlocks, path validation, measured completion and fault handling.

## Order of work

These steps are for the coding agent that builds the station. Steps 1 to 4 never move the robot. Step 5 needs a person.

1. **Ask once.** Find out what you can from the computer first, for example USB devices, serial ports and network interfaces. Then ask for everything still missing in one message: the arm and gripper model, how it is connected, which cameras to use, what is near the arm, and where the emergency stop is.
2. **Check the SDK before writing code.** Confirm that the vendor SDK runs on this system, architecture and Python version. On a Mac, read [ports, permissions and timing](macos.md#prepare-the-mac-for-a-real-station) first. If the arm cannot be driven from this computer, say so and stop. Do not substitute a simulation.
3. **Run the template without hardware**, as shown below.
4. **Connect read-only.** Write the driver and run it with motion off. Read the SDK source or manual to see what connecting does. Some SDKs enable the motors, home the arm or change a mode on connect. If yours does, treat it as motion and ask first. Compare the image, joint order, signs and units with the real arm. Ask the person to confirm them.
5. **Stop and ask before the first motion.** Show the person the limits, the speed and the exact command. Continue only after they reply that the workspace is clear and that they are at the emergency stop. An earlier request to connect or control the arm is not this confirmation. Nudge one joint, then interrupt a slow move with Ctrl-C and check that the arm holds.
6. **Hand over.** Give the person the command that [runs a task](#give-the-robot-a-task), and say what was tested on the double, read-only and in motion.

## Run the template without hardware

Install FFmpeg first, for [Linux](linux.md) or [macOS](macos.md#install). Use Python 3.11 or 3.12. The `python3` that comes with macOS is 3.9 and does not work. Set `SIMPLE_RUA` to the checkout's absolute path and run the following in a new station directory. No model, GPU or simulator package is needed.

```sh
uv venv --python 3.11 --seed .venv      # or: python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install "${SIMPLE_RUA}[run]"
cp "$SIMPLE_RUA/examples/arm_station.py" station.py
export PYTHONPATH="$PWD"

simple-rua doctor --agent scripted --env station:make
simple-rua run --env station:make
simple-rua run --env station:make --config '{"motion":true}' --policy station:nudge
```

[arm_station.py](../examples/arm_station.py) drives a software arm and camera until you configure otherwise. The first run only observes. The second moves one joint by 0.05 rad and back, and checks the measurement. Inspect the images in `obs/`, the tool and motion events in `trace/session.jsonl`, the replay and `result.json`. The default success verdict is unknown. A finished client does not establish task success.

## Connect the hardware

Write `my_arm.py` next to `station.py`. Its `open_arm()` returns one object with the five methods of `Double` in the template. Only the [base class](../src/simple_rua/real_robot.py) and its hooks are part of SimpleRUA. Change the template freely, for example to add a gripper or a second camera.

| Method | Contract |
| --- | --- |
| `read_joints()` | Measured positions in radians, base to tip. Never the last command |
| `read_image()` | The newest RGB frame and its exposure time in the `time.monotonic_ns()` clock |
| `start_move(target, speed)` | Begin one move and return at once. If the SDK only streams targets, interpolate in your own thread |
| `halt()` | Stop and hold the position. Works from another thread at any time |
| `close()` | Release the devices. An arm without brakes can fall when its motors turn off. Ask the person how to park it |

Set `LIMITS`, `SPEED`, `TOLERANCE` and `FPS` in `station.py`. Use the joint names from the arm's manual, and use names rather than numbers in tasks. An agent can take "joint 1" for the first or the second joint. Take the limits from the manual, then narrow them to the free workspace. The template checks joint limits only. It does not know about the table, the cameras or self-collision.

```sh
# Read-only. Motion stays off without "motion":true.
simple-rua doctor --env station:make --agent scripted
simple-rua render --env station:make --config '{"device":"hardware"}'
simple-rua run --env station:make --config '{"device":"hardware"}'

# After step 5 of the order of work.
simple-rua run --env station:make --config '{"device":"hardware","motion":true}' --policy station:nudge
```

Import must not touch a device. `doctor --env` imports the factory without calling it. Construction reads a preview even for `render`. Open the devices before calling `super().__init__` and clean up partial failures in your own opening code. The base class calls `disconnect()` on preview failure and on close. The first streamed frame supplies the actual opening image and state.

## Give the robot a task

Check the agent once with `simple-rua doctor --agent claude`. The [other agents](agents.md) work the same way. `--model` is optional only for Codex. Camera images go to the agent's model provider. Check first whether they may.

```sh
simple-rua run --env station:make --agent claude --model sonnet \
    --config '{"device":"hardware","motion":true,"instruction":"Point the gripper at the red block."}'
```

One run is one task. Pass the task as `instruction`. The run ends when the agent finishes, and there is no way to send it another message. For the next task start another run, which begins from the pose where the arm stopped. Ctrl-C ends a run and calls `stop()`. Keep the emergency stop within reach during every run.

The agent controls joints directly. It does not know your arm's kinematics unless you publish them. For tasks that need positions in space, add `solve_ik` or `move_l` from the table below and describe the coordinate frame in `robot`.

### Camera and telemetry

- For simple, fresh, unbuffered sensors implement `get_images() -> rgb` and `get_robot_state() -> dict`. The base class uses the host monotonic time immediately before these two reads. The camera hook returns one RGB array. Combine multiple views locally.
- For buffered or synchronized cameras override `capture() -> (rgb, state, exposure_ns)`. Use the earliest exposure mapped to the host's `time.monotonic_ns()` domain. Pair robot measurements with the image by timestamp. Check inter-camera skew, telemetry age and sequence numbers in the driver. Never refresh the timestamp of an old image.
- Use fixed even dimensions and RGB uint8 with shape `(height, width, 3)`. Convert BGR locally. State must be public, finite and JSON-compatible. The base class copies both buffers, supplies ticks and timestamps, and caches measurements for the scripted `get_robot_state` tool. The sensor hook runs on the stream thread while the motion hook can run on a worker. Keep reads bounded and SDK access thread-safe. A blocked sensor call can block the stream.
- `fps` limits sampling rate. Timestamps must increase, must not be in the future and must be within three frame periods of the host clock. This is also the feedback freshness budget during motion. A software time check cannot detect frozen pixels stamped as new. Measure latency on the actual host under load.
- Pass `goal=rgb` to enable `observe_goal`. Optionally override `evaluate(rgb, state)` to return an [Evaluation](evaluation.md) per frame. The default emits `Evaluation(success=None)` on every frame for replay compatibility. Keep private scores and credentials out of the observation, robot spec, command arguments and logs.

## Connect an existing motion controller

Keep servo control, limits, watchdogs and emergency stopping independent of the task agent and Python recorder. The station integrator must verify protective measures for the application. See the [OSHA robot systems guide, sections VII–VIII](https://www.osha.gov/otm/section-4-safety-hazards/chapter-4). A software timeout or `stop()` call cannot guarantee a physical stop.

The template implements this contract for `move_j`. Leave tools empty during sensor commissioning. Enable only implemented tools on the station side, for example `tools=("move_j", "solve_ik")`. Never let a model enable motion through tool arguments. Use a separate offline controller double before live testing.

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
3. With a person at the emergency stop, check motion direction, gripper behaviour, single-arm holds, synchronization, stopping and feedback after completion. Review the timeline and recording.
4. Once validated, keep the same `--env station:make` and select a native agent instead of the scripted probe. Check whether the camera images can be shared with its provider first.
