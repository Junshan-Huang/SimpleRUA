"""macOS backend of the command sandbox. A default-deny Seatbelt profile confines the shell.
A trusted parent takes the place of the systemd service: it enforces the limits that XNU
does not offer per process tree, and reaps every descendant."""

import ctypes
import errno
import fcntl
import os
import resource
import select
import shutil
import signal
import socket
import sys
import tempfile
import time
from pathlib import Path

TASKS, MEMORY, SECONDS, FILE_SIZE = 32, 1 << 30, 30, 64 << 20
HINT = "a macOS sandbox cannot be nested, so start SimpleRUA outside any other one"
# The run tool promises both packages. They come from the runner's own interpreter.
PROBE = 'set -e; ls "$OBS" >/dev/null; f=$(mktemp); echo ok > "$f"; cat "$f"; rm "$f"; python3 -I -c \'import numpy, PIL.Image\''

# Default-deny covers networking, Mach services (launchd, Keychain, pasteboard, Apple Events),
# IOKit devices, signals to others, chmod, xattrs and timestamps. The explicit denials at the
# end are operations that a version 1 profile permits by default. In particular, process-info
# exposes the arguments and environment of every other process of this user.
PROFILE = """
(version 1)
(deny default)
(allow process-fork)
(allow process-exec (subpath "/bin") (subpath "/usr/bin") (subpath {work}) {programs})
(allow file-read* (subpath "/bin") (subpath "/usr/bin") (subpath "/usr/lib") (subpath "/usr/share/locale"))
(allow file-read-data (literal "/"))
(allow file-read-metadata {ancestors})
(allow file-read* {runtime})
(deny file-read-data (subpath {installed}))
; A rule for the exact operation beats file-read*, so name both. Without a virtual environment
; the packages are inside the denied folder.
(allow file-read* file-read-data {packages} (subpath {tools}) (subpath {obs}) (subpath {work}))
(allow file-read-data file-write-data (literal "/dev/null"))
(allow file-write-data (subpath {work}))
(allow file-write-unlink (require-all (subpath {work}) (require-not (literal {work}))))
(allow file-write-create (require-all (subpath {work}) (require-not (literal {work}))
    (require-any (vnode-type REGULAR-FILE) (vnode-type DIRECTORY) (vnode-type SYMLINK) (vnode-type FIFO))))
(allow sysctl-read (sysctl-name-prefix "hw.") (sysctl-name "kern.ostype" "kern.osrelease" "kern.version"
    "kern.hostname" "kern.argmax"))
(allow mach-lookup (global-name {member}))
(deny process-info*)
(allow process-info* (target self))
(deny syscall-unix (syscall-number SYS_socket SYS_socketpair SYS_setpriority SYS_ptrace
    SYS_semsys SYS_semget SYS_semctl SYS_semop SYS_msgsys SYS_msgget SYS_msgctl SYS_msgsnd SYS_msgrcv
    SYS_shmsys SYS_shmget SYS_shmctl SYS_shmat SYS_shmdt))
"""


def command(root):
    from importlib.util import find_spec

    packages = []
    for name in ("numpy", "PIL"):
        spec = find_spec(name)
        if spec is None:
            raise RuntimeError(f"The agent shell needs {name}. Install the run extra")
        packages.append(spec.submodule_search_locations[0])
    return [sys.executable, "-ISB", str(Path(__file__).resolve()), str(root), *packages], {"PATH": "/usr/bin:/bin"}


