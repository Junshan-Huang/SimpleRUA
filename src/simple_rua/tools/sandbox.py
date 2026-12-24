"""Run an untrusted command in one rollout. Landlock and systemd confine it on Linux, Seatbelt on macOS.

Backends provide command() for the trusted launcher and restrict() for the confined helper.
Any setup failure is an error. There is no unsandboxed fallback.
"""

import errno
from importlib import import_module
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile


def backend():
    name = {"linux": "landlock", "darwin": "seatbelt"}.get(sys.platform)
    if name is None:
        raise RuntimeError(f"No agent command sandbox for {sys.platform}")
    return import_module(f"{__package__}.{name}" if __package__ else name)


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


def run(root: Path, cmd: str) -> dict:
    """The command arrives on stdin, never as a launcher argument or environment value."""
    root = root.resolve()
    args, env = backend().command(Path(__file__).resolve(), root)
    with tempfile.TemporaryFile(dir=root) as log:
        result = subprocess.run(args, input=cmd.encode(), stdout=log, stderr=subprocess.STDOUT,
                                env=env, timeout=40)
        log.seek(0)
        data = log.read(65537)
    return {"exit_code": result.returncode, "output": data[:65536].decode(errors="replace"),
            "truncated": len(data) > 65536}


def read_image(root: Path, path: str) -> bytes:
    """Read from work or obs, opening every component relative to a pinned directory."""
    p = Path(path)
    if p.is_absolute():
        raise ValueError("Use a relative PNG path in work or ../obs")
    parts = p.parts[1:] if p.parts[:2] == ("..", "obs") else ("work", *p.parts)
    if len(parts) < 2 or ".." in parts:
        raise ValueError("Images must be in work or ../obs")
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
        data = f.read(16 * 1024 * 1024 + 1)
    if len(data) > 16 * 1024 * 1024 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Expected a PNG of at most 16 MiB")
    return data


def check(root: Path) -> None:
    """Exercise the actual command boundary before exposing run to an agent."""
    host = backend()
    result = run(root, 'set -e; ls "$OBS" >/dev/null; f=$(mktemp); echo ok > "$f"; cat "$f"; rm "$f"' + host.PROBE)
    if result["exit_code"] or result["output"].strip() != "ok":
        raise RuntimeError(f"Sandbox preflight failed ({host.HINT}): {result}")


if __name__ == "__main__":
    # Isolated mode omits this directory from the path. Load the backend before confinement.
    sys.path.insert(0, str(Path(__file__).parent))
    root = Path(sys.argv[1])
    work, obs = root / "work", root / "obs"
    bash, paths = backend().restrict(work, obs, *sys.argv[2:])
    _verify(work, obs)
    os.chdir(work)
    env = dict(HOME=str(work), TMPDIR=str(work), OBS=str(obs), LANG="C.UTF-8",
               PYTHONDONTWRITEBYTECODE="1", OPENBLAS_NUM_THREADS="1", **paths)
    os.execve(bash, ["bash", "--noprofile", "--norc", "-c", sys.stdin.read()], env)
