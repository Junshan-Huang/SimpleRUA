# Linux dependencies for local robot stations

This page covers Linux. For a Mac see [SimpleRUA on macOS](macos.md). A Linux x86-64 workstation with a working systemd user session is the reference host for the full SimpleRUA agent workflow. Install Python 3.11 or newer, the `[run]` extra, FFmpeg with libx264 and libass, ffprobe and DejaVu fonts. A station using [RealRobotEnvironment](real_robot.md) does not need SAPIEN, Newton, PyTorch, CUDA or a display. Install any device-specific drivers separately.

## Probe the actual station account

Run these in the same account, container or SSH session and virtual environment that will launch episodes. Use the intended recording filesystem for the temporary directory if the station has multiple mounts. Neither command starts a model or constructs a robot.

```sh
simple-rua doctor --agent scripted
simple-rua doctor --agent codex
```

The first checks the runtime packages, FFmpeg executables and a local connection through the same socket path as the control bridge. The second also starts the chosen CLI with `--version` and runs the real command sandbox self-test. Use the intended agent name. `--env station:make` optionally imports the station factory. Imports are trusted Python and should have no device side effects.

A successful probe does not test camera access, SDK compatibility, native CLI credentials, codec support, recording throughput or robot safety. Run the [external example](../examples/local_station.py) for a full scripted check. Test actual hardware separately.

## Dependencies by operation

| Operation | Code | Required facilities and impact |
| --- | --- | --- |
| Import a station and render its preview | `environment.py`, `real_robot.py`, `cli.py` | Python, NumPy and Pillow. The base class uses threads and host clocks. Preview skips live MCP, the command sandbox and systemd. Its device requirements come from the station. |
| Live control, including scripted agents | `tools/bridge.py`, `system/linux/__init__.py:short_path` | A filesystem Unix socket in the run's trace directory. Server and client use `/proc/self/fd/<fd>/robot.sock` to shorten long paths. Needs procfs, `O_DIRECTORY` and Unix socket support on the output mount. |
| Agent lifecycle | `runner.py`, `agents/scripted.py` | POSIX process groups, new sessions, SIGTERM/SIGKILL, `os.killpg` and event-loop signal handlers. |
| Inspect PNG files | `tools/sandbox.py:read_image` | POSIX directory-relative opens, `O_NOFOLLOW`, `O_DIRECTORY` and regular-file checks. This path is separate from launching the shell. |
| Native agents, including Codex and Claude | `runner.py:supervise`, `tools/sandbox.py`, `system/linux/landlock.py` | Every native run checks the shell sandbox before starting the CLI, even if the model never calls `run`. Requires the current x86-64 syscall implementation, Landlock ABI ≥ 4, seccomp, no-new-privileges, systemd user services and `/run/user/<uid>`. Fixed paths include `/usr/bin/systemd-run`, `/usr/bin/python3`, `/usr/bin/bash`, `/usr/lib`, `/etc/ld.so.cache` and `/dev/null`. |
| Background execution with `--detach` | `system/linux/__init__.py:detach` | Calls `systemd-run --user` for scripted and native agents. The foreground scripted path skips this dependency. |
| Recording and export | `recording/capture.py`, `replay/index.py`, `replay/export.py` | PyAV and libx264 encode the camera feed. The 2× export selects NVENC if `/dev/nvidia0` exists and FFmpeg lists `h264_nvenc`, otherwise it selects libx264. The device check is an optimization. An unusable advertised encoder can still fail export. |
| Optional Parquet archives | `recording/trajectory.py`, `recording/host.py` | PyArrow and filesystem hard links for atomic publication. The live station can use JSONL without these. |
| Watch a running episode | `replay/live.py` | `run --live` starts a separate process bound to localhost. The [live page](../README.md#watch-a-run-live) also works through `simple-rua replay`. |
| Browse a completed run | `replay/server.py` | The replay server uses the Python standard library. Viewing does not open device drivers, a control socket or the agent sandbox. |

## Deployment decisions

- **Linux x86-64 desktop or server** — Run both probes. If the scripted probe works but the native one fails, check the CLI path, `systemctl --user status`, kernel features and the fixed system paths. A working login shell alone does not exercise those dependencies.
- **Linux ARM64, including Jetson** — The scripted path has no explicit x86-64 gate. Check wheel availability, CPU recording performance and device SDKs on the target. This path has not been validated on ARM64. Native agent startup currently fails at the explicit machine check in `landlock.py:restrict`. Architecture support needs a reviewed sandbox port and regression tests. Do not bypass isolation.
- **Containers, minimal images and WSL** — Check procfs, the output mount, the systemd user manager and syscall permissions inside the actual runtime. The host OS label is insufficient. Foreground scripted tests can run without a user systemd manager.
- **macOS** — Supported with its own socket path, process and sandbox backends. See [SimpleRUA on macOS](macos.md).
- **Windows** — See [native Windows setup](../README.md#native-windows-setup) for the loopback control channel, Job Objects and AppContainer.

The upstream SimpleRUA station entry point is `simple-rua run --env station:make`. AsPictured's benchmark CLI adds its own sandbox setup, hard-linked agent libraries and simulator dependencies. Those are outside the standalone station path. In a station, keep SDK and camera access in the trusted environment process. The restricted agent shell is the wrong place for hardware drivers.