def canonical(path):
    """The spelling the kernel checks, including case and firmlinks. Rejects a final symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return Path(os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]))
    finally:
        os.close(fd)


def quote(value):
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def profile(work, obs, tools, packages, member):
    """Expose the interpreter and its standard library, but no other installed package."""
    def rule(kind, paths):
        return " ".join(f"({kind} {quote(p)})" for p in paths)

    python = canonical(os.path.realpath(sys.executable))
    base = canonical(os.path.realpath(sys.base_prefix))
    stdlib = canonical(os.path.realpath(os.path.dirname(os.__file__)))
    app = base / "Resources/Python.app/Contents/MacOS/Python"
    libraries = [stdlib, base / "Resources"]
    if "Cellar" in python.parts:  # Homebrew links the standard library to other kegs.
        brew = Path(*python.parts[:python.parts.index("Cellar")])
        libraries += [brew / "Cellar", brew / "opt"]
    runtime = rule("literal", [python, base / "Python"]) + " " + rule("subpath", libraries)
    runtime += f' (require-all (subpath {quote(base / "lib")}) (regex #"\\.dylib$"))'
    named = [work, obs, tools, python, stdlib, app, *libraries, *packages]
    ancestors = dict.fromkeys(parent for path in named for parent in path.parents)
    return PROFILE.format(work=quote(work), obs=quote(obs), tools=quote(tools), member=quote(member),
                          programs=rule("literal", [python, app]), runtime=runtime,
                          installed=quote(stdlib / "site-packages"), packages=rule("subpath", packages),
                          ancestors=rule("literal", ancestors))


class Tree:
    """All processes under one profile. A confined process can leave its session and parent,
    but never its sandbox, so a random service name in the profile identifies it."""

    def __init__(self):
        self.lib = ctypes.CDLL(None, use_errno=True)
        self.lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]  # Variadic
        self.name = "simple-rua." + os.urandom(16).hex()

    def pids(self):
        ruid_only = 5
        size = self.lib.proc_listpids(ruid_only, os.getuid(), None, 0)
        buffer = (ctypes.c_int * (size // 4 + 256))()
        size = self.lib.proc_listpids(ruid_only, os.getuid(), buffer, ctypes.sizeof(buffer))
        if size <= 0:
            raise OSError(ctypes.get_errno(), "Cannot list processes")
        return [pid for pid in buffer[:size // 4] if pid > 0]

    def denied(self, pid, name):
        global_name, no_report = 2, 0x40000000
        return self.lib.sandbox_check(pid, b"mach-lookup", global_name | no_report,
                                      ctypes.c_char_p(name.encode()))

    def members(self):
        # Unconfined processes may look up both names. Other sandboxes treat them alike.
        return [pid for pid in self.pids()
                if self.denied(pid, self.name) == 0 and self.denied(pid, self.name + ".other") == 1]

    def footprint(self, pid):
        usage = (ctypes.c_uint64 * 64)()
        if self.lib.proc_pid_rusage(pid, 0, usage):
            return 0  # Exited since the listing.
        return usage[9]  # rusage_info_v0.ri_phys_footprint, after a 16-byte UUID and 7 counters.

    def stopped(self, pid):
        short_info, sstop = 13, 4
        info = (ctypes.c_uint32 * 16)()  # proc_bsdshortinfo, with pbsi_status fourth
        self.lib.proc_pidinfo(pid, short_info, ctypes.c_uint64(0), info, ctypes.sizeof(info))
        return info[3] == sstop

    def sweep(self, signum, deadline):
        """Signal members until three scans in a row find nobody left to signal.

        One empty scan proves nothing. A child forked during the scan is missing from its list.
        """
        quiet = 0
        while quiet < 3 and time.monotonic() < deadline:
            # Check the state itself. Members may send SIGCONT to each other.
            pids = [p for p in self.members() if signum == signal.SIGKILL or not self.stopped(p)]
            quiet = 0 if pids else quiet + 1
            for pid in pids:
                try:
                    os.kill(pid, signum)
                except (ProcessLookupError, PermissionError):  # Exited, or not reaped yet.
                    pass
            time.sleep(.002)
        return quiet == 3

    def kill(self):
        # Freeze first. A frozen process cannot fork but still counts against the process limit,
        # so a fork bomb runs dry. Killing at once would free places for the survivors to fill.
        start = time.monotonic()
        self.sweep(signal.SIGSTOP, start + 3)
        if not self.sweep(signal.SIGKILL, start + 6):
            raise RuntimeError(f"Cannot stop sandboxed processes {self.members()}")


def restrict(work, obs, *packages):
    """Return only in a confined child. The parent supervises it and exits with its status."""
    os.setsid()  # A terminal interrupt must not end the supervisor before the command.
    tree = Tree()
    tools = canonical(tempfile.mkdtemp(prefix="simple-rua-", dir="/private/tmp"))
    child = os.fork()
    if child:
        try:
            code = supervise(tree, child)
        finally:
            shutil.rmtree(tools)
        sys.exit(code)

    # A minimal virtual environment, so the shell sees two packages rather than the runner's
    # environment. Unlike PYTHONPATH, this also holds for python3 -I.
    packages = [canonical(os.path.realpath(p)) for p in packages]
    python = Path(os.path.realpath(sys.executable))
    site = tools / "lib" / Path(os.__file__).parent.name / "site-packages"
    site.mkdir(parents=True)
    for package in packages:
        (site / package.name).symlink_to(package)
    (tools / "bin").mkdir()
    (tools / "bin/python3").symlink_to(python)
    (tools / "pyvenv.cfg").write_text(f"home = {python.parent}\ninclude-system-site-packages = false\n")
    rules = profile(canonical(work), canonical(obs), tools, packages, tree.name)
    os.umask(0o077)
    # Per user, unlike TasksMax. Bounds a fork bomb between two samples of the supervisor.
    processes = len(tree.pids()) + 2 * TASKS
    for limit, value in ((resource.RLIMIT_NPROC, processes), (resource.RLIMIT_FSIZE, FILE_SIZE),
                         (resource.RLIMIT_CPU, SECONDS), (resource.RLIMIT_CORE, 0)):
        hard = resource.getrlimit(limit)[1]
        value = value if hard == resource.RLIM_INFINITY else min(value, hard)
        resource.setrlimit(limit, (value, value))
    error = ctypes.c_char_p()
    if tree.lib.sandbox_init(rules.encode(), ctypes.c_uint64(0), ctypes.byref(error)):
        raise RuntimeError(f"Seatbelt rejected the profile: {(error.value or b'').decode()}")
    return "/bin/bash", {"PATH": f"{tools}/bin:/usr/bin:/bin"}


def supervise(tree, child):
    """Wait for the command, then leave nothing of it running."""
    signals = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)

    def stop(signum, frame):
        for other in signals:
            signal.signal(other, signal.SIG_IGN)  # Do not interrupt the cleanup.
        sys.exit(128 + signum)

    for signum in signals:
        signal.signal(signum, stop)
    deadline = time.monotonic() + SECONDS
    exited = select.kevent(child, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)
    status = None
    try:
        queue = select.kqueue()
        while status is None:
            try:
                queue.control([exited], 1, .05)
            except ProcessLookupError:
                pass  # Already exited. Collect it below.
            pid, code = os.waitpid(child, os.WNOHANG)
            if pid:
                status = os.waitstatus_to_exitcode(code)
                break
            members = tree.members()
            reason = (f"{SECONDS} s" if time.monotonic() > deadline else
                      f"{TASKS} processes" if len(members) > TASKS else
                      "1 GiB of memory" if sum(map(tree.footprint, members)) > MEMORY else None)
            if reason:
                print(f"\nCommand stopped at the limit of {reason}.", flush=True)
                return 128 + signal.SIGKILL
    finally:
        if status is None:
            # Kill the child by PID too. It is not a member until it has confined itself.
            try:
                os.kill(child, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            os.waitpid(child, 0)
        tree.kill()
    return status if status >= 0 else 128 - status


def _verify(work, obs):
    """Run these checks inside the single-threaded helper, before any agent code."""
    for name, operation in {
        "list the run": lambda: os.listdir(work.parent), "read its source": lambda: open(__file__, "rb"),
        "open a device": lambda: open("/dev/zero", "rb"), "signal its parent": lambda: os.kill(os.getppid(), 0),
        "write observations": lambda: tempfile.TemporaryFile(dir=obs), "create a socket": socket.socket,
        "create a local socket": lambda: socket.socket(socket.AF_UNIX),
    }.items():
        try:
            operation()
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EPERM, errno.EOPNOTSUPP):
                raise
        else:
            raise RuntimeError(f"Sandbox allowed the shell to {name}")


if __name__ == "__main__":
    root = Path(sys.argv[1])
    work, obs = root / "work", root / "obs"
    bash, paths = restrict(work, obs, *sys.argv[2:])
    _verify(work, obs)
    os.chdir(work)
    env = dict(HOME=str(work), TMPDIR=str(work), OBS=str(obs), LANG="C.UTF-8",
               PYTHONDONTWRITEBYTECODE="1", OPENBLAS_NUM_THREADS="1", **paths)
    os.execve(bash, ["bash", "--noprofile", "--norc", "-c", sys.stdin.read()], env)
