# Deploy a single robot arm with SimpleRUA

**The user must be on site and monitor the hardware throughout development and testing.** Before any hardware access, agree once on supervision for this deployment. Explain the two phases and identify the manufacturer's emergency stop and power cutoff with the user. The user must be ready to intervene immediately if there is danger. If monitoring is lost, suspend hardware work.

This guide covers one arm with a parallel gripper and one fixed external RGB camera. Wrist cameras and multi-arm stations are outside its scope. As the integration agent, you implement the connector, initiate the tests, inspect the evidence and fix failures. Ask the user whenever the model, reach, tool, camera or a physical condition is unclear.

Development proceeds in two phases.

1. **Develop with live read-only access.** Connect to the real arm and camera, build the station API and test motion code offline.
2. **Calibrate and test with supervised movement.** Announce the transition. Lead hand-guided calibration and test every required function on the real station. The initial agreement covers this transition and routine enabling. No second approval is needed.

**Report before acting.** Before each hardware test or command, tell the user what you will do and what to expect. For a batch, announce the actions in order. For a continuous recording or control loop, announce the operation before starting it. Report the result before advancing. Never silently add an unannounced movement.

**Deliberate disabling is exceptional.** Ask for separate permission before disabling arm or gripper drives, including via SDK startup, mode changes or cleanup. Leave independent safety functions active. In an emergency, follow the site's emergency procedure immediately. See [OSHA's robot safety guidance](https://www.osha.gov/otm/section-4-safety-hazards/chapter-4).

## 1. Verify the connection and set up the station

### Prepare the hardware with the user

1. Identify the model, installed tool, SDK and exact fixed camera together. Check what SDK connect, enable, stop and close actually do, including any implicit homing or disabling.
2. Ask the user to power up and start the arm, place it in a safe default pose and fully open the empty gripper using the manufacturer's procedure. If releasing a drive is necessary, obtain separate permission first. Never force a powered mechanism by hand.
3. Announce a read-only probe. Verify fresh joint and gripper feedback and a live image from the selected camera using a non-actuating diagnostic. Record the fully open reading. Resolve connection problems before writing the connector.

### Keep all station work in one local package

From the SimpleRUA repository root, create `robots/<robot_name>/`. Use a Python package name and replace `my_arm` throughout the examples. These are the required files and test directory.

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

Git ignores `/robots/` by default. Keep all robot-specific code, configuration, recordings, calibration data and test history inside `robots/<robot_name>/`. Suggested subdirectories are `calibrations/` for raw and accepted measurements and `runs/` for episodes. Load local files relative to the package and document their locations in its README.

Use Python 3.11+, the vendor dependencies, FFmpeg and ffprobe. Install SimpleRUA and the test runner in the same environment. Run all commands in this guide from the checkout root.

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

**MCP contract.** Both scripted and native task agents need `get_robot_spec`, `get_robot_state`, `observe`, `solve_fk` and `solve_ik`. Motion stations also expose `move_j`, `move_l`, `move_xyzyaw`, `gripper` and `execute`. Keep controller lifecycle and validation private.

> **Framework compatibility.** This checkout currently exposes `get_robot_state` only to scripted policies and lacks MCP `solve_fk` and the `seed` argument to `solve_ik`. Check the tool list and input schemas before wiring the factories. To meet this contract, add FK to the allowed tools and read-only dispatch, register it and forward the IK seed in the MCP server, and expose state to both clients. Verify actual MCP calls before signing off. A local Python call alone cannot pass those checks.

**Setup.** Open the devices before `super().__init__(task_id, robot=spec, instruction=instruction, fps=fps, tools=tools)`. Construction reads a preview. Keep imports, connection and preview free of actuation. Release partial connections on failure. The controller owns drive startup and mode changes during supervised operation. A policy never opens a second SDK connection.

**Shared conventions**

- **N** counts arm joints only. Use the same joint order throughout. Revolute joints use radians and prismatic joints use metres.
- **Pose** uses the manufacturer's base frame and installed TCP origin and axes. Express `xyz` in metres and rotate TCP axes into the base with a unit `quat_wxyz`. Apply the same tool offset in FK, IK, feedback and motion.
- **Tilt** is the angle between the tool's physical outward axis toward the fingertips and gravity. Express both vectors in the same frame. Use the actual tool axis even if the vendor labels it differently from TCP +Z. At **≤ 10°** include `yaw_deg` and allow top-down entry. Above 10° omit `yaw_deg` and reject entry.
- **Yaw** is in [−180°, 180°], positive counterclockwise as seen from above. Specify the zero pose and the tool axis projected onto the horizontal plane to measure yaw. Use that definition for state, FK, IK and motion. Preserve the vendor's TCP convention.

**Motion completion.** Start with the SDK's recommended commissioning speed and adjust later with the user. For arm moves, start with 1 mm Cartesian position error and 1° orientation error, or 1° per revolute joint and 1 mm per prismatic joint. Use measured feedback and document any device-specific adjustments. The gripper follows SDK completion in 2.12.

The four motion hooks block while sensing continues. SimpleRUA returns a matching post-motion image and state. The default 15-second deadline includes the wait for that exposure. For a confirmed arm stall with valid feedback, raise `MotionStalled("blocked", waypoint=...)` with a one-based index. If execution or feedback is uncertain, raise a fault, inhibit dispatch and never retry automatically.

### 2.1 `read_only(task_id=None)`

- **Purpose** — Connect to the physical station for inspection without actuator commands.
- **Input** — Optional task ID, default `inspect`. Supply an inspection instruction for reading the image, state, spec and kinematics.
- **Return** — A fresh station advertising both read-only kinematics tools and the observation tools. Omit all motions and `execute`.
- **Errors** — Fail on unavailable devices, failed preview or any connection that would actuate the robot.

### 2.2 `make(task_id=None, instruction=None)`

- **Purpose** — Create the physical station for supervised checks or a user-requested task.
- **Input** — Use `check` with a built-in test instruction during commissioning. Use `work` with the user's nonempty `instruction` passed through `--config` for normal operation. The station defines these IDs.
- **Return** — A fresh motion station exposing the full MCP contract above.
- **Errors** — Reject unknown tasks, missing task instructions or unavailable devices. Allow `check` during commissioning. Keep `work` unavailable until calibration and all required checks pass. Never substitute a mock.

### 2.3 `get_images()`

- **Purpose** — Read one fresh frame from the fixed external camera and convert it to RGB.
- **Input** — None.
- **Return** — One `uint8` array with shape `(height, width, 3)`. Both image dimensions must be even and fixed throughout the episode.
- **Errors** — Raise on a lost stream, stale frame or changed dimensions. Never reuse an old frame with a new timestamp.

### 2.4 `get_robot_state()`

- **Purpose** — Measure the current arm and finger positions and compute the TCP pose from the same joint sample.
- **Input** — None.
- **Return** — The dictionary below, with no image or surrounding `state` key. The MCP call returns the most recent fresh cached measurement. Use the same schema in every observation.
- **Errors** — Raise on stale, missing or non-finite arm feedback. Never substitute commanded targets for measurements.

| Key | Type and meaning |
| --- | --- |
| `joints` | N measured arm coordinates in the declared order. Revolute joints use radians and prismatic joints use metres. Exclude the gripper motor. |
| `xyz` | Three numbers in metres. Position of the tool centre point (TCP) in the declared reference frame. |
| `quat_wxyz` | Four numbers `[w,x,y,z]`. Unit quaternion rotating TCP axes into the reference frame. |
| `width` | Measured total gap between the inner finger faces, in metres. During setup only, use `null` if unavailable. A nominal maximum, motor angle or estimate cannot pass the width check. |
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
- **Errors** — Raise `ValueError` for malformed, non-finite or wrong-length input. Never truncate a gripper value.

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

- **Purpose** — Check one entire motion from fresh feedback without actuating. Check controller readiness, hardware interlocks, physical limits, path feasibility and self-collision throughout the planned path.
- **Input** — One of 2.9–2.12 and a dictionary with `points` for an arm move or `width` for the gripper.
- **Return** — `None` when the entire motion is acceptable.
- **Errors** — Raise `ValueError` for invalid arguments or paths and `RuntimeError` if unready. A bad later waypoint must prevent the first write.

Use the manufacturer's collision meshes for the arm and installed tool. Check **self-collision only** in the connector. The optional task rectangle is guidance. Crossing it alone never rejects a move. External obstacles and the table are outside this collision model. Keep the controller's own safeguards in force.

### 2.9 `move_j(points)`

- **Purpose** — Move through absolute joint configurations in order, interpolating in joint space while leaving the gripper unchanged.
- **Input** — A nonempty list of waypoints. Each row contains exactly N finite joint coordinates in feedback order, excluding the gripper.
- **Return** — `"completed"` once measured joints reach the final configuration within tolerance.
- **Errors** — Reject incorrect row sizes, out-of-limit joints or an unsafe path before moving.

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

- **Purpose** — Command the total finger gap while the arm holds its pose. Wait for the SDK to report that the action has ended.
- **Input** — One finite number in metres within `gripper.width_limits`.
- **Return** — Return `"completed"` when the SDK reports a normal end, whether or not the requested opening was reached. MCP returns the post-action image and measured `state.width`. The controller makes no inference about contact or grasp success.
- **Errors** — Reject invalid widths. Command acceptance alone does not establish completion. Report actual SDK faults, missing feedback or timeout as errors. A difference between requested and measured width alone is never a fault.

### 2.13 `stop()`

- **Purpose** — Internal framework hook for cancellation, timeout or sensor failure during motion. Interrupt the active operation and prevent further writes. Keep this hook out of MCP.
- **Input** — None. The framework calls it from another thread.
- **Return** — `None` after requesting a controller halt and unblocking the worker. The framework allows one second for the worker to exit after return. Do not automatically disable drives.
- **Errors** — Report a fault if interruption is uncertain. Keep dispatch inhibited. Never retry the interrupted command.

### 2.14 `disconnect()`

- **Purpose** — Release workers and device handles on normal close or after partial startup.
- **Input** — None.
- **Return** — `None` when resources are released. Follow the documented controller handover procedure. Never issue automatic motion, homing or drive disable during cleanup.
- **Errors** — Report cleanup failures and try to release remaining resources. If SDK close would move or disable the arm, resolve that behavior before using it.

### 2.15 `get_robot_spec()`

- **Purpose** — Give the task agent the station's fixed specification at startup and on demand.
- **Input** — None.
- **Return** — The public `robot` dictionary. Include joint order, limits and units, base and vendor TCP frames, outward axis, yaw convention, gripper range and calibrated contact reference. Include `workspace` only when taught.
- **Errors** — Reject inconsistent definitions. Inspection may omit uncalibrated values. Normal operation requires a measured opening and both the contact height and example pose.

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
- **Errors** — Report an ended episode or missing fresh sample. Never return stale measurements.

### 2.17 `execute(actions)`

- **Purpose** — Preflight a sequence with 2.18, then run each motion in order. Recheck each motion from fresh feedback before dispatch, including the ≤ 10° rule for `move_xyzyaw`.
- **Input** — A nonempty list of dictionaries, each with `tool` and either `points` or `width`. Only the four advertised motion methods are eligible.
- **Return** — One final observation as in 2.16. A normal gripper end condition permits the next action. Use separate calls when a decision depends on the measured gap.
- **Errors** — Reject an invalid plan before any write. If a runtime check fails, skip that action and all later actions. Report the failure and last valid feedback when available. Earlier actions remain in effect.

### 2.18 `validate_actions(actions)`

- **Purpose** — Plan the whole list without moving. Start from one fresh state. Use each action's predicted end state as the starting state for the next, including the FK result after a joint move.
- **Input** — The proposed list from 2.17.
- **Return** — `None` after checking every path, transition and the batch time budget. Keep predictions separate from measured state.
- **Errors** — Reject any invalid transition before execution. Never reuse the original measured pose as every action's planned starting pose.

In this checkout, override `_validate_actions(self, actions)` on the station. The base class binds it to `self.validate_actions` only when motion tools are enabled. Its default implementation checks each action independently. Reuse the single-motion planner with an explicit starting state for each action and preserve input checks and the 90-second batch budget.

## 3. Develop and verify with live read-only access

Keep the real hardware available throughout development. Read feedback and camera frames as needed. During this phase, never enable or disable drives, change modes, home, send motion targets or actuate the gripper.

### Check the read-only functions

1. Implement camera and SDK reads, then state, FK, IK and the public spec. Verify joint order and units, the selected camera's view, frame freshness, vendor TCP and full-open gripper reading. If needed, defer the motor-to-gap calibration to phase 2.
2. Implement `async def inspect(call, update)` in `checks.py`. Read `get_robot_spec`, `observe` and `get_robot_state` through MCP. Parse observations with `json.loads(reply.content[0].text)`. Inspect the image and compare measurements from matching samples.
3. Call `solve_fk` on measured joints. Call `solve_ik` with yaw and quaternion separately, with and without a seed. Check each solution by FK. Verify zero actuator writes. Inspect the recording, release the devices and reconnect to verify fresh data.

```sh
python -m simple_rua.cli run --env robots.my_arm.station:read_only --task inspect --agent scripted --policy robots.my_arm.checks:inspect --output robots/my_arm/runs
```

### Test control code offline

Use a test transport in `robots/my_arm/tests/` to capture writes and inject faults. Keep it isolated from the real controller. Exercise these cases before moving hardware.

| Case | Required result |
| --- | --- |
| State and kinematics | Correct fields, units and known FK pose. Reject N−1 and N+1 joints, invalid seeds, invalid quaternions, both or neither IK orientation and unreachable poses. Accept `yaw=0`. |
| Top-down boundary | At 10° report `yaw_deg` and allow entry. Above 10° omit it and reject with zero writes. Test a tool whose outward axis differs from TCP +Z. |
| All four motions | Check shape, feedback, limits and self-collision along the path. Reject a bad later waypoint before the first write. Crossing the optional XY rectangle alone is allowed. |
| `move_l` then `move_xyzyaw` | A planned 20° → 0° transition permits the second move. A planned 0° → 20° transition rejects the entire batch before any write. If the plan says 0° but the first move ends at 11°, issue no second command. |
| Gripper | Both normal SDK end conditions return measured opening, even if it differs from the request. Exercise timeouts and SDK errors separately. |
| Faults and cleanup | Cancellation, lost feedback, camera failure and timeout inhibit further writes and interrupt active motion. Cleanup never homes or automatically disables. |

```sh
python -m pytest -q -rs tests/test_real_robot.py robots/my_arm/tests
python -m simple_rua.cli doctor --env robots.my_arm.station:make --agent scripted
```

`doctor` checks the host and imports the factory. It does not open the arm. Fix failures before proceeding.

## 4. Calibrate and test with supervised movement

Report the stationary checks and announce the first operation, including any drive enable or mode change. Continue under the initial agreement. Keep the user informed before every hardware command. Use the controller's documented startup and hand-guiding procedures. Keep autonomous motion off while the user is guiding the arm.

### Plan the recordings and identify pauses

First ask **“Would you like to define a workspace so the task agent knows where to work?”** Record four corners if the user agrees. Always record three table contacts separately.

If the SDK provides gravity compensation for hand-guiding, announce and enter that mode. Otherwise use the manufacturer's supported teaching method. If no suitable method is available, resolve it with the user before proceeding.

Use **one continuous recording per calibration**. Keep the teaching controller connected between recordings. Start recording timestamped joints and TCP poses before asking the user to move. Give the point count and explain the procedure once per recording.

> Guide the arm to each point. Hold still for about one second at each one, then move on. Tell me when you have finished the sequence.

Stop recording when the user reports completion. Identify distinct pauses from low joint velocity and stable TCP poses. Keep one representative measured pose per pause. Discard unrelated initial and final idle periods. If points are missing, ambiguous or inconsistent, ask the user to repeat the affected recording. No per-point signal or interactive calibration application is required.

### Teach an optional two-dimensional workspace

- **If requested** — Record four corner pauses in perimeter order. Fit a rectangle to their base-frame XY coordinates, preserving rotation. Publish its four vertices in metres as `workspace.corners_xy`. Keep the recording local.
- **Otherwise** — Omit `workspace` and continue to table contact.

This rectangle has no Z bounds. It tells the task agent where to work and places no additional limits on the controller.

### Measure top-down table contact (required)

Do this even when the user skips workspace teaching. Keep the installed empty gripper in the same configuration for all three touches. Never command a blind descent.

1. Ask the user to guide the tool vertically down until the fingertips just touch the table in **three different areas**. At each contact, pause for about one second, then lift clear before moving to the next area.
2. Extract three stationary contacts. Verify top-down orientation and compare the heights against the station's measurement tolerance. Resolve inconsistent readings before accepting them.
3. Use the lowest valid measured TCP contact height and the actual TCP pose from that same pause. In a Z-up base frame this is the smallest of the three representative Z values. Publish `gripper.topdown_contact` with the frame, `min_tcp_z_m` and `example_pose` containing `xyz` and `quat_wxyz`. Keep the full recordings local.
4. Tell the user the approximate height. Treat the example as a contact reference only. Recalibrate after changes to the tool, TCP, mounting or table.

### Verify the gripper and finish teaching

Use the initial fully open reading. If the SDK provides a measured gap, verify its units and range. If it reports only motor position, use known physical openings to calibrate the conversion, including both endpoints and any intermediate points needed. Verify it against independent measurements. The fully open reading alone cannot define an unknown conversion.

End teaching using the approved handover procedure. Keep the arm supported as required. Before handing control to a new connection, verify the controller can safely maintain the pose. Announce mode changes and get separate permission for any deliberate disable. Once teaching is over, reload the saved spec and verify the workspace choice, contact height and example pose through `get_robot_spec`. Verify the tool is clear of the table and the user is outside the motion area before automatic movement.

### Run the motion tests through MCP

Implement each row as a scripted policy in `checks.py`. Choose small targets from measured state, known clearances and physical limits. Announce each test and its commands, run it yourself and report expected versus measured results. For each call inspect the image, `state` and any `error`. Use `update(...)` for the run log and raise on mismatch.

For example, `async def joint(call, update)` reads the current state, computes a bounded target, calls `reply = await call("move_j", points=[target])` and checks the returned joints. Run `joint` first, then substitute the remaining names in order.

```sh
python -m simple_rua.cli run --env robots.my_arm.station:make --task check --agent scripted --policy robots.my_arm.checks:joint --output robots/my_arm/runs
```

| Policy | Required hardware evidence |
| --- | --- |
| `joint` | Exercise each axis with `move_j`. Verify direction, per-joint error and that other axes hold. |
| `linear` | Use `move_l`. Compare sampled TCP travel with the planned segment and verify final position and orientation. |
| `topdown` | Verify actual outward-axis tilt and `yaw_deg`. Run `move_xyzyaw` clear of the table. Check yaw sign and final pose. |
| `gap` | Open and close with `gripper`. Check SDK completion and actual opening against independent gap measurements. |
| `batch` | Run `execute` with an announced sequence. Check ordered execution, predicted transitions, fresh entry checks and final observation. |

On unexpected behavior, loss of monitoring or a stop request, halt the test and report the last confirmed state. Diagnose the issue and recheck affected functions before continuing. Exercise cancellation and fault injection offline. Never induce a collision or disconnect moving hardware for a test.

## 5. Verify and hand over

### Verify what the task agent receives

Run `doctor` for the selected agent. With permission to send observations to the configured model, run a read-only inspection. The example uses Codex.

```sh
python -m simple_rua.cli doctor --env robots.my_arm.station:make --agent codex
python -m simple_rua.cli run --env robots.my_arm.station:read_only --task inspect --agent codex --output robots/my_arm/runs
python -m simple_rua.cli replay --root robots/my_arm/runs
```

For each run, check the tool list, spec and opening state in `robots/my_arm/runs/<run>/trace/invocation.json`. Only motion runs may expose motion tools. In the post-calibration inspection, verify the workspace choice, minimum contact height and example pose. Confirm the native agent actually called FK, seeded IK and the state tool. Check calls and observations in `trace/session.jsonl`. Verify `obs/`, `video/scene.mp4`, replay, `result.json` and clean resource release.

### Finish deployment

Record the setup, startup and shutdown procedure, actual test results, calibration locations and tested launch command in `robots/<robot_name>/README.md`. Verify the normal factory accepts a user instruction without starting a demonstration task. Report each required function's expected and measured result, pass/fail and evidence location. A skipped check, mock result or finished process alone cannot establish hardware readiness.

**When every required check passes, tell the user deployment is complete and a fresh task agent is ready. End deployment there.** Wait for a user task. No demonstration run or benchmark score is required.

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
