"""Linux host services. The command helper enters Landlock in an isolated interpreter."""
import asyncio
import errno
import os
import select
import signal
import socket
import socketserver
import stat
import subprocess
import time
from contextlib import contextmanager, nullcontext
from functools import partial
from pathlib import Path

from . import landlock

confinement = landlock
frame_clock = time.monotonic_ns

REUSE_ADDRESS = True
MCP_FLAGS = ()
MCP_ENV = {}
AGY_LOGIN = True
SHELL_HELP = ("Run bash in this episode's work directory. $OBS has read-only images. "
              "Python 3, NumPy and Pillow are available. No network. Limit 30s, 64 KiB output.")
FONTS = ("DejaVu Sans", "DejaVu Sans Mono")
FFMPEG_HINT = ""
awake = nullcontext
steady_timers = nullcontext


def interrupt_signals():
    return signal.SIGTERM, signal.SIGINT


def address_in_use(error):
    return error.errno == errno.EADDRINUSE


def nvenc_available():
    return (os.environ.get("CUDA_VISIBLE_DEVICES") not in ("", "-1") and Path("/dev/nvidia0").exists()
            and "h264_nvenc" in subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True))


@contextmanager
def short_path(folder, name):
    """The alias lasts only for the bind or connect, even on paths over 107 bytes."""
    fd = os.open(folder, os.O_DIRECTORY)
    try:
        yield f"/proc/self/fd/{fd}/{name}"
    finally:
        os.close(fd)


def signal_group(proc, signum):
    try:
        os.killpg(proc.pid, signum)
    except ProcessLookupError:
        pass


def detach(argv, *, unit, log, pythonpath, forward=()):
    names = [key for key in ("PATH", *forward) if key in os.environ]
    subprocess.run([
        "systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}",
        f"--working-directory={Path.cwd()}", f"--setenv=PYTHONPATH={pythonpath}",
        f"--property=StandardOutput=append:{log}", "--property=StandardError=inherit",
        *(f"--setenv={key}" for key in names), *argv,
    ], check=True)
    return f"{unit}.service"


@contextmanager
def control_server(root, handler):
    trace = Path(root) / "trace"
    with short_path(trace, "robot.sock") as path:
        server = socketserver.UnixStreamServer(path, handler)
    with server:
        try:
            yield server, None
        finally:
            (trace / "robot.sock").unlink()


@contextmanager
def control_client(root, timeout):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(timeout)
        with short_path(Path(root) / "trace", "robot.sock") as path:
            client.connect(path)
        yield client, None


def launch_agent(cmd, cleanup, **kwargs):
    return subprocess.Popen(cmd, start_new_session=True, **kwargs)


def cancel_on_termination():
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)


def terminate_agent(proc, *, force=False):
    signal_group(proc, signal.SIGKILL if force else signal.SIGTERM)


def viewer_greeting(stream, timeout):
    if not select.select([stream], [], [], timeout)[0]:
        return ""
    return stream.readline()


def viewer_options(env):
    return dict(env=env, start_new_session=True)


def owner_gone(owner):
    return os.getppid() != owner


def lower_viewer_priority():
    os.nice(10)


def agent_environment(home, out):
    return {}


def prepare_shell(root, cleanup):
    from ...tools import sandbox
    sandbox.check(root)
    return partial(sandbox.run, root)


def read_image_file(root, parts, limit):
    flags = os.O_NOFOLLOW | os.O_RDONLY
    parent = os.open(root, flags | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Expected a regular PNG without hard links")
        return f.read(limit + 1)


def supports_directory_sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
        return True
    except OSError as error:
        if error.errno != errno.EINVAL:
            raise
        return False
    finally:
        os.close(fd)


def claude_login(env, home, stack):
    env["CLAUDE_CONFIG_DIR"] = os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))
