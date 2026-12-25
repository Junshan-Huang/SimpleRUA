"""Install this checkout on x64 Windows using uv and Python 3.11."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import urllib.request

ROOT = Path(__file__).resolve().parent
BUSYBOX = "https://frippery.org/files/busybox/busybox-w64-FRP-6354-g5f09fb446.exe"
SHA256 = "95343c871869cc0ab57ecec26b2f9af0370eb9c954f7e5ddd017163e4e0d09a0"


def main():
    os.chdir(ROOT)
    uv = shutil.which("uv.exe")
    if not uv:
        raise SystemExit("Install uv first (py -m pip install uv)")
    python = ROOT / ".venv/Scripts/python.exe"
    if not python.exists():
        subprocess.run([uv, "venv", "--python", "3.11", ".venv"], check=True)
    subprocess.run([uv, "pip", "install", "--python", python, "-e", ".[run,trajectory]", "pytest"], check=True)
    target = python.with_name("busybox.exe")
    if target.exists():
        data = target.read_bytes()
    else:
        with urllib.request.urlopen(BUSYBOX, timeout=90) as response:
            data = response.read()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise RuntimeError("Unexpected BusyBox checksum")
    if not target.exists():
        with target.open("xb") as stream:
            stream.write(data)
    subprocess.run([str(ROOT / "rua.cmd"), "doctor", "--agent", "scripted"], check=True)


if __name__ == "__main__":
    main()
