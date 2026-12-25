"""Windows host services. A Job Object owns the agent and its MCP child."""
import ctypes
import errno
import os
import secrets
import signal
import socket
import socketserver
import subprocess
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

REUSE_ADDRESS = False
MCP_FLAGS = ("-P",)
MCP_ENV = {"PYTHONUTF8": "1"}
AGY_LOGIN = False
SHELL_HELP = ("Run BusyBox sh in this episode's work directory, 30s, 64 KiB output. "
              "Use python3 with NumPy, SciPy and Pillow. Read ../obs/*.png. "
              "Write scripts and PNGs in the current directory. No network.")
FONTS = ("DejaVu Sans", "DejaVu Sans Mono")
FFMPEG_HINT = ""
confinement = None  # Commands require one AppContainer per session.
SYSTEM_KEYS = ("SystemRoot", "SystemDrive", "COMSPEC", "PATHEXT")
awake = nullcontext
steady_timers = nullcontext

# Keep the same boot timeline even on Python 3.11 where adjacent frames can
# receive identical timestamps from GetTickCount64.
frame_clock = time.monotonic_ns
if time.get_clock_info("monotonic").implementation == "GetTickCount64()":
    def frame_clock():
        value = ctypes.c_ulonglong()
        ctypes.windll.kernelbase.QueryInterruptTimePrecise(ctypes.byref(value))
        return value.value * 100


def interrupt_signals():
    return signal.SIGTERM, signal.SIGINT, signal.SIGBREAK


def address_in_use(error):
    return error.errno in (errno.EADDRINUSE, 10048) or getattr(error, "winerror", None) == 10048


def nvenc_available():
    return False


@contextmanager
def control_server(root, handler):
    address = Path(root) / "trace/robot.endpoint"
    with socketserver.TCPServer(("127.0.0.1", 0), handler) as server:
        token = secrets.token_hex(32)
        with address.open("x") as stream:
            stream.write(f"{server.server_address[1]}:{token}")
        try:
            yield server, token
        finally:
            address.unlink()


@contextmanager
def control_client(root, timeout):
    port, token = (Path(root) / "trace/robot.endpoint").read_text().split(":")
    with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as client:
        yield client, token


def launch_agent(cmd, cleanup, **kwargs):
    import uuid

    import win32job

    # Own the CLI and its MCP descendants for cancellation and early termination.
    job = win32job.CreateJobObject(None, uuid.uuid4().hex)
    cleanup.callback(job.Close)
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    proc = subprocess.Popen(cmd, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, **kwargs)
    try:
        win32job.AssignProcessToJobObject(job, int(proc._handle))
    except BaseException:
        proc.kill()
        proc.wait()
        proc.stdout.close()
        raise
    return proc


def terminate_agent(proc, *, force=False):
    if force:
        proc.kill()
    else:
        proc.terminate()


def cancel_on_termination():
    # The Job Object owns the MCP child. ProactorEventLoop has no signal handlers.
    pass


def detach(argv, *, unit, log, pythonpath, forward=()):
    with open(log, "xb") as output:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                env=dict(os.environ, PYTHONPATH=pythonpath),
                                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)
    return f"PID {proc.pid}"


def viewer_greeting(stream, timeout):
    result = []
    reader = threading.Thread(target=lambda: result.append(stream.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    return result[0] if result else ""


def viewer_options(env):
    for key in (*SYSTEM_KEYS, "PATH", "TEMP", "TMP"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(MCP_ENV)
    return dict(env=env, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)


def owner_gone(owner):
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x00100000, False, owner)
    if not handle:
        return True
    try:
        return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) != 0x102
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def lower_viewer_priority():
    pass


def agent_environment(home, out):
    env = {k: os.environ[k] for k in SYSTEM_KEYS if k in os.environ}
    env.update(USERPROFILE=str(home), APPDATA=str(home / "AppData/Roaming"),
               LOCALAPPDATA=str(home / "AppData/Local"), TEMP=str(out), TMP=str(out))
    return env


def prepare_shell(root, cleanup):
    from .win_analysis import Analysis
    return Analysis(root, cleanup).shell


def read_image_file(root, parts, limit):
    from .win_analysis import read_file
    if len(parts) != 2:
        raise ValueError("Use a PNG directly in work or ../obs")
    return read_file(root / parts[0], parts[1], limit)


def supports_directory_sync(path):
    # DSH does not fsync parent directories on Windows.
    return True


def claude_login(env, home, stack):
    env["CLAUDE_CONFIG_DIR"] = os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))
