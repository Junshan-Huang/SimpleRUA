# SimpleRUA on macOS

macOS runs the same runner, MCP tools, recorder, replay and agent adapters as Linux. Only two places differ. [system.py](../src/simple_rua/system.py) holds the small host facilities. The command sandbox has one backend per system, [seatbelt.py](../src/simple_rua/tools/seatbelt.py) for macOS and [landlock.py](../src/simple_rua/tools/landlock.py) for Linux.

This was tested on macOS 27 with Apple silicon, and CI runs the test suite on macOS 26. It uses no architecture-specific code, but Intel Macs and older releases are untested. The bundled Panda tasks still need Linux with an NVIDIA GPU.

## Install

You need [Homebrew](https://brew.sh) and Python 3.11 or 3.12. The pinned NumPy has no wheels for newer versions. The current Homebrew `ffmpeg` lacks libass, which the annotated MP4 needs. Install `ffmpeg-full` and put it first on `PATH`. No extra fonts are needed.

```sh
brew install ffmpeg-full uv
export PATH="$(brew --prefix ffmpeg-full)/bin:$PATH"   # also add this line to ~/.zprofile

cd SimpleRUA
uv venv --python 3.11 .venv
. .venv/bin/activate
uv pip install -e '.[run]'
```

A conda environment also works. The shell sandbox was checked with uv, conda and Homebrew Python.

## Check the host

```sh
simple-rua doctor --agent scripted     # packages, FFmpeg, control socket
simple-rua doctor --agent claude       # also starts the CLI with --version and tests the shell sandbox
```

Neither command calls a model or opens a device. A warning about `ass` or `libx264` only affects the 2× MP4. Recording and the web replay still work.

Then run the simulated station. It needs no hardware or simulator.

```sh
export PYTHONPATH="$PWD/examples"
simple-rua run --env local_station:make
simple-rua run --env local_station:make --task demo_move --config '{"motion":true}' --policy local_station:demo_move
simple-rua replay                      # open http://127.0.0.1:8765
```

## Run a native agent

Install and sign in to the CLI as usual. The adapters need no macOS options.

```sh
simple-rua run --env local_station:make --config '{"motion":true}' --agent codex
simple-rua run --env local_station:make --config '{"motion":true}' --agent claude --model "$CLAUDE_MODEL"
```

- **Codex** uses the login in `~/.codex`. If `doctor` reports a missing `@openai/codex-darwin-arm64`, reinstall the CLI with `npm install -g @openai/codex@latest`.
- **Claude Code** keeps its login in the macOS keychain. The run has a private `HOME`, so the adapter links `Library/Keychains` into it for the session and removes the link afterwards. No credential is copied. The keychain is usually locked in an SSH session. Run `security unlock-keychain` there first, or set `ANTHROPIC_API_KEY`.
- **Other agents** share their adapters with Linux. Their offline tests pass on macOS, but the CLIs themselves have not been run there. Start with `simple-rua doctor --agent NAME`.

`--detach` starts a separate session that survives closing the terminal. It prints the log path and a `kill -TERM PID` command that ends the run cleanly. Do not rely on it across a logout.

## How the shell is confined

The agent's `run` command gets the same rights and limits on both systems. Each command starts under a default-deny Seatbelt profile. Every child process inherits it.

| | Linux | macOS |
| --- | --- | --- |
| Files | Landlock. Write `work/`, read `obs/`, `/usr/bin` and `/usr/lib` | Seatbelt. The same, plus `/bin`, locale data and one Python with NumPy and Pillow |
| Network, sockets, IPC | seccomp allowlist | Seatbelt and denied system calls |
| Other processes | No signals or `/proc` | No signals outside the sandbox. No process listing, arguments or environments |
| System services | No sockets to reach them | No Mach services. This covers launchd, the keychain, the clipboard and Apple Events |
| Devices | `/dev/null` only | `/dev/null` only, no IOKit |
| Metadata | No chmod, xattrs or timestamps | The same |
| 30 s, 32 processes, 1 GiB, 64 MiB per file | systemd service | A trusted supervisor, sampled every 50 ms, and resource limits |
| Leftover processes | Service cgroup | Supervisor, by a random name in the profile. Leaving the session does not help |

Three differences are worth knowing.

- macOS has no hard memory limit for a process tree. A fast allocation can pass 1 GiB for one sampling interval before the command is stopped.
- The Python in the shell is the runner's interpreter and standard library. Of the installed packages only NumPy and Pillow are visible, so station code and SDKs stay private.
- Seatbelt cannot be nested. Start SimpleRUA from a normal terminal, not from inside another sandboxed tool. If the profile cannot be applied, the run stops. There is no unsandboxed fallback.

`sandbox_init` and `sandbox_check` are deprecated or undocumented, although macOS and many tools depend on them. Repeat the sandbox tests after a major macOS upgrade.

```sh
python -m unittest discover -s tests -p 'test_s*.py' -v
```

As on Linux, the native CLI itself is a trusted program. Only the shell it gets from SimpleRUA is confined.

## Prepare the Mac for a real station

Work through this section before connecting a robot. Then follow [Connect a local robot](real_robot.md), which starts read-only. SimpleRUA has not been tested with a physical robot on macOS.

**Permissions.** macOS grants camera access to the app that starts the run, such as Terminal, iTerm or an IDE. Run the camera code once from that app, accept the prompt and check System Settings → Privacy & Security → Camera. Some drivers return black frames instead of an error when access is missing. Networked robots and cameras can need the Local Network permission for the same app. If you plan to use `--detach`, check camera access that way too.

**Ports and buses.** USB serial adapters appear as `/dev/cu.*`. Prefer those over `/dev/tty.*`, which can block on open. Names can change between USB ports, so select a device by serial number. macOS has no SocketCAN. Check that the vendor SDK supports your CAN adapter on macOS, for example through its own USB or serial backend. Check for an arm64 build of every SDK.

**Timing.** macOS delays ordinary timers to save power, by up to 10 ms per wait in Low Power Mode. SimpleRUA exempts its camera loop. It cannot exempt threads that belong to your station or a vendor SDK. Turn Low Power Mode off, connect power, and keep servo loops in the robot controller. Measure your own loop before trusting it.

```sh
pmset -g | grep lowpowermode           # 0 is off
```

**Sleep.** SimpleRUA prevents idle sleep during an episode. Closing the lid or choosing Sleep still suspends the Mac, and with it every software watchdog. The robot needs its own watchdog and emergency stop.

**First session.** Use this order. Stop at the first problem.

1. `simple-rua doctor --env station:make --agent scripted`, with the robot unpowered.
2. `simple-rua render`, then a scripted run with `tools=()`. Check image colour, axes, joint signs and timestamps.
3. Compare `timing_ms.frame_interval` in `video/replay/index.json` with the configured rate.
4. Test motion on a controller double, including cancellation and an unplugged camera.
5. Enable one motion tool on the real controller under the site's commissioning procedure. Use a native agent last.

## Troubleshooting

| Symptom | Cause |
| --- | --- |
| `Sandbox preflight failed` with `Operation not permitted` | SimpleRUA runs inside another sandbox. Use a normal terminal |
| `2× MP4 export failed`, `No option name near 'overlay.ass'` | FFmpeg without libass. Put `ffmpeg-full` first on `PATH`, then run `simple-rua export RUN` |
| Claude reports that it is not logged in | Run `claude auth status` in the same terminal. Over SSH, unlock the keychain |
| `Stale or future sensor timestamp` | The camera is slower than three frame periods, or its timestamps use another clock. Map them to `time.monotonic_ns()` |
| `xcode-select` errors in the agent's shell | The command used `/usr/bin/python3`, `git` or `clang`. Use `python3` from `PATH` |
