"""macOS host services. Commands use Seatbelt."""
import asyncio
import ctypes
import errno
import os
import select
import signal
import socket
import socketserver
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from functools import partial
from getpass import getuser
from pathlib import Path

from . import seatbelt

confinement = seatbelt
frame_clock = time.monotonic_ns

REUSE_ADDRESS = True
MCP_FLAGS = ()
MCP_ENV = {}
AGY_LOGIN = True
SHELL_HELP = ("Run bash in this episode's work directory. $OBS has read-only images. "
              "Python 3, NumPy and Pillow are available. No network. Limit 30s, 64 KiB output.")
FONTS = ("Verdana", "Menlo")
FFMPEG_HINT = " Homebrew has it in ffmpeg-full."


def interrupt_signals():
    return signal.SIGTERM, signal.SIGINT


def address_in_use(error):
    return error.errno == errno.EADDRINUSE


def nvenc_available():
    return False


@contextmanager
def short_path(folder, name):
    path = os.path.join(os.path.abspath(folder), name)
    if len(os.fsencode(path)) <= 103:
        yield path
        return
    # TMPDIR points into the run folder, so it can be just as long.
    with tempfile.TemporaryDirectory(prefix="simple-rua-", dir="/tmp") as alias:
        os.symlink(os.path.abspath(folder), f"{alias}/run")
        yield f"{alias}/run/{name}"


def signal_group(proc, signum):
    """Signal a session leader's process group, which may have exited already."""
    try:
        os.killpg(proc.pid, signum)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS reports EPERM instead of ESRCH while only an unreaped leader remains.
        pass


@contextmanager
def awake():
    """Prevent idle sleep on macOS, which would suspend the robot loop of an unattended episode."""
    # Exits with this process, even after SIGKILL. A new session ignores a terminal interrupt.
    guard = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                             stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        yield
    finally:
        guard.terminate()
        guard.wait()


@contextmanager
def steady_timers(fps):
    """Wake the calling thread on time, so the camera loop holds its rate on macOS.

    Timer coalescing delays each wait there, by up to 10 ms in Low Power Mode. That slows a
    15 Hz loop to 13 Hz. Time-constraint threads are exempt. The kernel demotes them if they
    overrun, so this is safe for a slow camera driver. Best effort, without an error.
    """
    lib = ctypes.CDLL(None)
    lib.pthread_mach_thread_np.argtypes = [ctypes.c_void_p]
    thread = lib.pthread_mach_thread_np(threading.get_ident())
    timebase = (ctypes.c_uint32 * 2)()
    lib.mach_timebase_info(timebase)
    standard, time_constraint = 1, 2
    period = 10**9 // fps
    # Period, computation, constraint in Mach ticks, and whether the thread is preemptible.
    policy = [ns * timebase[1] // timebase[0] for ns in (period, min(period // 4, 5_000_000), period // 2)]
    lib.thread_policy_set(thread, time_constraint, (ctypes.c_uint32 * 4)(*policy, 1), 4)
    try:
        yield
    finally:
        lib.thread_policy_set(thread, standard, None, 0)


def detach(argv, *, unit, log, pythonpath, forward=()):
    names = [key for key in ("PATH", *forward) if key in os.environ]
    # A launchd job would lose the camera permission granted to the terminal, and its
    # property list would store credentials on disk. A new session needs neither.
    login = ("HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG")
    env = {key: os.environ[key] for key in (*login, *names) if key in os.environ}
    with open(log, "ab") as output:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                env=dict(env, PYTHONPATH=pythonpath), start_new_session=True)
    return f"{unit} (stop with kill -TERM {proc.pid})"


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
    """Use the existing login keychain without copying credentials into the run."""
    env["USER"] = getuser()
    if "CLAUDE_CONFIG_DIR" in os.environ:
        env["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_CONFIG_DIR"]
    link = home / "Library/Keychains"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(Path.home() / "Library/Keychains")
    stack.callback(link.unlink, missing_ok=True)
