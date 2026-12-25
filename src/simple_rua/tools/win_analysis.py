"""Windows analysis worker. No network capabilities or device handles."""
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid

kernel = c.WinDLL("kernel32", use_last_error=True)
ptr = c.c_void_p
size = c.c_size_t


class Startup(c.Structure):
    _fields_ = [("cb", w.DWORD), ("reserved", ptr), ("desktop", ptr), ("title", ptr),
                ("geometry", w.DWORD * 8), ("show", w.WORD), ("reserved2", w.WORD),
                ("data", ptr), ("handles", ptr * 3), ("attrs", ptr)]


class Process(c.Structure):
    _fields_ = [("process", ptr), ("thread", ptr), ("pid", w.DWORD), ("tid", w.DWORD)]


class Capabilities(c.Structure):
    _fields_ = [("sid", ptr), ("caps", ptr), ("count", w.DWORD), ("reserved", w.DWORD)]


def check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def grant(path, sid, rights):
    subprocess.run(["icacls.exe", str(path), "/grant", f"*{sid}:(OI)(CI){rights}"],
                   stdout=subprocess.DEVNULL, check=True)


def read_file(folder, name, limit, *, suffix=".png"):
    # Only one leaf, and only after the worker job has exited.
    import re
    if not re.fullmatch(r"[a-zA-Z0-9_-]+" + re.escape(suffix), name):
        raise ValueError("Use a simple PNG filename")
    path = folder / name
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
            info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Expected an ordinary unlinked file")
    with path.open("rb") as stream:
        return stream.read(limit + 1)


