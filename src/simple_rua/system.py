"""Host facilities that differ between Linux and macOS. Everything else in the harness is shared.

The command sandbox has its own backends in tools/landlock.py and tools/seatbelt.py.
"""

from contextlib import contextmanager
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

DARWIN = sys.platform == "darwin"


@contextmanager
def short_path(folder, name):
    """A path to folder/name for bind() or connect(), however deeply folder is nested.

    AF_UNIX paths hold at most 107 bytes on Linux and 103 on macOS. The alias is only
    valid inside the context. The socket itself stays in the private run folder.
    """
    if sys.platform == "linux":
        fd = os.open(folder, os.O_DIRECTORY)
        try:
            yield f"/proc/self/fd/{fd}/{name}"
        finally:
            os.close(fd)
    elif DARWIN:
        path = os.path.join(os.path.abspath(folder), name)
        if len(os.fsencode(path)) <= 103:
            yield path
            return
        # TMPDIR points into the run folder, so it can be just as long.
        with tempfile.TemporaryDirectory(prefix="simple-rua-", dir="/tmp") as alias:
            os.symlink(os.path.abspath(folder), f"{alias}/run")
            yield f"{alias}/run/{name}"
    else:
        raise RuntimeError(f"Live MCP control supports Linux and macOS, not {sys.platform}")


def signal_group(proc, signum):
    """Signal a session leader's process group, which may have exited already."""
    try:
        os.killpg(proc.pid, signum)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS reports EPERM instead of ESRCH while only an unreaped leader remains.
        if not DARWIN:
            raise


@contextmanager
def awake():
    """Prevent idle sleep on macOS, which would suspend the robot loop of an unattended episode."""
    if not DARWIN:
        yield
        return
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
    if not DARWIN:
        yield
        return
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
    """Start argv outside this terminal session. Return a line that tells how to stop it.

    Pass only the named variables, never their values in an argument or a file.
    """
    names = [key for key in ("PATH", *forward) if key in os.environ]
    if not DARWIN:
        subprocess.run([
            "systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}",
            f"--working-directory={Path.cwd()}", f"--setenv=PYTHONPATH={pythonpath}",
            f"--property=StandardOutput=append:{log}", "--property=StandardError=inherit",
            *(f"--setenv={key}" for key in names), *argv,
        ], check=True)
        return f"{unit}.service"
    # A launchd job would lose the camera permission granted to the terminal, and its
    # property list would store credentials on disk. A new session needs neither.
    login = ("HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG")
    env = {key: os.environ[key] for key in (*login, *names) if key in os.environ}
    with open(log, "ab") as output:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                env=dict(env, PYTHONPATH=pythonpath), start_new_session=True)
    return f"{unit} (stop with kill -TERM {proc.pid})"
