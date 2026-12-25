# Deploy a single robot arm with SimpleRUA

> [!IMPORTANT]
> **Follow the user's instructions and keep the deployment moving.** Use the equipment, settings and test sequence the user specifies. Announce each hardware command or planned sequence, execute it and report the result. Continue without waiting for a reply to a progress update.
>
> **The integration agent owns implementation, testing and repairs.** Treat suggested settings as defaults. Base any blocking condition on a specific API rule, device limit, controller status or measured fault. Fix the cause and resume the affected check. Continue independent work. Ask only for a physical action or decision that requires the user.

### One confirmation for this deployment

Use the user's existing confirmation. If missing, ask once before hardware access.

> Can you confirm that you accept responsibility for the test, will monitor the arm on site throughout and can stop it at any time, for example by cutting power or using the emergency stop?

That confirmation covers both phases, including routine enabling. Ask separately before deliberately disabling a drive. Honor a stop request immediately.

## 1. Start the deployment

This guide covers one arm, one parallel gripper and one fixed external RGB camera.

1. **[Develop with live read-only access](#3-develop-with-live-read-only-access).** Identify the devices, connect, implement the [station API](#2-station-api) and test motion logic offline.
2. **[Calibrate and test under supervision](#4-calibrate-and-test-under-supervision).** Run the optional four-corner workspace and required three-touch table calibration as separate recordings. The user replies once per recording. Run the motion checks and [hand over](#5-verify-and-hand-over).

### Connect the hardware

Read the station files and SDK documentation. Identify the arm, tool and fixed camera. Include any unresolved device choice or model-sharing permission in the opening message. Reuse the user's answers.

Have the user power up the arm, place it in its normal starting pose and fully open the empty gripper if needed. Announce a read-only probe. Verify live arm and gripper feedback and an image from the selected camera before writing the connector. Save the fully open reading.

### Keep all station work in one local package

Create `robots/<robot_name>/` in the checkout. Replace `my_arm` with the Python package name of the station.

```text
robots/
  __init__.py
  my_arm/
    __init__.py
    controller.py   # SDK connection, sensors, kinematics and control
    station.py      # RealRobotEnvironment subclass and factories
    checks.py       # Scripted MCP checks
    tests/          # Offline tests for this adapter
    README.md       # Setup, hardware lifecycle and tested launch command
```

Git ignores `/robots/`. Keep station code, configuration, measurements and test history inside `robots/<robot_name>/`. Suggested folders are `calibrations/` for measurements and `runs/` for episodes.

Run commands from the repository root with Python 3.11+, the vendor SDK, FFmpeg and ffprobe. Reuse the existing environment. For a new installation, use [Windows setup](../README.md#native-windows-setup) or install the Python dependencies directly.

```sh
python -m pip install -e ".[run]" pytest
```

## 2. Station API

Subclass `simple_rua.real_robot.RealRobotEnvironment` in `station.py`. Use relative imports such as `from .controller import Controller`. Implement 2.1–2.14, reusing `capture` when suitable. The framework supplies 2.15–2.17. Implement the batch planning in 2.18 for this arm.

| Area | Functions |
| --- | --- |
| Factories | [2.1 `read_only`](#21-read_onlytask_idnone) · [2.2 `make`](#22-maketask_idnone-instructionnone) |
| Sensors | [2.3 `get_images`](#23-get_images) · [2.4 `get_robot_state`](#24-get_robot_state) · [2.5 `capture`](#25-capture) |
| Kinematics | [2.6 `solve_fk`](#26-solve_fkjoints) · [2.7 `solve_ik`](#27-solve_ikx-y-z-yawnone-quat_wxyznone-armnone-seednone) |
| Motion | [2.8 `validate_motion`](#28-validate_motiontool-arguments) · [2.9 `move_j`](#29-move_jpoints) · [2.10 `move_l`](#210-move_lpoints) · [2.11 `move_xyzyaw`](#211-move_xyzyawpoints) · [2.12 `gripper`](#212-gripperwidth) |
| Internal lifecycle | [2.13 `stop`](#213-stop) · [2.14 `disconnect`](#214-disconnect) |
| Framework tools | [2.15 `get_robot_spec`](#215-get_robot_spec) · [2.16 `observe`](#216-observe) · [2.17 `execute`](#217-executeactions) |
| Batch planning | [2.18 `validate_actions`](#218-validate_actionsactions) |

**MCP tools.** Both scripted and native agents use `get_robot_spec`, `get_robot_state`, `observe`, `solve_fk` and `solve_ik`. Motion stations add `move_j`, `move_l`, `move_xyzyaw`, `gripper` and `execute`.

**Tool registration.** Pass `tools=("solve_fk", "solve_ik")` for inspection. Add the four motion names for a motion station. SimpleRUA exposes `execute` when batch validation is available.

**Setup.** Open the devices before `super().__init__(task_id, robot=spec, instruction=instruction, fps=fps, tools=tools)`. The constructor reads a preview. Keep connection and preview read-only. The controller owns device access, startup and mode changes.

**Shared conventions**

- **N** counts arm joints only. Use the same joint order throughout. Revolute joints use radians and prismatic joints use metres.
- **Pose** uses the manufacturer's base frame and installed TCP origin and axes. Express `xyz` in metres and rotate TCP axes into the base with a unit `quat_wxyz`. Apply the same tool offset in FK, IK, feedback and motion.
- **Tilt** is the angle between the tool's physical outward axis toward the fingertips and gravity. Express both vectors in the same frame. Use the actual tool axis even if the vendor labels it differently from TCP +Z. At **≤ 10°** include `yaw_deg` and allow top-down entry. Above 10° omit `yaw_deg` and reject entry.
- **Yaw** is in [−180°, 180°], positive counterclockwise as seen from above. Specify the zero pose and the tool axis projected onto the horizontal plane to measure yaw. Use that definition for state, FK, IK and motion. Preserve the vendor's TCP convention.

**Motion completion.** Start with the SDK’s default speed. Use 1 mm and 1° as initial tolerances **at the settled final target only**. Apply them to Cartesian position and orientation or to each prismatic and revolute joint respectively. Use the device’s tracking criteria during travel. Gripper completion follows 2.12.

The four motion hooks block while sensing continues. The default 15-second deadline includes the post-motion exposure. For a confirmed arm stall with valid feedback, raise `MotionStalled("blocked", waypoint=...)` with a one-based index. Report the controller fault, timeout or loss of feedback that interrupted a motion.

### 2.1 `read_only(task_id=None)`

- **Purpose** — Connect to the physical station for inspection without actuator commands.
- **Input** — Optional task ID, default `inspect`. Supply an inspection instruction for reading the image, state, spec and kinematics.
- **Return** — A fresh station advertising both read-only kinematics tools and the observation tools. Omit all motions and `execute`.
- **Errors** — Fail on unavailable devices, failed preview or any connection that would actuate the robot.

### 2.2 `make(task_id=None, instruction=None)`

- **Purpose** — Create the physical station for supervised checks or a user-requested task.
- **Input** — Use `check` with a built-in test instruction during commissioning. Use `work` with the user's nonempty `instruction` passed through `--config` for normal operation. The station defines these IDs.
- **Return** — A fresh motion station exposing the full MCP contract above.
- **Errors** — Report unknown task IDs, missing `work` instructions or unavailable devices. Use `check` during commissioning and `work` after acceptance.

### 2.3 `get_images()`

- **Purpose** — Read one fresh frame from the fixed external camera and convert it to RGB.
- **Input** — None.
- **Return** — A `uint8` array of shape `(height, width, 3)` with even, fixed dimensions.
- **Errors** — Raise on a lost stream, stale frame or changed dimensions.

### 2.4 `get_robot_state()`

- **Purpose** — Measure the current arm and finger positions and compute the TCP pose from the same joint sample.
- **Input** — None.
- **Return** — The dictionary below, with no image or surrounding `state` key. The MCP call returns the most recent fresh cached measurement. Use the same schema in every observation.
- **Errors** — Raise on stale, missing or non-finite arm feedback.

| Key | Type and meaning |
| --- | --- |
| `joints` | N measured arm coordinates in the declared order. Revolute joints use radians and prismatic joints use metres. Exclude the gripper motor. |
| `xyz` | Three numbers in metres. Position of the tool centre point (TCP) in the declared reference frame. |
| `quat_wxyz` | Four numbers `[w,x,y,z]`. Unit quaternion rotating TCP axes into the reference frame. |
| `width` | Actual inner finger gap in metres, from SDK feedback or a calibrated conversion of the measured encoder position. Use `null` during setup if unavailable. |
| `yaw_deg` | One number in degrees when tilt ≤ 10°. Omit the key entirely above 10°. |

Example state during a top-down approach, using the example specification in 2.15. Above 10° the same dictionary has no `yaw_deg` key.

```json
{
  "joints": [0.0, -0.45, 0.8, 0.0, 1.22, 0.0],
  "xyz": [0.32, 0.04, 0.18],
  "quat_wxyz": [0.70710678, 0.0, 0.70710678, 0.0],
  "width": 0.042,
  "yaw_deg": 0.0
}
```

### 2.5 `capture()`

- **Purpose** — Pair the image with the robot measurements for its exposure. The base class reads `get_images()` and `get_robot_state()` in sequence. Override this hook for buffered or synchronized hardware.
- **Input** — None.
- **Return** — `(rgb, state, exposure_ns)` using the formats in 2.3 and 2.4. Express the exposure time in nanoseconds on the host `time.monotonic_ns()` clock.
- **Errors** — Reject unpaired samples and timestamps that fail to advance, are in the future or are older than three frame periods.

### 2.6 `solve_fk(joints)`

- **Purpose** — Let the agent compute the vendor TCP's Cartesian position and orientation for any supplied arm configuration via MCP, without moving the robot.
- **Input** — Exactly N finite joint coordinates in feedback order, **excluding the gripper**. For a six-joint arm, pass six numbers even if there is a seventh motor for the gripper.
- **Return** — `{"xyz": [x,y,z], "quat_wxyz": [qw,qx,qy,qz]}` in the base frame. Include `yaw_deg` if computed tilt is ≤ 10°.
- **Errors** — Raise `ValueError` for malformed, non-finite or wrong-length input.

### 2.7 `solve_ik(x, y, z, yaw=None, quat_wxyz=None, arm=None, seed=None)`

- **Purpose** — Compute one feasible arm configuration for a desired TCP pose via MCP without moving or planning a trajectory.
- **Input** — Finite TCP coordinates in metres and **exactly one of `yaw` and `quat_wxyz`**. Leave `arm=None`. Optional `seed` supplies N arm joint coordinates in FK order. Use the measured joints by default. The seed influences solution selection.
- **Return** — `{"joints": [q1, ..., qN]}` in FK order and units, excluding the gripper. Return one solution even when several exist.
- **Errors** — Raise `ValueError` for invalid orientation inputs, an arm selector, an invalid seed or a pose with no valid solution.

| `yaw` | `quat_wxyz` | Interpretation |
| --- | --- | --- |
| [−180°, 180°], including `0` | Omitted or `None` | Solve a straight-down pose with the specified yaw regardless of current tilt. |
| Omitted or `None` | Unit quaternion `[w,x,y,z]` | Solve the full vendor TCP orientation. |
| Supplied | Supplied | Reject. |
| Omitted or `None` | Omitted or `None` | Reject. |

For a reachable pose, verify `solve_fk(solution["joints"])` against the requested pose. To compare the two input forms, use the station's own straight-down quaternion at the chosen yaw.

### 2.8 `validate_motion(tool, arguments)`

- **Purpose** — Validate the complete path without actuating. Check controller status, interlocks, physical limits and reachability. Apply the top-down entry rule to `move_xyzyaw`. Only `work` adds SimpleRUA’s self-collision prediction.
- **Input** — One of 2.9–2.12 and a dictionary with `points` for an arm move or `width` for the gripper.
- **Return** — `None` when the entire motion is acceptable.
- **Errors** — Raise `ValueError` for an invalid path or argument and `RuntimeError` for a controller fault. Identify the failed condition and waypoint before any target write.

In `work`, use the manufacturer's arm and tool meshes to check for **self-collision only** along the full path. Apply this rule during batch planning and before each motion. The optional XY rectangle is guidance. External obstacles and the table are outside this model. The station sets the mode at startup. A task agent cannot switch to `check` through MCP.

### 2.9 `move_j(points)`

- **Purpose** — Move through absolute joint configurations in order, interpolating in joint space while leaving the gripper unchanged.
- **Input** — A nonempty list of waypoints. Each row contains exactly N finite joint coordinates in feedback order, excluding the gripper.
- **Return** — `"completed"` once measured joints reach the final configuration within tolerance.
- **Errors** — Reject malformed rows, joint limit violations and paths that fail the checks in 2.8.

### 2.10 `move_l(points)`

- **Purpose** — Move the TCP along straight Cartesian segments while interpolating orientation between poses.
- **Input** — A nonempty list of `[x,y,z,qw,qx,qy,qz]` rows. Each row specifies an absolute position in metres and a unit quaternion.
- **Return** — `"completed"` once feedback confirms the final TCP position and orientation within tolerance.
- **Errors** — Reject malformed poses, invalid rotations or any segment without a continuous feasible IK solution.

### 2.11 `move_xyzyaw(points)`

- **Purpose** — Move the TCP along straight segments with a downward approach and specified yaw.
- **Input** — A nonempty list of `[x,y,z,yaw_degrees]` rows. Positions are absolute metres. **The angle between the measured outward tool axis and gravity must be ≤ 10° at entry.**
- **Return** — `"completed"` once feedback confirms the target position, downward orientation and yaw within tolerance.
- **Errors** — Reject starting tilt above 10°, malformed rows, yaw outside `[-180,180]` or an infeasible path. Send no targets and do not reorient automatically.

Apply the same tilt test as `yaw_deg` to the predicted entry pose during batch planning and to fresh measurements immediately before the first target write. A preceding `move_l` or `move_j` may establish the top-down pose in the same batch.

### 2.12 `gripper(width)`

- **Purpose** — Command the total finger gap while the arm holds its pose. Determine the end of the action from SDK status or measured motion feedback.
- **Input** — One finite number in metres within `gripper.width_limits`.
- **Return** — `"completed"` when the action ends normally, including when the fingers stop short of the target. MCP returns the image and measured `state.width`. The task agent judges grasp success.
- **Errors** — Report an invalid width, SDK fault, lost feedback or timeout.

### 2.13 `stop()`

- **Purpose** — Interrupt the active command and block further writes on cancellation, timeout or sensor failure. This is an internal framework hook.
- **Input** — None. The framework calls it from another thread.
- **Return** — `None` after requesting a halt and unblocking the worker. The framework waits up to one second for worker exit. Drive disable is a separate operation.
- **Errors** — Report failed interruption and keep dispatch suspended until recovery.

### 2.14 `disconnect()`

- **Purpose** — Release workers and device handles on normal close or after partial startup.
- **Input** — None.
- **Return** — `None` after releasing resources. Preserve the pose and drive state during cleanup.
- **Errors** — Report failed releases and clean up remaining handles. If SDK close triggers homing or disabling, use a supported transport-only close method.

### 2.15 `get_robot_spec()`

- **Purpose** — Give the task agent the station's fixed specification at startup and on demand.
- **Input** — None.
- **Return** — The public `robot` dictionary. Include joint order, limits and units, base and vendor TCP frames, outward axis, yaw convention, gripper range and calibrated contact reference. Include `workspace` only when taught.
- **Errors** — Report inconsistent fields. During setup, omit entries awaiting calibration. For normal use, include the gap range, contact height and example pose.

Include `camera.intrinsics` for the delivered pixels and `camera.extrinsics` for the camera pose in a named frame, each independently when known and shareable.

Illustrative specification only. Here the vendor's **TCP +X** points out of the tool. At zero yaw, TCP +Z points along base +X. The example has a rotated XY rectangle. Replace all values with station data.

```json
{
  "robot": "Example arm",
  "description": "Six revolute joints in radians. Positions and widths in metres.",
  "joint_order": ["J1", "J2", "J3", "J4", "J5", "J6"],
  "joint_limits": [[-3,3],[-2,2],[-2,2],[-3,3],[-2,2],[-3,3]],
  "base": "Base centre, +X forward, +Y left, +Z up",
  "tcp": "Vendor tool origin at the palm. +X toward fingertips, +Y along finger travel, +Z completes the right-handed frame.",
  "yaw": "Angle of TCP +Z projected onto base XY, from +X toward +Y in degrees",
  "workspace": {"corners_xy": [[0.20,-0.10],[0.44,-0.02],[0.40,0.10],[0.16,0.02]]},
  "gripper": {
    "type": "parallel",
    "width_limits": [0.0, 0.08],
    "topdown_contact": {
      "frame": "base",
      "min_tcp_z_m": 0.092,
      "example_pose": {
        "xyz": [0.30, 0.0, 0.092],
        "quat_wxyz": [0.70710678, 0.0, 0.70710678, 0.0]
      }
    }
  }
}
```

### 2.16 `observe()`

- **Purpose** — Read a fresh image and the matching robot state together.
- **Input** — None.
- **Return** — Two MCP items. The first contains JSON with `image_path` and `state` as in 2.4. The second contains the PNG.
- **Errors** — Report an ended episode or missing fresh sample.

### 2.17 `execute(actions)`

- **Purpose** — Preflight a sequence with 2.18, then run each motion in order. Recheck each motion from fresh feedback before dispatch, including the ≤ 10° rule for `move_xyzyaw`.
- **Input** — A nonempty list of dictionaries, each with `tool` and either `points` or `width`. Only the four advertised motion methods are eligible.
- **Return** — One final observation as in 2.16. A normal gripper end condition permits the next action. Use separate calls when a decision depends on the measured gap.
- **Errors** — Reject an invalid plan before any write. If a runtime check fails, skip that action and all later actions. Report the failure and last valid feedback when available. Earlier actions remain in effect.

### 2.18 `validate_actions(actions)`

- **Purpose** — Plan the whole list without moving. Start from one fresh state. Use each action's predicted end state as the starting state for the next, including the FK result after a joint move.
- **Input** — The proposed list from 2.17.
- **Return** — `None` after checking every path, transition and the batch time budget. Keep predictions separate from measured state.
- **Errors** — Identify the first invalid transition and reject the batch before execution.

In this checkout, override `_validate_actions(self, actions)` on the station. The base class binds it to `self.validate_actions` only when motion tools are enabled. Its default implementation checks each action independently. Reuse the single-motion planner with an explicit starting state for each action and preserve input checks and the 90-second batch budget.

## 3. Develop with live read-only access

Read the real camera and feedback as you build. Keep drives and control modes unchanged during this phase.

1. Implement the SDK connection, camera, state, FK, IK and both factories. Verify joint order, units, timestamps and the vendor TCP against live samples.
2. Write `async def inspect(call, update)` in `checks.py`. Call `get_robot_spec`, `observe` and `get_robot_state`. Parse the observation with `json.loads(reply.content[0].text)`. Compare FK of the measured joints with the reported pose. Exercise yaw and quaternion IK with and without a seed. Verify each solution through FK.
3. Develop the motion methods, teaching recorder and hardware checks incrementally. Test writes with a fake transport. Refine device-specific behavior from measured results in phase 2.

```sh
python -m simple_rua.cli run --env robots.my_arm.station:read_only --task inspect --agent scripted --policy robots.my_arm.checks:inspect --output robots/my_arm/runs
```

### Handle SDK differences in the adapter

| Situation | What to implement |
| --- | --- |
| Missing high-level API | Combine supported SDK calls to deliver the behavior in section 2. Test the result through SimpleRUA. |
| Gripper command returns immediately | Track completion from fresh position, velocity and device status. Distinguish an ended action from a pending command or fault. |
| Only encoder feedback is available | Use the vendor conversion or calibrated endpoints and linkage geometry. Reuse the user’s stated maximum gap. Collect missing endpoints during the empty-gripper test. |
| Model and observations disagree | Compare joint order, units, frames, model version and timestamps. Correct the source of the discrepancy. |

### Run the offline checks

| Case | Expected result |
| --- | --- |
| State, FK and IK | Verify known poses, units and zero actuator writes. Cover incorrect joint counts, invalid seeds and orientations, unreachable targets and `yaw=0`. |
| Top-down | At 10° include `yaw_deg` and permit entry. Above 10° omit it and reject entry. Test a tool with a different outward axis from TCP +Z. |
| Motion | A bad later waypoint prevents all writes. Apply final tolerances after settling. Both normal gripper end conditions return actual width. |
| Mode | `check` leaves clearance to the on-site user. `work` checks self-collision on individual and batched paths. The workspace rectangle is guidance. |
| Batch | Before `move_xyzyaw`, a planned tilt change from 20° to 0° permits entry. The reverse rejects the batch. A planned 0° but measured 11° prevents the second command. |
| Teaching | Test a four-corner recording and a separate three-contact recording. Test table calibration with the workspace omitted. |
| Interruption | Test cancellation, feedback loss, timeouts and resource release offline. |

```sh
python -m pytest -q -rs tests/test_real_robot.py robots/my_arm/tests
python -m simple_rua.cli doctor --env robots.my_arm.station:make --agent scripted
```

Report the results, fix failures and announce the first supervised operation. Proceed directly to phase 2.

## 4. Calibrate and test under supervision

Use gravity compensation for hand-guiding when the SDK supports it, otherwise use the manufacturer's teaching mode. Keep autonomous commands off during teaching. **Use a separate recording and one completion reply for each calibration.**

For each recording, log timestamped joints and TCP poses. Extract one measured pose per pause using low joint velocity and stable TCP position. Exclude unrelated idle time. Reprocess saved samples first if a point is ambiguous. Request only a genuinely missing point.

### 4.1 Optional workspace — four corners

If the user already declined, go directly to 4.2. Otherwise start the workspace recording and give the instructions. Omit the choice if already made.

> To show the task agent where to work, guide the arm around the four corners of the rectangle in order. Pause about one second at each corner. Reply “done” after the fourth corner, or “skip” to omit the workspace.

Stop the recording. On “skip”, omit `workspace` and start 4.2. Otherwise fit a rectangle to the four base-frame XY positions, preserving rotation. Publish `workspace.corners_xy` in metres. Report the result and move on.

### 4.2 Required table contact — three touches

Start a **new recording** for table contact. Use the same empty-gripper configuration throughout.

> With the tool pointing down, gently touch the table with the fingertips in three different areas. Pause about one second at each touch and lift clear between touches. After the last touch, lift clear, step outside the motion area and reply “done”.

Stop the recording. Use the lowest of the three valid top-down TCP contact heights and the measured pose from that same pause. In a Z-up base frame, take the smallest representative Z. Save `frame`, `min_tcp_z_m` and `example_pose` (`xyz`, `quat_wxyz`) under `gripper.topdown_contact`. Report the height. Keep raw samples local.

### 4.3 Run the supervised checks

End teaching using the controller’s handover procedure. Load the calibration and announce the test sequence. Start from measured state, using the user’s requested targets or reachable targets derived from the current pose. In `check`, the user monitors clearance. Manufacturer protections, physical limits and the top-down entry rule apply in both modes.

Run the checks through MCP. Use `update(...)` before each command and record the result. Compare observations and errors with the expected response. Follow the SDK’s connection lifecycle. The following example groups the checks in one policy.

```python
async def commission(call, update):
    for check in (joint, linear, topdown, gap, batch):
        await check(call, update)
```

```sh
python -m simple_rua.cli run --env robots.my_arm.station:make --task check --agent scripted --policy robots.my_arm.checks:commission --output robots/my_arm/runs
```

| Check | What the agent verifies |
| --- | --- |
| `joint` | Exercise every arm axis with `move_j`. Check direction, settled error and stationary axes. |
| `linear` | Compare the observed `move_l` path, final position and orientation with the planned segment. |
| `topdown` | Check entry tilt and `yaw_deg`, then test `move_xyzyaw` above the table. Verify yaw sign and final pose. |
| `gap` | Open and close the empty gripper. Verify direction, completion and measured gap at known openings. |
| `batch` | Call `execute`. Verify predicted transitions, measured entry conditions, execution order and final observation. |

On interruption, stop dispatch and read the actual state. Report the failed command, cause and drive state. After resolving a fault, announce a fresh test from the measured pose. Reuse valid results and continue from the affected check. A user stop remains in effect until the user resumes.

## 5. Verify and hand over

Inspect the calibrated station with the selected agent using the existing permission to share observations. Run the replay server separately during verification.

```sh
python -m simple_rua.cli doctor --env robots.my_arm.station:make --agent codex
python -m simple_rua.cli run --env robots.my_arm.station:read_only --task inspect --agent codex --output robots/my_arm/runs
python -m simple_rua.cli replay --root robots/my_arm/runs
```

Check the opening spec, tool list and state in `trace/invocation.json`. Verify actual FK, seeded IK, state calls and motion replies in `trace/session.jsonl`. Check `obs/`, `video/scene.mp4`, replay, `result.json` and resource release.

Save the setup, calibration paths, hardware results and launch command in `robots/<robot_name>/README.md`. Once the required checks pass, report readiness, drive state and the station location. End deployment and wait for a task.

### Start a new episode only on request

The user may ask from any directory, including the deployment conversation. Enter the requested SimpleRUA checkout, read that station's README and use its environment. Pass the actual request to a fresh task agent. The CLI passes `--task work` as the factory's task ID and `--config` as keyword arguments. The station forwards `instruction` to the environment.

For example, if the user asks to place the red block in the tray, run the command for the commissioned station in the appropriate shell.

**Windows PowerShell**

```powershell
python -m simple_rua.cli run --env robots.my_arm.station:make --task work --agent codex --output robots/my_arm/runs --% --config "{\"instruction\":\"Place the red block in the tray.\"}"
```

**POSIX shell**

```sh
python -m simple_rua.cli run --env robots.my_arm.station:make --task work --agent codex --output robots/my_arm/runs --config '{"instruction":"Place the red block in the tray."}'
```

Each request starts a new episode with its own agent session, working directory, recording and trace.