class Analysis:
    def __init__(self, root, stack):
        self.work = root / "work"
        self.obs = root / "obs"
        self.sid = ptr()
        name = "SimpleRUA." + uuid.uuid4().hex
        if c.windll.userenv.CreateAppContainerProfile(name, name, name, None, 0, c.byref(self.sid)):
            raise RuntimeError("AppContainer SID creation failed")
        stack.callback(c.windll.userenv.DeleteAppContainerProfile, name)
        stack.callback(c.windll.advapi32.FreeSid, self.sid)
        sid = w.LPWSTR()
        check(c.windll.advapi32.ConvertSidToStringSidW(self.sid, c.byref(sid)))
        try:
            # Copy files before exposing them, never change ACLs on a shared Python installation.
            self.runtime = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            grant(self.runtime, sid.value, "RX")
            grant(self.obs, sid.value, "R")
            grant(self.work, sid.value, "M")
        finally:
            kernel.LocalFree(sid)
        base = Path(sys.base_prefix)
        for item in [base / "python.exe", *base.glob("*.dll")]:
            shutil.copyfile(item, self.runtime / item.name)
        ignore = shutil.ignore_patterns("site-packages", "__pycache__", "test", "tests", "idlelib", "tkinter")
        for name in ("Lib", "DLLs"):
            shutil.copytree(base / name, self.runtime / name, ignore=ignore)
        site = Path(sys.prefix) / "Lib/site-packages"
        for name in ("numpy", "numpy.libs", "PIL", "pillow.libs", "scipy", "scipy.libs"):
            if (site / name).is_dir():
                shutil.copytree(site / name, self.runtime / "Lib/site-packages" / name, ignore=ignore)
        shell = Path(sys.prefix) / "Scripts/busybox.exe"
        shutil.copyfile(shell, self.runtime / "busybox.exe")
        shutil.copyfile(self.runtime / "python.exe", self.runtime / "python3.exe")
        self.probe()
        result = self.shell("python3 - <<'PY'\nimport scipy.ndimage, numpy, PIL\nprint('ok')\nPY")
        if result["exit_code"] or result["output"].strip() != "ok":
            raise RuntimeError(f"Shell preflight failed: {result}")

    def probe(self):
        import socket
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            result = self.run(f"""
import os, socket, pathlib
from PIL import Image
import numpy as np
from scipy.ndimage import center_of_mass
assert center_of_mass(np.ones((3, 3))) == (1, 1)
assert np.array(Image.new("RGB", (3, 4))).shape == (4, 3, 3)
assert not os.path.exists("../trace")
os.listdir("../obs")
for action in [lambda: open("../obs/blocked","w"), lambda: os.listdir(".."),
               lambda: socket.create_connection({listener.getsockname()!r}, 2)]:
    try:
        action()
    except (PermissionError, TimeoutError):
        continue
    raise RuntimeError("isolation failed")
print("ok")
""")
            import select
            if select.select([listener], [], [], 0)[0]:
                raise RuntimeError("AppContainer reached loopback")
        if result["exit_code"] or result["output"].strip() != "ok":
            raise RuntimeError(f"AppContainer preflight failed: {result}")

    def shell(self, cmd):
        return self.run(f"""import subprocess
with open('NUL', 'rb') as source:
    sys.exit(subprocess.call([{str(self.runtime / "busybox.exe")!r}, 'sh', '-c', {cmd!r}], stdin=source, stdout=sys.stdout, stderr=sys.stdout))""")

    def run(self, code):
        # The child opens its own log under its restricted token. No handles are inherited.
        name = "log-" + uuid.uuid4().hex + ".txt"
        wrapper = (f"import sys; sys.stdout=sys.stderr=open('{name}','x', encoding='utf8', buffering=1); "
                   f"exec(compile({code!r},'<analysis>','exec'))")
        exe = str(self.runtime / "python.exe")
        cmd = subprocess.list2cmdline([exe, "-IB", "-X", "utf8", "-c", wrapper])
        if len(cmd) > 30000:
            raise ValueError("Split this Python snippet into smaller calls")
        env = dict(SystemRoot=os.environ["SystemRoot"], TEMP=str(self.work), TMP=str(self.work),
                   OBS=str(self.obs), OPENBLAS_NUM_THREADS="1", PATH=str(self.runtime))
        env.update({k: os.environ[k] for k in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "SystemDrive", "ProgramData")})
        block = c.create_unicode_buffer("".join(f"{k}={v}\0" for k, v in sorted(env.items())) + "\0")
        length = size()
        kernel.InitializeProcThreadAttributeList(None, 1, 0, c.byref(length))
        buf = c.create_string_buffer(length.value)
        check(kernel.InitializeProcThreadAttributeList(buf, 1, 0, c.byref(length)))
        try:
            caps = Capabilities(self.sid)
            check(kernel.UpdateProcThreadAttribute(buf, 0, 0x20009, c.byref(caps), c.sizeof(caps), None, None))
            si = Startup(cb=c.sizeof(Startup), attrs=c.addressof(buf))
            pi = Process()
            # EXTENDED_STARTUPINFO_PRESENT | UNICODE_ENVIRONMENT | NO_WINDOW | SUSPENDED
            check(kernel.CreateProcessW(exe, c.create_unicode_buffer(cmd), None, None, False,
                                        0x08080404, block, str(self.work), c.byref(si), c.byref(pi)))
        finally:
            kernel.DeleteProcThreadAttributeList(buf)
        process, thread = ptr(pi.process), ptr(pi.thread)
        try:
            import win32job
            job = win32job.CreateJobObject(None, uuid.uuid4().hex)
            limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            basic = limits["BasicLimitInformation"]
            basic["LimitFlags"] = (win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE |
                                   win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS | win32job.JOB_OBJECT_LIMIT_JOB_MEMORY)
            basic["ActiveProcessLimit"] = 32
            limits["JobMemoryLimit"] = 1024**3
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
            win32job.AssignProcessToJobObject(job, pi.process)
            check(kernel.ResumeThread(thread) != -1)
            if kernel.WaitForSingleObject(process, 30000) != 0:
                raise TimeoutError("Python analysis exceeded 30 seconds")
            status = w.DWORD()
            check(kernel.GetExitCodeProcess(process, c.byref(status)))
        finally:
            if "job" in locals():
                job.Close()
            kernel.TerminateProcess(process, 1)
            kernel.CloseHandle(process)
            kernel.CloseHandle(thread)
        try:
            data = read_file(self.work, name, 65536, suffix=".txt")
        except FileNotFoundError:
            raise RuntimeError(f"AppContainer Python startup failed: {status.value:#x}")
        (self.work / name).unlink()
        return dict(exit_code=status.value, output=data[:65536].decode(errors="replace"),
                    truncated=len(data) > 65536)
