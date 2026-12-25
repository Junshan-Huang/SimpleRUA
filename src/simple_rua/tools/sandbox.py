"""Shared shell preflight, command I/O and image validation. Hosts own confinement."""
from pathlib import Path
import subprocess
import tempfile

from simple_rua.system import host


def run(root: Path, cmd: str) -> dict:
    """The command arrives on stdin, never as a launcher argument or environment value."""
    root = root.resolve()
    if host.confinement is None:
        raise RuntimeError("This host requires a prepared analysis session")
    args, env = host.confinement.command(root)
    with tempfile.TemporaryFile(dir=root) as log:
        result = subprocess.run(args, input=cmd.encode(), stdout=log, stderr=subprocess.STDOUT,
                                env=env, timeout=40)
        log.seek(0)
        data = log.read(65537)
    return {"exit_code": result.returncode, "output": data[:65536].decode(errors="replace"),
            "truncated": len(data) > 65536}


def read_image(root: Path, path: str) -> bytes:
    """Validate the path and PNG after the host checks file identity and link rules."""
    p = Path(path)
    if p.drive or p.root:
        raise ValueError("Use a relative PNG path in work or ../obs")
    parts = p.parts[1:] if p.parts[:2] == ("..", "obs") else ("work", *p.parts)
    if len(parts) < 2 or ".." in parts:
        raise ValueError("Images must be in work or ../obs")
    data = host.read_image_file(root, parts, 16 * 1024 * 1024)
    if len(data) > 16 * 1024 * 1024 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Expected a PNG of at most 16 MiB")
    return data


def check(root: Path) -> None:
    """Exercise the actual command boundary before exposing run to an agent."""
    if host.confinement is None:
        raise RuntimeError("This host requires a prepared analysis session")
    result = run(root, host.confinement.PROBE)
    if result["exit_code"] or result["output"].strip() != "ok":
        raise RuntimeError(f"Sandbox preflight failed ({host.confinement.HINT}): {result}")
